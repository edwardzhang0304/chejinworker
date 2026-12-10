"""Retire only old acknowledged raw bytes; preserve pending/unknown journals."""
from .c1_receipts import settled_contact_not_found
from .performance_evidence import cleanup_measurement
import hashlib,json,re
from datetime import datetime,timedelta,timezone
from pathlib import Path
import errno
import os
import shutil
from .atomic_json import atomic_json
from . import storage
from .sqlite_contention import maintenance_batch, MAINTENANCE_BUSY
from .shared_rules import hook_contract_rules as rules
from .hook_delivery_lifecycle import envelope_for, terminal_delivery
from .hook_voice_receipts import acknowledged
from .hook_callback_contract import INBOX_RETENTION_DAYS
from .storage_maintenance import LOW_DISK_BYTES, safe_path

FIELDS=('receive_seq','event_uuid','self_wxid','account_epoch','process_generation','raw_digest','retired_at')


def inbox_under_disk_pressure():
    # SQLite reuses freed pages before growing the database. Counting those
    # pages prevents purging recent history repeatedly on a small volume.
    try:
        free = shutil.disk_usage(storage.DB_FILE.parent).free
    except OSError:
        return False  # Unknown free space authorizes only ordinary age-based cleanup.
    if free >= LOW_DISK_BYTES:
        return False
    with storage.db_connection() as conn:
        pages = conn.execute('PRAGMA freelist_count').fetchone()[0]
        page_bytes = conn.execute('PRAGMA page_size').fetchone()[0]
    return free + pages * page_bytes < LOW_DISK_BYTES


def _has_unresolved_send(root):
    root = Path(root)
    if (root/'sends').is_symlink() or (root/'send-receipts').is_symlink():
        raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
    for intent in (root / 'sends').glob('*/*/*/intent.json'):
        if intent.is_symlink() or any(parent.is_symlink() for parent in list(intent.parents)[:3]):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        saved = rules.loads(intent.read_bytes())
        action = saved.get('reply_action_id')
        if not rules.identifier(action):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        receipt = root / 'send-receipts' / f'{action}.json'
        settled = rules.loads(receipt.read_bytes()) if receipt.is_file() and not receipt.is_symlink() else {}
        if settled.get('local_send_observed') is not True and settled.get('physical_send_attempted') is not False:
            return True
    return False


def _inbox_page(conn, cutoff, limit):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'hook_raw_inbox','hook_observation_projection'}.issubset(names):
        return [], 0
    cursor = conn.execute("SELECT value FROM client_settings WHERE key='hook_retention_scan_v1'").fetchone()
    after = rules.loads(cursor[0]).get('receive_seq', 0) if cursor else 0
    if type(after) is not int or after < 0:
        raise ValueError('HOOK_RETENTION_CURSOR_INVALID')
    query = '''SELECT i.receive_seq FROM hook_raw_inbox i JOIN hook_observation_projection p
        ON p.receive_seq=i.receive_seq WHERE i.receive_seq>? AND i.received_at<? ORDER BY i.receive_seq LIMIT ?'''
    rows = conn.execute(query, (after, cutoff, limit)).fetchall()
    return [r[0] for r in rows], after


# Old archives contain the complete envelope. New ordinary receipts retain the
# verified IDs and digest, without archiving another copy of the message text.
_RETIRED_GENERATION = "coalesce(json_extract(record_json,'$.process_generation'),json_extract(json_extract(record_json,'$.payload_json'),'$.process_generation'))"
_RETIRED_PEER = "coalesce(json_extract(record_json,'$.peer_wxid'),json_extract(json_extract(record_json,'$.payload_json'),'$.peer_wxid'))"
_RETIRED_SCOPE = f"json_extract(record_json,'$.self_wxid'),json_extract(record_json,'$.account_epoch'),{_RETIRED_GENERATION},{_RETIRED_PEER}"
_RETIRED_SEQ = "json_extract(record_json,'$.receive_seq')"


