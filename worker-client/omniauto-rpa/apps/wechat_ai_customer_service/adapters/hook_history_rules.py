"""Finite native-history proof shared by Worker and backend, no SQL execution.

The caller rereads the authorized range; two equal bounded scans certify only
this observation, never future server delivery. Page/callback order is not a
business order. Only the verified one-database text scope is admitted here.
"""
from datetime import datetime, timezone
import re
from . import hook_contract_rules as rules
from . import hook_time_rules

FIELDS = {'localId','CreateTime','Sequence','MsgServerSeq','MsgSequence','MsgSvrID','Type','IsSender','StrTalker','StrContent'}
NUMBERS = FIELDS - {'StrTalker','StrContent'}
MAX_ROWS = 10000
OUTGOING_ID_PENDING = 'HOOK_HISTORY_OUTGOING_ID_PENDING'
APP_CONTENT_PENDING = 'HOOK_APP_CONTENT_UNCONFIRMED'
CALLBACK_PENDING = 'HOOK_HISTORY_CALLBACK_NOT_LANDED'
INVITATION_ANCHOR_FIELDS = ('localId','CreateTime','Sequence','MsgSequence','MsgSvrID','Type','IsSender')
# Only successfully validated coverage can produce these incomplete states.
COVERAGE_PENDING_REASONS = frozenset({
    'HOOK_HISTORY_CROSS_DATABASE_ORDER_UNVERIFIED', 'HOOK_REVOKE_FIELDS_UNCONFIRMED',
    'HOOK_NATIVE_MEDIA_OR_SYSTEM_PENDING', 'HOOK_HISTORY_BOUNDARY_SECOND_UNRESOLVED',
    'HOOK_HISTORY_ORDER_UNRESOLVED', 'HOOK_HISTORY_TEXT_UNRESOLVED', OUTGOING_ID_PENDING, APP_CONTENT_PENDING,
})



def retained_send_history_ready(result):
    """Only original receipt reconciliation; this never authorizes a new send."""
    return (result.get('history_ready') is True
            or result.get('reason_code') == 'HOOK_NATIVE_SEND_ACTOR_PENDING'
            or (result.get('reconciliation_only') is True
                and result.get('recovery_settlement_allowed') is True
                and result.get('reason_code') in COVERAGE_PENDING_REASONS))


class HistoryIdentityError(ValueError):
    def __init__(self, row, database, *, duplicate):
        super().__init__('HOOK_HISTORY_MESSAGE_ID_UNRESOLVED')
        self.diagnostic_details = {
            'identity_failure': 'duplicate_positive_id' if duplicate else 'zero_id_not_outgoing_text',
            'database': database,
            **{k: row[k] for k in ('localId', 'MsgSvrID', 'Type', 'IsSender')},
        }


def unresolved_outgoing(row):
    # A local text attempt without a server ID is evidence, never a message
    # identity or a successful send. Incoming/media IDs remain strict.
    return row['Type'] == '1' and row['IsSender'] == '1' and row['MsgSvrID'] == '0'


def unnumbered_outgoing(row):
    return (row['Type'] in {'1', '3'} and row['IsSender'] == '1'
            and row['MsgSvrID'] != '0' and row['MsgSequence'] == '0')


def invitation_anchor_matches(original, current):
    """A pending outgoing ID may settle in place; the saved cursor never moves.

    Older evidence lacking message kind/direction remains exact-only. It cannot
    establish that a zero ID was an outgoing text attempt.
    """
    if any(current.get(k) != value for k,value in original.items() if k != 'MsgSvrID'):
        return False
    if current.get('MsgSvrID') == original['MsgSvrID']:
        return True
    return (all(k in original for k in ('Type','IsSender'))
            and unresolved_outgoing(original) and integer(current['MsgSvrID']) > 0)


# WeChat 3.9 stores this acceptance notification as an incoming Type=1
# message. Preserve its raw row/receipt, but do not treat it as customer intent.
FRIEND_ACCEPTANCE_NOTICE = '我通过了你的朋友验证请求，现在我们可以开始聊天了'


def is_friend_acceptance_notice(row):
    if row['Type'] != '1' or row['IsSender'] != '0' or not isinstance(row['StrContent'],str):
        return False
    text = re.sub(r'\s+', '', row['StrContent']).rstrip('。.!！').replace(',', '，')
    return text == FRIEND_ACCEPTANCE_NOTICE


