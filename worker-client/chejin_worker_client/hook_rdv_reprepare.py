"""Reset-bound preparation before login; never migrates or settles business work.

The original single-instance/data-access guards own this CLI. The revoked token
is retained privately only to prove which backend reset this preparation belongs
to. It cannot authorize binding or business calls. No provider API is called.
"""
import hashlib
import json
from dataclasses import replace
from pathlib import Path

from . import storage
from .hook_config import DEPLOYMENT_KEY, INSTALLATION_KEY, TRANSPORT_KEY, HookDeployment
from .hook_installation import validate_profile, deployment_launch_information
from .hook_rdv_setup import atomic_json, request_json
from .models import utc_now_iso
from .shared_rules import hook_rdv_rules as rules

OWNER_KEY = 'hook_rdv_reset_owner_v1'
INTENT_KEY = 'hook_rdv_preparation_v1'


def _setting(db, key):
    row = db.execute('SELECT value FROM client_settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _save(db, key, value):
    db.execute('INSERT INTO client_settings(key,value,updated_at) VALUES(?,?,?) '
               'ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
               (key, json.dumps(value, ensure_ascii=False, sort_keys=True), utc_now_iso()))


def preserve_reset_owner(db):
    """Called inside clear_binding's transaction, before either UI erases credentials."""
    if _setting(db, TRANSPORT_KEY) != {'mode': 'hook'}:
        return
    row = db.execute('SELECT worker_id,worker_token,client_instance_id FROM binding WHERE id=1').fetchone()
    if row:
        _save(db, OWNER_KEY, dict(row))


def _identity(owner):
    from .hook_backend import HookWorkerCredentials
    value = HookWorkerCredentials(**owner)
    return hashlib.sha256((value.worker_id + '\0' + value.client_instance_id + '\0' + value.worker_token).encode()).hexdigest()


def _assert_settled(*, preparing_backend_reset=False):
    from .update_safety import business_wait_reason
    binding = storage.load_binding()
    # Only prepare() may defer a persisted running flag to the authenticated
    # backend reset receipt. It is not evidence of a live process or task.
    # Finish and other callers still require the local paused/cleared binding.
    stale_running = preparing_backend_reset and binding and binding.run_status == 'running'
    if binding and binding.run_status not in {'paused', 'faulted', 'idle'} and not stale_running:
        raise ValueError('HOOK_RDV_PAUSE_REQUIRED')
    state = {**storage.load_runtime_control(), **storage.update_install_business_blockers(),
             **storage.hook_update_business_blockers(None, private_root=storage.APP_DIR/'transactions/hook')}
    code, _ = business_wait_reason(state)
    if code:
        raise ValueError('HOOK_RDV_SETTLEMENT_REQUIRED')


def request_reset(url, owner):
    _identity(owner)
    return request_json(url + '/workers/' + owner['worker_id'] + '/hook-preparation',
                        {'X-Worker-Token': owner['worker_token']},
                        {'client_instance_id': owner['client_instance_id']})


def require_preparation_complete():
    with storage.db_connection() as db:
        intent = _setting(db, INTENT_KEY)
    if intent and intent.get('phase') == 'configured':
        raise ValueError('HOOK_RDV_PREPARATION_INCOMPLETE')


def request_original_profile(url, owner):
    return request_json(url + '/workers/' + owner['worker_id'] + '/hook-original-profile',
                        {'X-Worker-Token': owner['worker_token']},
                        {'client_instance_id': owner['client_instance_id']})


def prepare(target, *, allocate=None, restore_original=False):
    from .hook_component_update import assert_wechat_stopped
    allocate = allocate or (request_original_profile if restore_original else request_reset)
    assert_wechat_stopped()
    _assert_settled(preparing_backend_reset=not restore_original)
    target = Path(target).resolve()
    # Keep proof before the request. Existing bindings and stored reset owners
    # use the same entrance; no manual installation code or new Worker is made.
    with storage.db_connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if restore_original and not storage.load_binding():
            raise ValueError("HOOK_REINSTALL_NOT_CONFIRMED")
        preserve_reset_owner(db)
        owner = _setting(db, OWNER_KEY)
        if not owner:
            raise ValueError('HOOK_RDV_RESET_OWNER_MISSING')
        identity = _identity(owner)
        if _setting(db, TRANSPORT_KEY) != {'mode': 'hook'}:
            raise ValueError('HOOK_INSTALL_BUILD_REQUIRED')
        installation = _setting(db, INSTALLATION_KEY)
        raw = _setting(db, DEPLOYMENT_KEY)
        url, dep = validate_profile({**installation, 'deployment': raw})
        intent = _setting(db, INTENT_KEY)
        if intent and intent['owner'] == identity and bool(intent.get('restore_original')) == restore_original:
            if intent['target'] != str(target) or intent['installation'] != installation:
                raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
            before = HookDeployment.from_payload(intent['before'])
            after = HookDeployment.from_payload(intent['after']) if intent.get('after') else None
            if dep not in (before, after):
                raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
            if after and after != replace(before, rdv=after.rdv, rdv_application_id=after.rdv_application_id):
                raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
        else:
            if intent and intent['phase'] != 'complete':
                # A declined request has not changed the installed profile.
                # The operator can choose the correct operation and still has
                # to obtain a fresh authorization for it.
                if not (intent['phase'] == 'requested' and intent['after'] is None
                        and intent['before'] == raw and intent['target'] == str(target)):
                    raise ValueError('HOOK_RDV_PREPARATION_INCOMPLETE')
            intent = {'schema_version': 1, 'owner': identity, 'installation': installation,
                      'restore_original': restore_original, 'target': str(target), 'before': dep.to_payload(), 'after': None, 'phase': 'requested'}
            _save(db, INTENT_KEY, intent)
        db.commit()
    if intent['after'] is None:
        receipt = allocate(url, owner)
        before = HookDeployment.from_payload(intent['before'])
        if restore_original and receipt == {'profile_mode': 'legacy_without_rdv'}:
            after = replace(before, rdv=None, rdv_application_id=None)
        else:
            if (not isinstance(receipt, dict) or set(receipt) != {'application_id', 'rdv'}
                    or not rules.valid_rdv(receipt['rdv']) or not rules.valid_application_id(receipt['application_id'])):
                raise ValueError('HOOK_RDV_RESPONSE_INVALID')
            if not restore_original and (receipt['rdv'] == before.rdv or receipt['application_id'] == before.rdv_application_id):
                raise ValueError('HOOK_RDV_RESPONSE_INVALID')
            after = replace(before, rdv=receipt['rdv'], rdv_application_id=receipt['application_id'])
        intent = {**intent, 'after': after.to_payload(), 'phase': 'configured'}
        # Do not erase the old binding on a failed request. A valid response
        # proves backend reset + settlement; recheck actual local work as well.
        assert_wechat_stopped()
        _assert_settled(preparing_backend_reset=not restore_original)
        with storage.db_connection() as db:
            db.execute('BEGIN IMMEDIATE')
            original = _setting(db, INTENT_KEY)
            if (original['owner'] != identity or bool(original.get('restore_original')) != restore_original
                    or original['after'] is not None or _setting(db, DEPLOYMENT_KEY) != raw):
                raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
            # Atomic config + intent. Old deployment and proofs are retained.
            _save(db, DEPLOYMENT_KEY, intent['after'])
            _save(db, INTENT_KEY, intent)
            # Backend has confirmed the reset. Only obsolete binding is cleared.
            if not restore_original:
                db.execute('DELETE FROM binding WHERE id=1')
            db.commit()
    profile = {**intent['installation'], 'deployment': intent['after']}
    atomic_json(target, profile)
    if json.loads(target.read_text(encoding='utf-8')) != profile:
        raise ValueError('HOOK_RDV_PERSISTENCE_FAILED')
    return deployment_launch_information(intent['installation'], HookDeployment.from_payload(intent['after']))


def finish(*, observe=None):
    from .hook_component_update import assert_wechat_stopped
    from .hook_rdv_diagnostics import observe_windows
    assert_wechat_stopped()
    _assert_settled()
    with storage.db_connection() as db:
        db.execute('BEGIN IMMEDIATE')
        intent = _setting(db, INTENT_KEY)
        if not intent or not intent.get('after'):
            raise ValueError('HOOK_RDV_PREPARATION_INCOMPLETE')
        dep = HookDeployment.from_payload(intent['after'])
        if _setting(db, DEPLOYMENT_KEY) != intent['after']:
            raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
        expected = {**intent['installation'], 'deployment': intent['after']}
        if json.loads(Path(intent['target']).read_text(encoding='utf-8-sig')) != expected:
            raise ValueError('HOOK_RDV_PREPARATION_CONFIGURATION_CHANGED')
        observed = (observe or observe_windows)(dep)
        link = observed.get('shortcut', {})
        if (observed.get('status') != 'read' or observed.get('process_count') != 0
                or link.get('path_matches') is not True or link.get('working_directory_matches') is not True
                or link.get('arguments_match') is not True):
            raise ValueError('HOOK_RDV_SHORTCUT_NOT_CONFIRMED')
        _save(db, INTENT_KEY, {**intent, 'phase': 'complete'})
        db.commit()
    return {'prepared': True}


def run_cli(args):
    from .config import CONFIG
    from .release_transport import selected_release_channel
    if selected_release_channel(CONFIG.app_dir) != 'gray-hook' or args.write_report is None:
        raise ValueError('HOOK_INSTALL_BUILD_REQUIRED')
    if args.hook_finish_reprepare:
        result = finish()
    elif args.hook_restore_profile:
        result = prepare(args.hook_restore_profile, restore_original=True)
    else:
        result = prepare(args.hook_reprepare_profile)
    atomic_json(args.write_report, result)
    return 0