def retired_peer_facts(conn, scope, peer, *, with_ids=False):
    args = (scope.self_wxid, scope.account_epoch, scope.process_generation, peer)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name IN "
              "('hook_retired_voice_watermarks','hook_retired_deliveries')")}
    voice_seq = 0
    if 'hook_retired_voice_watermarks' in tables:
        voice_seq = conn.execute('''SELECT coalesce(max(receive_seq),0) FROM hook_retired_voice_watermarks
            WHERE self_wxid=? AND account_epoch=? AND process_generation=? AND peer_wxid=?''', args).fetchone()[0]
    if 'hook_retired_deliveries' not in tables:
        return voice_seq, set()
    criteria = f"({_RETIRED_SCOPE})=(?,?,?,?)"
    newest = conn.execute(f"SELECT coalesce(max({_RETIRED_SEQ}),0) FROM hook_retired_deliveries WHERE {criteria}", args).fetchone()[0]
    if not with_ids or not newest:
        return max(newest, voice_seq), set()
    ids = conn.execute(f"""SELECT DISTINCT CASE WHEN m.type='object' THEN json_extract(m.value,'$.native_msg_id') ELSE m.value END
        FROM hook_retired_deliveries JOIN json_each(coalesce(json_extract(record_json,'$.message_ids'),
        json_extract(json_extract(record_json,'$.payload_json'),'$.messages'))) m WHERE {criteria}""", args)
    return max(newest, voice_seq), {str(row[0]) for row in ids}


def _archive_delivery(row):
    record = dict(row)
    if record['status'] == 'stored':
        envelope = rules.loads(record.pop('payload_json'))
        record.update(archive_version=2, process_generation=envelope['process_generation'],
                      peer_wxid=envelope['peer_wxid'], message_ids=[m['native_msg_id'] for m in envelope['messages']])
    # Authorization replacement retains its original envelope and full proof.
    return row['event_uuid'], rules.canonical(record)