def is_friend_verification_required_notice(row):
    """Only WeChat's incoming system template, never quoted customer text."""
    if row['Type'] != '10000' or row['IsSender'] != '0' or not isinstance(row['StrContent'], str):
        return False
    return re.fullmatch(
        r'[^<>\r\n]{1,128}开启了朋友验证，你还不是他（她）(?:的)?朋友。'
        r'请先发送朋友验证请求，对方验证通过后，才能聊天。'
        r'(?:<a href="[^"<>\r\n]{1,512}">发送朋友验证</a>)?',
        row['StrContent'].strip(),
    ) is not None


def is_hash(value):
    return isinstance(value,str) and re.fullmatch(r'[a-f0-9]{64}',value) is not None


def integer(value):
    if not isinstance(value,str) or not re.fullmatch(r'0|[1-9][0-9]{0,19}',value):
        raise ValueError('HOOK_HISTORY_INTEGER_INVALID')
    return int(value)


def utc(value):
    if not isinstance(value,str) or not value.endswith('+00:00'):
        raise ValueError('HOOK_HISTORY_UTC_REQUIRED')
    result=datetime.fromisoformat(value)
    if result.tzinfo!=timezone.utc:raise ValueError('HOOK_HISTORY_UTC_REQUIRED')
    return result


def validate_scan(scan, peer, since, *, native_floors=None):
    fields={'catalog_fingerprint','databases','observed_at'}
    if not isinstance(scan,dict) or set(scan) not in (fields,fields|{'local_clock'}):
        raise ValueError('HOOK_HISTORY_SCAN_INVALID')
    utc(scan['observed_at'])  # Observation clock is not WeChat's message clock.
    if 'local_clock' in scan:
        clock=scan['local_clock']
        if not isinstance(clock,dict) or set(clock)!={'backend_started_at','window'}:
            raise ValueError('HOOK_HISTORY_CLOCK_INVALID')
        hook_time_rules.call_window(clock['window'],clock['backend_started_at'],scan['observed_at'])
        if clock['window']['source']!='physical_call_v1':raise ValueError('HOOK_HISTORY_CLOCK_INVALID')
        # Duration integrity still applies; native rows are bounded by localId.
    if not is_hash(scan['catalog_fingerprint']):raise ValueError('HOOK_HISTORY_CATALOG_INVALID')
    databases=scan['databases']
    if not isinstance(databases,list) or not 1<=len(databases)<=256:
        raise ValueError('HOOK_HISTORY_CATALOG_INVALID')
    names=set(); all_rows=[]; identities={}; active=[]
    for db in databases:
        if not isinstance(db,dict) or set(db)!=({'name','generation','upper_local_id','row_count','count_after','pages'} | ({'lower_local_id'} if native_floors is not None else set())):
            raise ValueError('HOOK_HISTORY_DATABASE_INVALID')
        name=db['name']
        if not isinstance(name,str) or not re.fullmatch(r'MSG(?:0|[1-9][0-9]*)\.db',name) or name in names:
            raise ValueError('HOOK_HISTORY_DATABASE_INVALID')
        names.add(name)
        if not is_hash(db['generation']):raise ValueError('HOOK_HISTORY_GENERATION_INVALID')
        upper,count,after=map(integer,[db['upper_local_id'],db['row_count'],db['count_after']])
        if upper>2**63-1:raise ValueError('HOOK_HISTORY_BOUND_INVALID')
        floor = integer(db['lower_local_id']) if native_floors is not None else 0
        if native_floors is not None and db['lower_local_id'] != native_floors.get(name, '0'):
            raise ValueError('HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH')
        if upper<floor or count!=after or count>MAX_ROWS or (count==0)!=(upper==floor):
            raise ValueError('HOOK_HISTORY_BOUND_CHANGED')
        pages=db['pages']
        if not isinstance(pages,list) or len(pages)>MAX_ROWS or (count>0 and not pages):
            raise ValueError('HOOK_HISTORY_PAGES_INVALID')
        local=floor;seen=0; rows=[]
        for page in pages:
            if not isinstance(page,list) or not 1<=len(page)<=200:
                raise ValueError('HOOK_HISTORY_PAGE_INVALID')
            for row in page:
                if not isinstance(row,dict) or set(row)!=FIELDS:raise ValueError('HOOK_HISTORY_ROW_INVALID')
                values={key:integer(row[key]) for key in NUMBERS}
                if not local<values['localId']<=upper or row['StrTalker']!=peer or values['CreateTime']<since or values['CreateTime']>253402300799:
                    raise ValueError('HOOK_HISTORY_ROW_SCOPE_INVALID')
                if values['IsSender'] not in {0,1} or row['StrContent'] is not None and not isinstance(row['StrContent'],str):
                    raise ValueError('HOOK_HISTORY_ROW_INVALID')
                if row['StrContent'] is not None and len(row['StrContent'])>20000:
                    raise ValueError('HOOK_HISTORY_CONTENT_TOO_LARGE')
                local=values['localId'];seen+=1
                if values['Type'] in {1,3,34,49}:
                    if (not values['MsgSvrID'] and not unresolved_outgoing(row)) or (values['MsgSvrID'] and row['MsgSvrID'] in identities):
                        raise HistoryIdentityError(row, name, duplicate=bool(values['MsgSvrID']))
                    if values['MsgSvrID']:identities[row['MsgSvrID']]=row
                rows.append({**row,'database':name,'database_generation':db['generation']})
        if seen!=count or local!=upper:raise ValueError('HOOK_HISTORY_PAGINATION_INCOMPLETE')
        if rows:active.append(name)
        all_rows.extend(rows)
        if len(all_rows)>MAX_ROWS:raise ValueError('HOOK_HISTORY_RANGE_TOO_LARGE')
    if rules.digest([[d['name'],d['generation']] for d in databases])!=scan['catalog_fingerprint']:
        raise ValueError('HOOK_HISTORY_CATALOG_DIGEST_MISMATCH')
    return all_rows,active


