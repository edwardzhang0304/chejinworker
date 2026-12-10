"""Select related export evidence using IDs; timestamps bridge failures without IDs."""
from collections import defaultdict
from datetime import datetime
import json
from pathlib import PureWindowsPath
import zipfile

from .incident_evidence import INCIDENT_MERGE_WINDOW_SECONDS


def timestamp(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def identifiers(row):
    links = set()
    for obj in (row, row.get('related_ids'), row.get('metadata')):
        if not isinstance(obj, dict):
            continue
        for key in ('task_id', 'incident_id', 'flow_id', 'process_run_id', 'reply_action_id',
                    'outbox_id', 'sidecar_run_id', 'fault_fingerprint'):
            value = obj.get(key)
            if isinstance(value, str) and 0 < len(value) <= 128:
                links.add((key, value))
    return links


def incident_records(path, expired):
    """Use original occurrence links and task paths without opening image/receipt bodies."""
    key = path.name.removesuffix('.incident.json').removesuffix('.zip')
    if path.name.endswith('.incident.json'):
        with path.open('rb') as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError('incident_header_limit')
        header = json.loads(raw)
        if not isinstance(header, dict):
            raise ValueError('invalid_manifest')
        return [dict(header, incident_id=key)]
    with zipfile.ZipFile(path) as archive:
        def read(info):
            if info.file_size > 256 * 1024 or expired():
                raise ValueError('incident_header_limit')
            obj = json.loads(archive.read(info))
            if not isinstance(obj, dict):
                raise ValueError('invalid_incident_record')
            return obj

        records = [dict(read(archive.getinfo('manifest.json')), incident_id=key)]
        for info in archive.infolist():
            if not info.filename.endswith('.json'):
                continue
            if info.filename.startswith('occurrences/'):
                row = read(info)
                records.append(dict(row, incident_id=key, created_at=row.get('occurred_at')))
            elif info.filename.startswith('evidence-index/'):
                for item in read(info).get('files', []):
                    if not isinstance(item, dict) or not isinstance(item.get('source_path'), str):
                        continue
                    parts = PureWindowsPath(item['source_path']).parts
                    for i in range(len(parts)-2):
                        if tuple(p.lower() for p in parts[i:i+2]) == ('artifacts', 'tasks'):
                            records.append({'incident_id':key, 'task_id':parts[i+2]})
                            break
        return records


def related_evidence(manifests, latest_ids, logs, pending_tasks):
    """Follow retry links across restarts, including earlier tasks with the same action."""
    rows = [*manifests, *logs]
    anchors = [r for r in manifests if r.get('incident_id') in latest_ids]
    if not anchors and rows and not latest_ids:
        faults = [r for r in rows if r.get('error_code') or r.get('incident_id')]
        anchors = [max(faults or rows, key=lambda r: timestamp(r.get('created_at')) or 0)]
    links = {('task_id', task) for task in pending_tasks}
    links.update(('incident_id', value) for value in latest_ids)
    for row in anchors:
        links.update(identifiers(row))

    # Startup and connection errors often have no task ID. Keep the immediate
    # sequence (including version changes) around each occurrence of the fault.
    current_ids = {('incident_id', value) for value in latest_ids}
    times = {timestamp(r.get('created_at')) for r in rows if identifiers(r) & current_ids}
    times.update(timestamp(r.get('created_at')) for r in anchors)
    times.discard(None)
    anchors_tasks = {r['task_id'] for r in anchors if isinstance(r.get('task_id'), str)}
    neighbors = defaultdict(list)
    for row in rows:
        ids = identifiers(row)
        when = timestamp(row.get('created_at'))
        task = row.get('task_id')
        if (not anchors_tasks or not task or task in anchors_tasks) and when is not None:
            if any(abs(when-t) <= INCIDENT_MERGE_WINDOW_SECONDS for t in times):
                links.update(ids)
        for key in ids:
            neighbors[key].append(ids)
    pending = list(links)
    while pending:
        for ids in neighbors.pop(pending.pop(), ()):
            for new in ids - links:
                pending.append(new)
            links.update(ids)
    return links
