"""Read-only new-PC resume classification. Never import Worker storage/init code."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing

KEYS = ('hook_installation_v1', 'hook_deployment_v1', 'wechat_transport_v1',
        'hook_native_auto_text_confirmation_v1')


def plain(path):
    for p in (path, *path.parents):
        if p.exists() or p.is_symlink():
            s = p.lstat()
            if p.is_symlink() or getattr(s, 'st_file_attributes', 0) & 0x400:
                raise ValueError('SETUP_REPARSE_PATH')
    return path


def inspect(home, profile=None):
    plain(home)
    result = {'allowed': False, 'reason': 'SETUP_UNKNOWN_DATA', 'database_present': False,
              'populated_business_tables': [], 'prior_error_codes': []}
    if not home.exists():
        return {**result, 'allowed': True, 'reason': 'fresh'}
    if not home.is_dir():
        return result
    # Only diagnostics are tolerable outside a not-yet-configured database.
    # Unknown files/transactions are not deleted, renamed, or treated as empty.
    for root, dirs, files in os.walk(home, followlinks=False):
        for name in dirs + files:
            p = plain(Path(root) / name)
            rel = p.relative_to(home).as_posix()
            if p.is_dir():
                if rel not in ('logs', 'artifacts', 'artifacts/hook', 'artifacts/hook/component-updates'):
                    return result
            elif rel not in ('worker_client.sqlite3', 'worker_client.sqlite3-wal', 'worker_client.sqlite3-shm'):
                if not (rel.startswith('logs/') or rel.startswith('artifacts/hook/component-updates/')):
                    return result
    database = home / 'worker_client.sqlite3'
    if not database.exists():
        if (home / 'worker_client.sqlite3-wal').exists() or (home / 'worker_client.sqlite3-shm').exists():
            return {**result, 'reason': 'SETUP_ORPHAN_DATABASE_JOURNAL'}
        return {**result, 'allowed': True, 'reason': 'diagnostic_only'}
    result['database_present'] = True
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
            return {**result, 'reason': 'SETUP_DATABASE_INVALID'}
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if table not in ('client_settings', 'local_logs', 'c2_runtime_state'):
                if db.execute('SELECT 1 FROM ' + quoted + ' LIMIT 1').fetchone():
                    result['populated_business_tables'].append(table if re.fullmatch('[a-z_]+', table) else 'unknown')
        if result['populated_business_tables']:
            return {**result, 'reason': 'SETUP_EXISTING_BUSINESS_DATA'}
        if 'c2_runtime_state' in tables and db.execute(
                "SELECT 1 FROM c2_runtime_state WHERE key <> 'legacy_media_recovery_cutover_v1' LIMIT 1").fetchone():
            return {**result, 'reason': 'SETUP_EXISTING_RECOVERY_STATE'}
        if 'local_logs' in tables:
            # Codes only; no chat, tokens, free-text message, metadata or identity.
            result['prior_error_codes'] = [r[0] for r in db.execute(
                'SELECT DISTINCT error_code FROM local_logs WHERE error_code IS NOT NULL LIMIT 50')
                if isinstance(r[0], str) and re.fullmatch('HOOK_[A-Z0-9_]{1,100}', r[0])]
        settings = dict(db.execute('SELECT key,value FROM client_settings')) if 'client_settings' in tables else {}
        if not settings:
            return {**result, 'allowed': True, 'reason': 'unconfigured_empty_database'}
        if set(settings) != set(KEYS) or profile is None:
            return {**result, 'reason': 'SETUP_CONFIG_UNVERIFIED'}
        dep = profile['deployment']
        expected = dict(zip(KEYS, (
            {'schema_version': 1, 'api_base_url': profile['api_base_url']}, dep, {'mode': 'hook'},
            {'deployment_revision': dep['revision'], 'disabled': True, 'operator_confirmed': True})))
        if {k: json.loads(v) for k, v in settings.items()} != expected:
            return {**result, 'reason': 'SETUP_DIFFERENT_DEPLOYMENT'}
        return {**result, 'allowed': True, 'reason': 'same_unbound_installation'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--report', required=True, type=Path)
    args = parser.parse_args()
    try:
        home = Path(os.environ['LOCALAPPDATA']) / 'CheJinWorkerHook'
        profile = json.loads(plain(args.profile).read_text(encoding='utf-8-sig')) if args.profile and args.profile.exists() else None
        result = inspect(home, profile)
    except Exception as exc:
        result = {'allowed': False, 'reason': 'SETUP_INSPECTION_FAILED', 'error_type': type(exc).__name__}
    plain(args.report)
    args.report.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(result['reason'])
    return 0 if result['allowed'] else 4


if __name__ == '__main__':
    raise SystemExit(main())