def validate_coverage(payload, peer, since):
    base={'schema_version','since_create_time','scans','local_pending_count'}
    if not isinstance(payload,dict) or (not base <= set(payload) or set(payload)-base-{'excluded_pre_invite_metadata','missing_callback_ids','native_invite_boundary'}):
        raise ValueError('HOOK_HISTORY_COVERAGE_INVALID')
    if payload['schema_version'] not in {'hook-history-coverage-v1','hook-history-coverage-v2'} or payload['since_create_time']!=str(since):
        raise ValueError('HOOK_HISTORY_RANGE_MISMATCH')
    if type(payload['local_pending_count']) is not int or payload['local_pending_count']!=0:
        raise ValueError('HOOK_HISTORY_LOCAL_PENDING')
    scans=payload['scans']
    if not isinstance(scans,list) or len(scans)!=2:raise ValueError('HOOK_HISTORY_TWO_SCANS_REQUIRED')
    boundary = payload.get('native_invite_boundary')
    floors = invitation_boundary(boundary) if boundary is not None else None
    if floors is not None and since != 0: raise ValueError('HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH')
    first,active=validate_scan(scans[0],peer,since,native_floors=floors)
    second,other=validate_scan(scans[1],peer,since,native_floors=floors)
    if utc(scans[1]['observed_at'])<utc(scans[0]['observed_at']):raise ValueError('HOOK_HISTORY_OBSERVATION_ORDER_INVALID')
    clocks=[scan.get('local_clock') for scan in scans]
    if any(clocks):
        if not all(clocks):raise ValueError('HOOK_HISTORY_CLOCK_INVALID')
        local_gap=(utc(clocks[1]['window']['started_at'])-utc(clocks[0]['window']['completed_at'])).total_seconds()
        backend_gap=(utc(clocks[1]['backend_started_at'])-utc(scans[0]['observed_at'])).total_seconds()
        if backend_gap >= 0 and (local_gap < 0 or abs(local_gap-backend_gap) > .2):
            raise hook_time_rules.WallClockJump('HOOK_HISTORY_CLOCK_INVALID')
        if backend_gap < 0:
            raise ValueError('HOOK_HISTORY_CLOCK_INVALID')
    if scans[0]['catalog_fingerprint']!=scans[1]['catalog_fingerprint'] or first!=second or active!=other:
        raise ValueError('HOOK_HISTORY_CHANGED_DURING_READ')
    ready=True; reason=None
    if len(active)>1:ready=False;reason='HOOK_HISTORY_CROSS_DATABASE_ORDER_UNVERIFIED'
    semantic=[]; media=[]; all_semantic=[];revoked_ids=[];quote_links={};notice_ids=[]; last_sequence=last_msg_sequence=last_time=-1
    app_messages = {}
    media_enabled=payload['schema_version']=='hook-history-coverage-v2'
    # localId is only pagination. Check native Sequence against the message
    # numbers that are present and the creation time of each semantic row.
    previous_unnumbered = False
    ordered=sorted(second,key=lambda r:integer(r['Sequence'])) if len(active)<=1 else second
    for row in ordered:
        kind=integer(row['Type'])
        if unresolved_outgoing(row):
            continue  # Preserve in rows; never admit to semantic/actor/AI facts.
        if is_friend_acceptance_notice(row):
            notice_ids.append(row['MsgSvrID'])
            continue
        if media_enabled and kind in {10000,10002}:
            from .hook_event_rules import revoked
            body=row['StrContent']
            if isinstance(body,str) and body.lstrip().startswith('<'):
                target=revoked(body)
                if target:revoked_ids.append(target)
            if kind==10000:
                if integer(row['MsgSvrID'])>0:notice_ids.append(row['MsgSvrID'])
                continue
            if not isinstance(body,str) or not body.lstrip().startswith('<') or not revoked(body):
                ready=False;reason=reason or 'HOOK_REVOKE_FIELDS_UNCONFIRMED'
            continue
        if kind==10000:continue
        if media_enabled and kind==49:
            from .hook_event_rules import app_message
            app = app_message(row['StrContent'])
            app_messages[row['MsgSvrID']] = app
            if app['kind'] == 'quote':
                quote_links[row['MsgSvrID']] = app['quote']
        if kind!=1 and not (media_enabled and kind in {3,34,49}):
            ready=False;reason=reason or 'HOOK_NATIVE_MEDIA_OR_SYSTEM_PENDING';continue
        if floors is None and integer(row['CreateTime'])==since:
            ready=False;reason=reason or 'HOOK_HISTORY_BOUNDARY_SECOND_UNRESOLVED'
        sequence,msg_sequence,created=map(integer,[row['Sequence'],row['MsgSequence'],row['CreateTime']])
        # A sole outgoing row has no competing position. For neighbors of an
        # unnumbered row, native sequence and distinct creation seconds must agree.
        unnumbered = unnumbered_outgoing(row)
        time_ordered = created > last_time if unnumbered or previous_unnumbered else created >= last_time
        numbered_ordered = msg_sequence > 0 and msg_sequence > last_msg_sequence
        if not (sequence > 0 and sequence > last_sequence and time_ordered
                and (numbered_ordered or (unnumbered and created > 0))):
            ready=False;reason=reason or 'HOOK_HISTORY_ORDER_UNRESOLVED'
        last_sequence, last_time = sequence, created
        if numbered_ordered:
            last_msg_sequence = msg_sequence
        previous_unnumbered = unnumbered
        if kind == 1 or (kind == 49 and row['MsgSvrID'] in quote_links):
            if not isinstance(row['StrContent'],str) or not row['StrContent']:
                ready=False;reason=reason or 'HOOK_HISTORY_TEXT_UNRESOLVED'
            semantic.append(row)
        else:media.append(row)
        all_semantic.append(row)
    # Systemized former rows and explicit revoke targets are removed from the
    # active context, while the raw capture and earlier MessageEvent survive.
    revoked_ids=list(dict.fromkeys(revoked_ids))
    all_semantic=[row for row in all_semantic if row['MsgSvrID'] not in revoked_ids]
    semantic=[row for row in semantic if row['MsgSvrID'] not in revoked_ids]
    media=[row for row in media if row['MsgSvrID'] not in revoked_ids]
    excluded=[]
    metadata=payload.get('excluded_pre_invite_metadata',[])
    if not isinstance(metadata,list) or len(metadata)>MAX_ROWS:raise ValueError('HOOK_HISTORY_EXCLUSION_INVALID')
    generations={d['name']:d['generation'] for d in scans[1]['databases']}
    included={r['MsgSvrID'] for r in all_semantic}
    for item in metadata:
        if (not media_enabled or not isinstance(item,dict)
                or set(item)!=({'native_msg_id','create_time','database','database_generation'} | ({'local_id'} if floors is not None else set()))
                or not integer(item['native_msg_id'])
                or (integer(item['local_id'])>integer(floors.get(item['database'],'0')) if floors is not None else integer(item['create_time'])>=since)
                or generations.get(item['database'])!=item['database_generation']
                or item['native_msg_id'] in included or item['native_msg_id'] in excluded):
            raise ValueError('HOOK_HISTORY_EXCLUSION_INVALID')
        excluded.append(item['native_msg_id'])
    missing = payload.get('missing_callback_ids', [])
    observed_ids = {r['MsgSvrID'] for r in second} | set(excluded) | set(revoked_ids)
    if (not isinstance(missing, list) or len(missing) > MAX_ROWS
            or any(not isinstance(mid, str) or not mid.isascii() or not mid.isdecimal()
                   or str(int(mid)) != mid or int(mid) <= 0 for mid in missing)
            or len(set(missing)) != len(missing) or set(missing) & observed_ids
            or (missing and not media_enabled)):
        raise ValueError('HOOK_HISTORY_CALLBACK_GAP_INVALID')
    if missing:
        ready=False;reason=reason or CALLBACK_PENDING
    app_messages = {mid: app for mid, app in app_messages.items() if mid not in revoked_ids}
    if any(app['kind'] == 'unconfirmed' for app in app_messages.values()):
        ready=False;reason=reason or APP_CONTENT_PENDING
    pending_outgoing = [row for row in second if unresolved_outgoing(row)]
    if pending_outgoing:
        ready=False;reason=reason or OUTGOING_ID_PENDING
    return {'rows':second,'text_rows':semantic,'media_rows':media,'semantic_rows':all_semantic,'ready':ready,'reason_code':reason,
            'unresolved_outgoing_rows':pending_outgoing,'missing_callback_ids':missing,
            'catalog_fingerprint':scans[1]['catalog_fingerprint'],'observed_at':scans[1]['observed_at'],
            'friend_verification_notices':[r for r in second if is_friend_verification_required_notice(r)],
            'excluded_native_ids':excluded,'revoked_native_ids':revoked_ids,'system_notice_native_ids':notice_ids,'quote_links':quote_links,'app_messages':app_messages}


