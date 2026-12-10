"""Reread the authorized invitation range using fixed local templates.

Each capture must be durably saved before it is used. No active cursor advances
past unseen data. A changed catalog, count, page or callback barrier is a hold.
"""
from datetime import datetime, timezone
import uuid
import time
from .hook_history import HookHistoryQuery, schema_has_send_status
from .shared_rules import hook_history_rules as rules
from .shared_rules import hook_time_rules
from . import hook_read_retry


class HookHistorySynchronizer:
    def __init__(self,gateway,save_capture,barrier,*,max_rows=rules.MAX_ROWS,now=None,media_enabled=False,send_diagnostics=False):
        self.send_diagnostics=send_diagnostics
        if type(max_rows) is not int or not 1<=max_rows<=rules.MAX_ROWS:raise ValueError('HOOK_HISTORY_LIMIT_INVALID')
        self.media_enabled=media_enabled
        self.gateway,self.save_capture,self.barrier,self.max_rows=gateway,save_capture,barrier,max_rows
        self.now=now or (lambda:datetime.now(timezone.utc))

    def scan(self,process,scope,delivery,since,*,reader,native_boundary=None):
        backend_start=self.now().isoformat()
        local_start=datetime.now(timezone.utc).isoformat(); tick=time.monotonic()
        catalog=reader.history_catalog(process,scope); databases=[];total=0
        floors = rules.invitation_boundary(native_boundary) if native_boundary is not None else None
        if native_boundary is not None:
            verify_invitation_boundary(reader, process, catalog, native_boundary, self.save_capture)
        for database in catalog.databases:
            include_status=False
            def query(kind,lower='0',upper=None):
                q=HookHistoryQuery(database,kind,delivery if kind!='schema' else None,
                    after_local_id=lower,upper_local_id=upper,since_create_time=since if kind!='schema' else None,
                    include_send_status=include_status and kind=='page')
                capture=reader.history_capture(process,catalog,q)
                self.save_capture(capture)
                return q.validate_response(capture.payload)
            schema=query('schema')
            include_status=self.send_diagnostics and schema_has_send_status(schema)
            floor = floors.get(database.name,'0') if floors is not None else '0'
            bound=query('bound',floor)['data'][0];upper=bound['upper_local_id'];count=int(bound['row_count'])
            total+=count
            if total>self.max_rows:raise ValueError('HOOK_HISTORY_RANGE_TOO_LARGE')
            lower=floor;pages=[];seen=0
            while lower!=upper:
                rows=query('page',lower,upper)['data']
                from .performance_evidence import emit
                emit('counter', name='history_rows', count=len(rows))
                pages.append(rows);seen+=len(rows);lower=rows[-1]['localId']
                if seen>count:raise ValueError('HOOK_HISTORY_BOUND_CHANGED')
            if seen!=count:raise ValueError('HOOK_HISTORY_PAGINATION_INCOMPLETE')
            after=query('count',floor,upper)['data'][0]['row_count']
            databases.append({'name':database.name,'generation':database.generation,'upper_local_id':upper,
                'row_count':bound['row_count'],'count_after':after,'pages':pages,
                **({'lower_local_id':floor} if floors is not None else {})})
        if reader.history_catalog(process,scope)!=catalog:raise ValueError('HOOK_HISTORY_CATALOG_CHANGED')
        local_end=datetime.now(timezone.utc).isoformat(); elapsed=time.monotonic()-tick
        observed=self.now().isoformat()
        window={'source':'physical_call_v1','started_at':local_start,'completed_at':local_end,'elapsed_seconds':elapsed}
        return {'catalog_fingerprint':catalog.fingerprint,'databases':databases,'observed_at':observed,
            'local_clock':{'backend_started_at':backend_start,'window':window}}

    def capture(self,process,scope,delivery,since,*,callback_ids=(),report_callback_gaps=False,known_callback_gaps=(),gap_budget=None,native_boundary=None):
        rules.integer(since)
        started=time.perf_counter()
        start=self.barrier()
        if not isinstance(start,tuple) or len(start)!=2 or start[1]!=0:raise ValueError('HOOK_HISTORY_LOCAL_PENDING')
        subject=hook_read_retry.history_subject(delivery,since)
        with self.gateway.history_session(process,scope,retry_subject=subject) as reader:
            scans=[self.scan(process,scope,delivery,since,reader=reader,native_boundary=native_boundary) for _ in range(2)]
            floors = rules.invitation_boundary(native_boundary) if native_boundary is not None else None
            exclusions=[]; unresolved=[]
            if self.media_enabled and callback_ids:
                catalog=reader.history_catalog(process,scope)
                if catalog.fingerprint!=scans[1]['catalog_fingerprint']:raise ValueError('HOOK_HISTORY_CATALOG_CHANGED')
                included={r['MsgSvrID'] for d in scans[1]['databases'] for page in d['pages'] for r in page}
                from .shared_rules import hook_event_rules
                for database in scans[1]['databases']:
                    for page in database['pages']:
                        for row in page:
                            if row['Type'] in {'10000','10002'} and isinstance(row['StrContent'],str) and row['StrContent'].lstrip().startswith('<'):
                                target=hook_event_rules.revoked(row['StrContent'])
                                if target:included.add(target)
                missing=set(callback_ids)-included
                if len(missing)>self.max_rows:raise ValueError('HOOK_HISTORY_RANGE_TOO_LARGE')
                for mid in sorted(missing):
                    if mid in known_callback_gaps:
                        unresolved.append(mid)
                        continue  # Already handed off: new callbacks do not restart its lookup.
                    if report_callback_gaps and gap_budget is not None and not gap_budget.reserve(mid):
                        unresolved.append(mid)
                        continue
                    matches=[]
                    for database in catalog.databases:
                        floor = floors.get(database.name,'0') if floors is not None else '0'
                        if floors is not None and floor == '0': continue
                        query=HookHistoryQuery(database,'boundary_meta',delivery,since_create_time=since,native_msg_id=mid,after_local_id=floor)
                        capture=reader.history_capture(process,catalog,query);self.save_capture(capture)
                        matches.extend({**row,'database':database.name,'database_generation':database.generation} for row in capture.payload.get('data',[]))
                    if len(matches)!=1:
                        if not report_callback_gaps:raise ValueError('HOOK_HISTORY_CALLBACK_NOT_LANDED')
                        unresolved.append(mid)
                    else:
                        exclusions.extend(matches)
        end=self.barrier()
        if end!=start:raise ValueError('HOOK_HISTORY_CALLBACK_BARRIER_CHANGED')
        coverage={'schema_version':'hook-history-coverage-v2' if self.media_enabled else 'hook-history-coverage-v1','since_create_time':since,
            'scans':scans,'local_pending_count':end[1]}
        if native_boundary is not None:coverage['native_invite_boundary']=native_boundary
        if self.media_enabled:coverage['excluded_pre_invite_metadata']=exclusions
        if unresolved:coverage['missing_callback_ids']=sorted(unresolved)
        try:
            checked = rules.validate_coverage(coverage,delivery.peer_wxid,int(since))
        except hook_time_rules.WallClockJump as exc:
            # Only fresh, read-only observations can be discarded and replayed.
            raise ValueError('HOOK_HISTORY_LOCAL_CLOCK_ADJUSTED') from exc
        if gap_budget is not None:
            for mid in checked['excluded_native_ids']:
                gap_budget.resolved(mid)
        self.callback_pending = any(gap_budget is None or gap_budget.remaining(mid)
                                    for mid in set(unresolved)-set(known_callback_gaps))
        self.content_pending = checked['reason_code'] == rules.APP_CONTENT_PENDING
        hook_read_retry.succeeded(process.generation,'QueryDB',subject)
        self.profile = {'capture_seconds': round(time.perf_counter()-started, 6),
                        'dll_http_seconds': round(reader.api_seconds, 6),
                        'dll_calls': reader.api_calls, 'full_process_inspections': 2,
                        'durable_read_sessions': 1}
        self.completed_barrier = end
        return str(uuid.uuid4()),coverage