def _retire_observation(conn, seq, private_root, cutoff, now):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    row = conn.execute("""SELECT i.receive_seq,i.event_uuid,i.self_wxid,i.account_epoch,i.process_generation,
        i.raw_digest,i.received_at,p.projection_json,p.projection_digest FROM hook_raw_inbox i
        JOIN hook_observation_projection p ON p.receive_seq=i.receive_seq
        WHERE i.receive_seq=? AND i.received_at<?""", (seq, cutoff)).fetchone()
    if row is None:
        return 0
    if hashlib.sha256(row['projection_json'].encode()).hexdigest()!=row['projection_digest']:
        raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
    projection=rules.loads(row['projection_json'])
    if (projection.get('receive_seq') != seq or projection.get('event_uuid') != row['event_uuid']
            or projection.get('raw_evidence_digest') != row['raw_digest'] or projection.get('observed_at') != row['received_at']):
        raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
    if projection.get('status')!='projected':return 0
    observations=projection['observations'];stored=set()
    if 'hook_delivery_outbox' in names:
        for delivered in conn.execute("SELECT * FROM hook_delivery_outbox WHERE receive_seq=? AND status='stored'", (seq,)):
            if not delivered['receipt_json']:
                return 0
            envelope = envelope_for(delivered)
            rules.validate_receipt(envelope, rules.loads(delivered['receipt_json']))
            stored.update((envelope['peer_wxid'],m['native_msg_id']) for m in envelope['messages'])
    ready=True
    voice_peers = set()
    for item in observations:
        mid=item.get('native_msg_id');kind=item['message_type'];state=item['disposition']
        if item.get('reason_code')=='HOOK_GROUP_EXCLUDED':continue
        if kind=='voice':
            if 'hook_voice_attempts' not in names:ready=False;break
            voice=conn.execute('SELECT * FROM hook_voice_attempts WHERE self_wxid=? AND account_epoch=? AND native_msg_id=?',
                (row['self_wxid'],row['account_epoch'],mid)).fetchone()
            if voice is None or voice['state'] not in {'transcribed','failed'}:ready=False;break
            if not acknowledged(private_root, dict(voice)):return 0
            if state == 'parent_lookup_required':
                if voice['process_generation'] != row['process_generation'] or not voice['peer_wxid']:
                    return 0
                voice_peers.add(voice['peer_wxid'])
                continue
            if state != 'message_candidate' or (item.get('peer_wxid'), mid) not in stored:return 0
        elif state!='message_candidate' or (item.get('peer_wxid'),mid) not in stored:
            ready=False;break
    if not ready:return 0
    deliveries=[]
    if 'hook_delivery_outbox' in names:
        deliveries=conn.execute('SELECT * FROM hook_delivery_outbox WHERE receive_seq=?',(row['receive_seq'],)).fetchall()
        # Pending delivery is retained work, not a corrupt inbox. A
        # malformed coverage proof still raises and rolls back below.
        if any(not terminal_delivery(d) for d in deliveries):return 0
    raw = conn.execute('SELECT raw_body FROM hook_raw_inbox WHERE receive_seq=?', (seq,)).fetchone()[0]
    if hashlib.sha256(raw).hexdigest() != row['raw_digest']:
        raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
    # A peerless audio callback has no delivery envelope of its own. Retain its
    # sequence for the verified voice peer in the same transaction as retirement.
    if voice_peers:
        conn.execute('''CREATE TABLE IF NOT EXISTS hook_retired_voice_watermarks (
            self_wxid TEXT NOT NULL, account_epoch TEXT NOT NULL, process_generation TEXT NOT NULL,
            peer_wxid TEXT NOT NULL, receive_seq INTEGER NOT NULL,
            PRIMARY KEY(self_wxid,account_epoch,process_generation,peer_wxid))''')
        conn.executemany('''INSERT INTO hook_retired_voice_watermarks VALUES (?,?,?,?,?)
            ON CONFLICT(self_wxid,account_epoch,process_generation,peer_wxid) DO UPDATE
            SET receive_seq=max(receive_seq,excluded.receive_seq)''',
            [(row['self_wxid'],row['account_epoch'],row['process_generation'],peer,seq) for peer in voice_peers])
    receipts = [_archive_delivery(d) for d in deliveries]
    conn.execute('CREATE TABLE IF NOT EXISTS hook_retired_observations (receive_seq INTEGER PRIMARY KEY,event_uuid TEXT NOT NULL,self_wxid TEXT NOT NULL,account_epoch TEXT NOT NULL,process_generation TEXT NOT NULL,raw_digest TEXT NOT NULL,retired_at TEXT NOT NULL)')
    if tuple(x['name'] for x in conn.execute('PRAGMA table_info(hook_retired_observations)'))!=FIELDS:raise ValueError('HOOK_RETENTION_SCHEMA_INVALID')
    conn.execute('INSERT INTO hook_retired_observations VALUES (?,?,?,?,?,?,?)',tuple(row[k] for k in FIELDS[:-1])+(now.isoformat(),))
    if 'hook_delivery_outbox' in names:
        conn.execute('CREATE TABLE IF NOT EXISTS hook_retired_deliveries (event_uuid TEXT PRIMARY KEY,record_json TEXT NOT NULL,retired_at TEXT NOT NULL)')
        conn.execute(f"CREATE INDEX IF NOT EXISTS hook_retired_peer_sequence ON hook_retired_deliveries({_RETIRED_SCOPE},{_RETIRED_SEQ})")
        for event_id, receipt in receipts:
            conn.execute('INSERT INTO hook_retired_deliveries VALUES (?,?,?)', (event_id, receipt, now.isoformat()))
            conn.execute('DELETE FROM hook_delivery_outbox WHERE event_uuid=?', (event_id,))
    conn.execute('DELETE FROM hook_observation_projection WHERE receive_seq=?',(row['receive_seq'],))
    conn.execute('DELETE FROM hook_raw_inbox WHERE receive_seq=?',(row['receive_seq'],))
    return len(raw)