def _order_witness(rows, sequence, msg_sequence, *, cursor=None):
    """Pin the original end of history and, when present, its last real number."""
    latest = next((r for r in rows if int(r['Sequence']) == sequence), None)
    if latest is None:
        return None, None
    anchors = [latest]
    if msg_sequence:
        numbered = next((r for r in rows if int(r['MsgSequence']) == msg_sequence), None)
        if numbered is None:
            return None, None
        anchors.append(numbered)
    if cursor is not None:
        anchors.append(cursor)
    # A restarted handle may have a new generation. All native row fields,
    # peer, database, local IDs and original contents must still match.
    return latest, rules.digest([{key: row[key] for key in FIELDS | {'database'}} for row in anchors])


def native_send_baseline(checked):
    """Compact immutable proof retained with the original action, not a clock."""
    if not checked['ready']: raise ValueError('HOOK_SEND_BASELINE_UNCONFIRMED')
    rows = checked['rows']
    if len({r['database'] for r in rows}) > 1:
        raise ValueError('HOOK_SEND_BASELINE_UNCONFIRMED')
    fields = ('database','localId','MsgSvrID','Sequence','MsgSequence','CreateTime','StrTalker','IsSender')
    anchor = max(rows,key=lambda r:int(r['localId'])) if rows else None
    semantic = checked['semantic_rows']
    sequence = max((int(r['Sequence']) for r in semantic), default=0)
    msg_sequence = max((int(r['MsgSequence']) for r in semantic), default=0)
    proof = {'version':1, 'catalog_fingerprint':checked['catalog_fingerprint'],
             'anchor':{k:anchor[k] for k in fields} if anchor else None,
             'sequence':str(sequence), 'msg_sequence':str(msg_sequence)}
    if anchor and (unnumbered_outgoing(anchor) or (semantic and unnumbered_outgoing(semantic[-1]))):
        _, witness = _order_witness(semantic, sequence, msg_sequence, cursor=anchor)
        if witness is None: raise ValueError('HOOK_SEND_BASELINE_UNCONFIRMED')
        proof['version'] = 2
        proof['order_witness'] = witness
    return proof