def capture_invitation_boundary(gateway, process, scope, save_capture):
    """Only fixed metadata queries before invitation UI; durable caller owns proof."""
    with gateway.history_session(process, scope) as reader:
        catalog = reader.history_catalog(process, scope)
        databases = []
        for database in catalog.databases:
            q = HookHistoryQuery(database, 'fence')
            capture = reader.history_capture(process, catalog, q)
            save_capture(capture)
            rows = q.validate_response(capture.payload).get('data', [])
            databases.append({'name': database.name, 'generation': database.generation,
                              'anchor': rows[0] if rows else None})
        if reader.history_catalog(process, scope) != catalog:
            raise ValueError('HOOK_HISTORY_CATALOG_CHANGED')
    value = {'version':1, 'self_wxid':scope.self_wxid, 'account_epoch':scope.account_epoch,
             'process_generation':scope.process_generation, 'databases':databases}
    rules.invitation_boundary(value)
    return value


def _anchor_row(reader, process, catalog, database, local_id, save=None):
    query = HookHistoryQuery(database, 'fence', after_local_id=local_id)
    capture = reader.history_capture(process, catalog, query)
    if save is not None:
        save(capture)
    rows = query.validate_response(capture.payload).get('data', [])
    return rows[0] if rows else None


def _verify_boundary_scope(catalog, boundary):
    rules.invitation_boundary(boundary)
    if any(boundary[k] != getattr(catalog.scope, k) for k in ('self_wxid', 'account_epoch')):
        raise ValueError('HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH')