def _advance_inbox_cursor(conn, seq, now):
    conn.execute("""INSERT INTO client_settings(key,value,updated_at) VALUES ('hook_retention_scan_v1',?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
        (rules.canonical({'receive_seq': seq}), now.isoformat()))


@cleanup_measurement
def retire_inbox(private_root, *, retention_days=INBOX_RETENTION_DAYS, now=None, limit=100, disk_pressure=None):
    """Use the live volume unless a pressure observation is supplied for replay."""
    if type(retention_days) is not int or retention_days<1 or not 1<=limit<=1000:
        raise ValueError('HOOK_RETENTION_POLICY_INVALID')
    now = now or datetime.now(timezone.utc)
    live_volume = disk_pressure is None
    if live_volume:
        disk_pressure = inbox_under_disk_pressure()
    cutoff = (now - timedelta(days=0 if disk_pressure else retention_days)).isoformat()
    count = released = 0
    with storage.db_connection() as conn:
        scanned = maintenance_batch(conn, _inbox_page, cutoff, limit + 1)
        deferred = scanned is MAINTENANCE_BUSY
        more = False
        if not deferred:
            page, previous = scanned
            if page and _has_unresolved_send(private_root):
                return {'retired_rows': 0, 'released_bytes': 0, 'pending_records_deleted': False,
                        'deferred': False, 'more': False, 'unresolved_send_hold': True}
            more = len(page) > limit
            last = previous
            for seq in page[:limit]:
                size = maintenance_batch(conn, _retire_observation, seq, private_root, cutoff, now)
                if size is MAINTENANCE_BUSY:
                    deferred = True
                    break
                if size:
                    count += 1
                    released += size
                last = seq
                if size and disk_pressure and live_volume and not inbox_under_disk_pressure():
                    # Stop early expiration as soon as the committed free pages suffice.
                    more = True
                    break
            if not more and not deferred:
                last = 0
            if last != previous:
                advanced = maintenance_batch(conn, _advance_inbox_cursor, last, now)
                deferred |= advanced is MAINTENANCE_BUSY
    return {'retired_rows': count, 'released_bytes': released, 'pending_records_deleted': False, 'deferred': deferred, 'more': more}


def _c1_visual_retention_days(root, task_id, success_days, failure_days):
    finished = root/'finished'/f'{task_id}.json'
    if not finished.is_file() or not safe_path(finished, root):
        return None
    folders = list((root/'invites').glob(f'*/{task_id}'))
    if len(folders) != 1 or not safe_path(folders[0], root):
        return None
    folder = folders[0]
    try:
        finish = rules.loads(finished.read_bytes())
        if finish.get('finished') is not True or finish.get('flow_id') != task_id:
            return None
        sent, result = folder/'backend-submission-receipt.json', folder/'backend-result-receipt.json'
        if sent.exists():
            if result.exists() or not safe_path(sent, root):
                return None
            task = rules.loads(sent.read_bytes())['task']
            if (task.get('id'), task.get('status'), task.get('result_code')) == (task_id, 'completed', 'invite_sent'):
                return success_days
            return None
        pre_ui = folder/'pre-ui.json'
        if not all(path.is_file() and safe_path(path, root) for path in (result, pre_ui)):
            return None
        proof = rules.loads(result.read_bytes())
        if proof.get('id') != task_id:
            return None
        if proof.get('status') == 'completed' and proof.get('result_code') == 'already_friend':
            receipt, days = proof['success_receipt'], success_days
            if receipt.get('result_code') != 'already_friend':
                return None
        elif settled_contact_not_found(proof.get('status'), proof.get('error_code')):
            receipt, days = proof['failure_receipt'], failure_days
            if receipt.get('error_code') != proof['error_code']:
                return None
        else:
            return None
        source = rules.loads(pre_ui.read_bytes())
        identity = ('task_id', 'flow_id', 'worker_id', 'client_instance_id', 'lease_fencing_token')
        if (receipt.get('task_type') == 'add_friend' and receipt.get('task_id') == task_id
                and receipt.get('flow_id') == task_id and receipt.get('worker_id') == folder.parent.name
                and all(source[k] and source[k] == receipt[k] for k in identity)):
            return days
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        pass  # Unreadable or mismatched evidence cannot authorize removal.
    return None


@cleanup_measurement
def retire_c1_roi(private_root,*,retention_days,now=None,artifact_root=None,failure_retention_days=30):
    now=now or datetime.now(timezone.utc);root=Path(private_root);removed=0
    areas=[root/'roi']
    if artifact_root is not None:areas.append(Path(artifact_root)/'tasks')
    for folder in (folder for area in areas if area.is_dir() and not area.is_symlink() for folder in area.iterdir()):
        if not folder.is_dir() or folder.is_symlink() or not rules.identifier(folder.name):continue
        if not safe_path(folder, folder.parent):continue
        files=list(folder.rglob('*'))
        if any(not safe_path(f, folder) for f in files):continue
        days = _c1_visual_retention_days(root, folder.name, retention_days, failure_retention_days)
        if days is None:
            continue
        cutoff = (now - timedelta(days=days)).timestamp()
        if max((f.stat().st_mtime for f in files if f.is_file()),default=folder.stat().st_mtime)>=cutoff:continue
        if folder.parent == root/'roi':
            shutil.rmtree(folder)
            removed += 1
            continue
        # A task can also contain another owner's OCR runs or send evidence.
        # Only the C1 screenshot and OCR subdirectories belong to this receipt.
        owned = [folder/name for name in ('screenshots', 'ocr') if (folder/name).is_dir()]
        for path in owned:
            shutil.rmtree(path)
        removed += bool(owned)
    return removed


@cleanup_measurement
def retire_history_artifacts(private_root, *, retention_days, now=None, limit=100, settled_send_root=None):
    """Retire acknowledged raw files, keeping receipts and exact file hashes.

    Called by the single dispatcher only when no Flow is active. Unresolved
    physical sends hold all history evidence. Shared captures referenced by a
    recent or unconfirmed sync are protected, even when an older sync is ready.
    Old packages without the receipt digest/index remain conservatively intact.
    """
    if type(retention_days) is not int or retention_days < 1 or not 1 <= limit <= 1000:
        raise ValueError('HOOK_RETENTION_POLICY_INVALID')
    root = Path(private_root)
    index_root = root / 'history-artifact-index'
    result = {'retired_captures': 0, 'released_bytes': 0, 'unresolved_send_hold': False}
    if root.is_symlink() or index_root.is_symlink() or not (index_root.is_dir() or (root/'history-retries').is_dir()):
        return result
    for directory in ('sends','send-receipts','history-receipts','history-captures','history-coverage','history-artifact-index/retired','history-artifact-index/completed'):
        if (root / directory).is_symlink():
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
    if settled_send_root is None and _has_unresolved_send(root):
        result['unresolved_send_hold'] = True
        return result
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=retention_days)).timestamp()
    # These are diagnostic retry counters. Replay reads the original captures,
    # receipts and send journals. Only remove files matching the producer format.
    retry_dir = root/'history-retries'
    if settled_send_root is None and retry_dir.is_dir() and safe_path(retry_dir, root):
        removed = 0
        for path in retry_dir.glob('*.json'):
            if removed >= limit:
                break
            if not rules.identifier(path.stem) or not safe_path(path, retry_dir):
                continue
            stat = path.stat()
            if stat.st_mtime >= cutoff or stat.st_size > 8192:
                continue
            try:
                event = rules.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if (not isinstance(event, dict) or event.get('physical_send_retried') is not False
                    or event.get('reason_code') not in {'HOOK_HISTORY_CALLBACK_BARRIER_CHANGED',
                        'HOOK_HISTORY_LOCAL_PENDING','HOOK_HISTORY_CALLBACK_NOT_LANDED','HOOK_APP_CONTENT_UNCONFIRMED'}
                    or type(event.get('attempt')) is not int or type(event.get('retry_allowed')) is not bool):
                continue
            path.unlink()
            removed += 1
            result['released_bytes'] += stat.st_size
    eligible, protected = [], set()
    for path in sorted(index_root.glob('*.json')):
        if path.is_symlink() or not rules.identifier(path.stem):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        index = rules.loads(path.read_bytes())
        retired = index_root / 'retired' / path.name
        complete = index_root / 'completed' / path.name
        if complete.is_file():
            continue
        files = index.get('files')
        if (index.get('schema_version') != 'hook-history-artifacts-v1'
                or index.get('capture_id') != path.stem or not isinstance(files, dict)):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        for name, digest in files.items():
            relative = Path(name)
            if (len(relative.parts) != 2 or relative.parts[0] not in {'history-captures', 'history-coverage'}
                    or relative.suffix != '.json'
                    or not (rules.identifier(relative.stem) if relative.parts[0] == 'history-coverage' else re.fullmatch(r'[0-9a-f]{64}', relative.stem))
                    or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                    or (root / relative.parts[0]).is_symlink() or (root / relative).is_symlink()):
                raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        coverage = root / 'history-coverage' / f'{path.stem}.json'
        receipt = root / 'history-receipts' / f'{path.stem}.json'
        ack = rules.loads(receipt.read_bytes()) if receipt.is_file() and not receipt.is_symlink() else {}
        settled=True
        if settled_send_root is not None:
            action=index.get('retained_reply_action_id')
            if not rules.identifier(action):raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
            send_area=Path(settled_send_root)/'send-receipts'
            if send_area.is_symlink():raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
            send_receipt=send_area/f'{action}.json'
            saved=rules.loads(send_receipt.read_bytes()) if send_receipt.is_file() and not send_receipt.is_symlink() else {}
            settled=saved.get('local_send_observed') is True or saved.get('physical_send_attempted') is False
        planned=rules.loads(retired.read_bytes()) if retired.is_file() else None
        if planned and (planned.get('capture_id')!=path.stem or planned.get('index_digest')!=rules.digest(index)):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        ready = (settled and (ack.get('history_ready') is True or settled_send_root is not None and ack.get('reason_code')=='HOOK_NATIVE_SEND_ACTOR_PENDING') and ack.get('capture_id') == path.stem
            and ack.get('coverage_digest') == index.get('coverage_digest')
            and (bool(planned) or coverage.is_file() and rules.digest(rules.loads(coverage.read_bytes())) == ack.get('coverage_digest'))
            and path.stat().st_mtime < cutoff)
        if ready:
            eligible.append((path, index))
        else:
            protected.update(files)
    # Unprocessed old indexes also protect shared files in this bounded pass.
    for _, index in eligible[limit:]:
        protected.update(index['files'])
    from .hook_formal_c1 import _save
    for path, index in eligible[:limit]:
        intent_path=index_root/'retired'/path.name
        complete_path=index_root/'completed'/path.name
        plan=rules.loads(intent_path.read_bytes()) if intent_path.is_file() else None
        planned_names=plan.get('retired_files') if plan else None
        if plan and (not isinstance(planned_names,list) or any(name not in index['files'] for name in planned_names)):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        # A partial retirement can finish its original decision; shared files
        # newly in use are rechecked and held, never silently treated as deleted.
        names=planned_names if plan else [name for name in index['files'] if name not in protected
            and (root/name).is_file() and (root/name).stat().st_mtime<cutoff]
        if not names:
            continue
        for name in names:
            target=root/name
            if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest()!=index['files'][name]:
                raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        if not plan:
            _save(intent_path, {'capture_id':index['capture_id'],'index_digest':rules.digest(index),
                'retired_at':now.isoformat(),'retired_files':names})
        held=False
        for name in names:
            target=root/name
            if not target.exists():continue
            if name in protected or target.stat().st_mtime>=cutoff:
                held=True;continue
            result['released_bytes']+=target.stat().st_size
            target.unlink()
        if not held:
            _save(complete_path,{'capture_id':index['capture_id'],'index_digest':rules.digest(index),
                'retirement_complete':True,'completed_at':now.isoformat()})
            result['retired_captures']+=1
    return result


class HistoryArtifactBudget:
    """One dispatcher owns writes; settlement metadata remains writable at cap."""
    CAPTURE_DIRECTORIES = ('history-captures', 'history-coverage')
    SETTLEMENT_DIRECTORIES = ('history-receipts', 'history-artifact-index')
    DIRECTORIES = (*CAPTURE_DIRECTORIES, *SETTLEMENT_DIRECTORIES, 'history-retries')

    def __init__(self, root, *, maximum_bytes, retention_days):
        if type(maximum_bytes) is not int or maximum_bytes <= 0:
            raise ValueError('HOOK_RETENTION_POLICY_INVALID')
        self.root=Path(root)
        self.maximum_bytes=maximum_bytes
        self.retention_days=retention_days
        self.used=None
        self.blocked_path = self.root / 'history-capacity-wait.json'
        self.required_bytes = 0
        self.blocked_record = None
        if self.blocked_path.exists():
            blocked = rules.loads(self.blocked_path.read_bytes())
            self.required_bytes = blocked['required_bytes']
            self.blocked_record = blocked['record']
            if type(self.required_bytes) is not int or self.required_bytes <= 0:
                raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        # The staging filename records the exact size before the first data byte.
        # Even if the volume cannot allocate another journal, restart can see the wait.
        self.staging = self.root / 'history-writes'
        self.interrupted = {}
        for category in self.DIRECTORIES:
            directory = self.staging/category
            for entry in directory.glob('*.part'):
                size, separator, filename = entry.name[:-5].partition('-')
                if (not separator or not size.isascii() or not size.isdecimal() or int(size) <= 0
                        or not filename.endswith('.json') or not safe_path(entry, self.root) or not entry.is_file()):
                    raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
                self.interrupted[entry] = int(size)
                self._release_fragment(entry, int(size))
        self.ready = not (self.required_bytes or self.interrupted)

    @staticmethod
    def _release_fragment(stage, expected_size):
        # Free space occupied by an incomplete scratch file; its name remains
        # the wait record even on a volume that cannot allocate a single byte.
        if 0 < stage.stat().st_size < expected_size:
            with stage.open('r+b') as stream:
                stream.truncate(0)

    @property
    def ready(self):
        # Space can change between startup and the next dispatcher tick.
        if self._ready and self.interrupted:
            return self._fits_required()
        return self._ready

    @ready.setter
    def ready(self, value):
        self._ready = value

    def _fits_required(self):
        file_bytes = self.required_bytes
        quota_bytes = self.required_bytes
        for stage, size in self.interrupted.items():
            file_bytes = max(file_bytes, size)
            if stage.parent.name in self.CAPTURE_DIRECTORIES:
                category = stage.parent.name
                filename = stage.name[:-5].partition('-')[2]
                target = self.root/category/filename
                replaced = target.stat().st_size if category == 'history-captures' and target.is_file() else 0
                quota_bytes = max(quota_bytes, size - replaced)
        if self.used + max(1, quota_bytes) > self.maximum_bytes:
            return False
        if not file_bytes:
            return True
        return self._volume_fits(file_bytes)

    def _volume_fits(self, file_bytes):
        try:
            return shutil.disk_usage(self.root).free >= file_bytes
        except OSError:
            return False

    def _clear_shortfall(self):
        self.blocked_path.unlink(missing_ok=True)
        self.required_bytes, self.blocked_record = 0, None

    def _refresh_ready(self, *, finish_sweep=False):
        self.ready = self._fits_required()
        if self.ready and self.required_bytes:
            self._clear_shortfall()
        if self.ready and finish_sweep:
            # These are unpublished writes, never source messages or receipts.
            # Leave complete staging files to the replay that can verify their content.
            for stage, size in list(self.interrupted.items()):
                if stage.stat().st_size < size:
                    stage.unlink()
                    del self.interrupted[stage]

    def _record_shortfall(self, charge, record):
        self.ready = False
        if (charge, record) != (self.required_bytes, self.blocked_record):
            self.root.mkdir(parents=True, exist_ok=True)
            atomic_json(self.blocked_path, {'required_bytes': charge, 'record': record})
            self.required_bytes, self.blocked_record = charge, record

    def _size(self):
        total=0
        for name in self.CAPTURE_DIRECTORIES:
            area=self.root/name
            if area.is_symlink():
                raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
            for path in area.rglob('*.json'):
                if path.is_symlink():
                    raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
                total+=path.stat().st_size
        return total

    def begin_capture(self, *, allow_retire):
        # Retirement runs before any page is used by this capture, never in the
        # middle of publishing its index. Current/unknown sends still hold it.
        margin=min(self.maximum_bytes//10,2*1024*1024)
        if not self.ready or self.used is None or self.used>=self.maximum_bytes-margin:
            self.used=self._size()
            if allow_retire and (not self._fits_required() or self.used>=self.maximum_bytes-margin):
                retire_history_artifacts(self.root,retention_days=self.retention_days)
                self.used=self._size()
        self._refresh_ready(finish_sweep=allow_retire)

    def save(self, path, value, *, settlement=False):
        path=Path(path)
        relative=path.relative_to(self.root)
        if (len(relative.parts) != 2 or relative.parts[0] not in self.DIRECTORIES
                or path.suffix != '.json' or (settlement and relative.parts[0] not in self.SETTLEMENT_DIRECTORIES)
                or not safe_path(path, self.root)):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        data = rules.canonical(value).encode('utf-8')
        size = len(data)
        previous_size = 0
        if path.exists():
            original = path.read_bytes()
            if original == data:
                return
            # Old workers could leave part of a content-addressed capture under
            # its final name. Only the exact original can repair that prefix.
            if (relative.parts[0] != 'history-captures' or path.name != hashlib.sha256(data).hexdigest()+'.json'
                    or len(original) >= size or not data.startswith(original)):
                raise ValueError('HOOK_HISTORY_LOCAL_EVIDENCE_CHANGED')
            previous_size = len(original)
        if self.used is None:
            self.used = self._size()
        charge = size - previous_size if relative.parts[0] in self.CAPTURE_DIRECTORIES else 0
        if charge and self.used + charge > self.maximum_bytes:
            self.used = self._size()
            if self.used + charge > self.maximum_bytes:
                self._record_shortfall(charge, relative.as_posix())
                raise ValueError('HOOK_HISTORY_STORAGE_CAPACITY_EXCEEDED')
        stage = self.staging / relative.parent / f'{size}-{path.name}.part'
        if not safe_path(stage, self.root):
            raise ValueError('HOOK_RETENTION_EVIDENCE_CHANGED')
        if stage in self.interrupted and not self._volume_fits(size):
            self.ready = False
            raise ValueError('HOOK_HISTORY_STORAGE_CAPACITY_EXCEEDED')
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            stage.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # Only the single dispatcher writes this root. On retry it has the
            # complete original again. The public path never exposes a short write.
            complete_stage = stage in self.interrupted and stage.stat().st_size == size
            mode = 'r+b' if complete_stage else ('wb' if stage in self.interrupted else 'xb')
            with stage.open(mode) as stream:
                os.chmod(stage, 0o600)
                if complete_stage:
                    if stream.read() != data:
                        raise ValueError('HOOK_HISTORY_LOCAL_EVIDENCE_CHANGED')
                elif stream.write(data) != size:
                    raise OSError(errno.ENOSPC, 'Incomplete history write')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, path)
        except OSError as exc:
            if stage.is_file():
                self.interrupted[stage] = size
            if exc.errno not in {errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC)} and getattr(exc, 'winerror', None) not in {39,112}:
                raise
            self.ready = False
            if stage in self.interrupted:
                self._release_fragment(stage, size)
            else:
                self._record_shortfall(size, relative.as_posix())
            raise ValueError('HOOK_HISTORY_STORAGE_CAPACITY_EXCEEDED') from exc
        self.interrupted.pop(stage, None)
        self.used += charge
        if (charge, relative.as_posix()) == (self.required_bytes, self.blocked_record):
            self._clear_shortfall()
        self._refresh_ready()


RECONCILIATION_RESERVE_BYTES=32*1024*1024


def reconciliation_budget(private_root, *, retention_days):
    root=Path(private_root)
    reserve=root/'history-reconcile'
    retire_history_artifacts(reserve,retention_days=retention_days,settled_send_root=root)
    return HistoryArtifactBudget(reserve,maximum_bytes=RECONCILIATION_RESERVE_BYTES,
        retention_days=retention_days)