def rows_after_baseline(before, after):
    """Native cursor and message order must agree; never compare wall clocks.

    Restarted handles may differ only if the original nonempty anchor survives.
    An empty baseline across a changed catalog cannot prove the old scope.
    """
    proof = native_send_baseline(before) if 'rows' in before else before
    proof_fields = {'version','catalog_fingerprint','anchor','sequence','msg_sequence'}
    if (set(proof) not in (proof_fields, proof_fields | {'order_witness'})
            or type(proof['version']) is not int or proof['version'] not in {1, 2}
            or (proof['version'] == 2 and 'order_witness' not in proof)
            or not is_hash(proof['catalog_fingerprint'])
            or ('order_witness' in proof and (proof['anchor'] is None or not is_hash(proof['order_witness'])))):
        raise ValueError('HOOK_SEND_BASELINE_UNCONFIRMED')
    sequence, msg_sequence = integer(proof['sequence']), integer(proof['msg_sequence'])
    current = after['rows']; anchor = proof['anchor']
    if anchor is None:
        if proof['catalog_fingerprint'] != after['catalog_fingerprint']: return []
        return [r for r in current if not unnumbered_outgoing(r)]
    fields = ('database','localId','MsgSvrID','Sequence','MsgSequence','CreateTime','StrTalker','IsSender')
    if not isinstance(anchor,dict) or set(anchor) != set(fields):
        raise ValueError('HOOK_SEND_BASELINE_UNCONFIRMED')
    if any(r['database'] != anchor['database'] for r in current): return []
    current_anchor = next((r for r in current if all(r[k] == anchor[k] for k in fields)), None)
    if current_anchor is None: return []
    if unnumbered_outgoing(current_anchor) or 'order_witness' in proof:
        if not after['ready'] and after.get('reason_code') != OUTGOING_ID_PENDING: return []
        # V1 image permits pinned the business rows only. New permits also pin
        # the type and contents of an older row that landed last in pagination.
        if proof['version'] == 1 and (current_anchor['Type'] != '3' or not unnumbered_outgoing(current_anchor)
                                      or msg_sequence <= 0): return []
        cursor = current_anchor if proof['version'] == 2 else None
        latest, witness = _order_witness(after['semantic_rows'], sequence, msg_sequence, cursor=cursor)
        if witness is None or witness != proof.get('order_witness'):
            return []
        # A late-arriving old message may end local pagination long before the
        # actual end of the chat. Require the cursor AND both native maxima.
        strict_time = integer(current_anchor['CreateTime']) if unnumbered_outgoing(current_anchor) else -1
        if unnumbered_outgoing(latest): strict_time = max(strict_time, integer(latest['CreateTime']))
        return [r for r in current if integer(r['localId']) > integer(anchor['localId'])
                and integer(r['CreateTime']) > strict_time and integer(r['CreateTime']) >= integer(latest['CreateTime'])
                and integer(r['Sequence']) > sequence
                and integer(r['MsgSequence']) > msg_sequence]
    return [r for r in current if integer(r['localId']) > integer(anchor['localId'])
            and (r['Type'] == '10000' or (integer(r['Sequence']) > sequence
                 and integer(r['MsgSequence']) > msg_sequence))]