def verify_invitation_boundary(reader, process, catalog, boundary, save_capture):
    _verify_boundary_scope(catalog, boundary)
    for item in boundary['databases']:
        database = catalog.database(item['name'])
        anchor = item['anchor']
        if anchor is None:
            continue
        row = _anchor_row(reader, process, catalog, database, anchor['localId'], save_capture)
        if row is None or not rules.invitation_anchor_matches(anchor, row):
            raise ValueError('HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH')


def _reinstall_state(runtime, reader, catalog, binding, cutoff, anchors):
    boundary = binding.get('native_invite_boundary')
    matches = []
    missing_database = False
    if boundary:
        _verify_boundary_scope(catalog, boundary)
        by_name = {db.name: db for db in catalog.databases}
        missing_database = any(d['name'] not in by_name for d in boundary['databases'])
        for old in boundary['databases']:
            name, anchor = old['name'], old['anchor']
            if not anchor:
                continue
            key = (name, anchor['localId'])
            if key not in anchors:
                anchors[key] = (_anchor_row(reader, runtime.process, catalog, by_name[name], anchor['localId'])
                                if name in by_name else None)
            row = anchors[key]
            matches.append(row is not None and rules.invitation_anchor_matches(anchor, row))
        if matches and all(matches) and not missing_database:
            return 'intact'
    # An empty query response alone proves nothing. A schema-checked aggregate
    # must positively return zero for this peer in every open message database.
    for database in catalog.databases:
        query = HookHistoryQuery(database, 'prior_history', runtime.delivery(binding), since_create_time=cutoff)
        data = query.validate_response(reader.history_capture(runtime.process, catalog, query).payload)
        if data['data'][0]['has_prior'] == '1':
            return 'partial' if matches or missing_database else 'intact'
    return 'partial' if any(matches) else 'missing'


def sample_reinstall_history(runtime, challenge, bindings):
    """Check every old conversation in two stable scans. No chat bodies are read."""
    selected = {item['binding_id']: item for item in bindings}
    samples = []
    process, scope = runtime.process, runtime.scope
    catalog = runtime.gateway.history_catalog(process, scope)
    for _ in range(2):
        anchors, sample = {}, {}
        with runtime.gateway.history_session(process, scope) as reader:
            for database in catalog.databases:
                schema = HookHistoryQuery(database, 'schema')
                schema.validate_response(reader.history_capture(process, catalog, schema).payload)
        # Each customer gets the normal read budget. One shared lease for all
        # customers would restart the whole check indefinitely on larger lists.
        for bid in challenge['binding_ids']:
            with runtime.gateway.history_session(process, scope) as reader:
                sample[bid] = _reinstall_state(runtime, reader, catalog, selected[bid], challenge['since'], anchors)
        if runtime.gateway.history_catalog(process, scope) != catalog:
            raise ValueError('HOOK_HISTORY_CATALOG_CHANGED')
        samples.append(sample)
    return {'reset_id': challenge['reset_id'], 'since': challenge['since'], 'samples': samples}