def invitation_boundary(value):
    """Validate a durable pre-UI metadata fence, independent of every wall clock."""
    if (not isinstance(value, dict) or set(value) != {'version','self_wxid','account_epoch','process_generation','databases'}
            or type(value['version']) is not int or value['version'] != 1
            or not all(isinstance(value[k], str) and value[k] for k in ('self_wxid','account_epoch','process_generation'))
            or not isinstance(value['databases'], list) or not 1 <= len(value['databases']) <= 256):
        raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
    result = {}
    for db in value['databases']:
        if (not isinstance(db, dict) or set(db) != {'name','generation','anchor'}
                or not isinstance(db['name'], str) or not re.fullmatch(r'MSG(?:0|[1-9][0-9]*)\.db', db['name'])
                or db['name'] in result or not is_hash(db['generation'])):
            raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
        row = db['anchor']
        if row is not None:
            if not isinstance(row, dict) or set(row) not in (set(INVITATION_ANCHOR_FIELDS),set(INVITATION_ANCHOR_FIELDS)-{'Type','IsSender'}):
                raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
            for v in row.values(): integer(v)
            if 'IsSender' in row and row['IsSender'] not in {'0','1'}: raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
            if not 0 < integer(row['localId']) <= 2**63-1: raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
        result[db['name']] = row['localId'] if row else '0'
    return result
