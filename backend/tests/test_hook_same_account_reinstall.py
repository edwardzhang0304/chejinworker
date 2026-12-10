"""Real admin, bind, heartbeat, recovery and start endpoints; synthetic identities."""
import secrets
import uuid

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.worker import Worker
from app.models.hook_installation import HookInstallation
from test_hook_account_http import reset_from_current_binding
from test_hook_account_client import identity_client
from test_hook_rdv_allocation import allocate, clean, client, new_bound_worker, prepare, _context, _heartbeat


def allocation():
    return allocate(str(uuid.uuid4()), secrets.token_urlsafe(32)).json()["data"]


def select_mode(worker, mode=None):
    response = reset_from_current_binding(client, worker, mode or "same_account")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def bind(worker):
    response = client.post(f"/api/workers/{worker['id']}/client-bind", json={
        "worker_token": worker["worker_token"], "client_instance_id": "reinstalled"})
    assert response.status_code == 200, response.text


def start(worker, *, recover=False):
    return client.post(f"/api/workers/{worker['id']}/run-status",
                       headers={"X-Worker-Token": worker["worker_token"]},
                       json={"run_status": "running", "client_instance_id": "reinstalled",
                             "recover_from_fault": recover})


@pytest.mark.parametrize("old_reset", [False, True])
def test_reinstalled_legacy_account_can_resume_only_after_verified(old_reset, clean):
    worker = new_bound_worker("A")
    old_account = "wxid_fixture_original"
    epoch = _heartbeat(worker, _context(old_account)).json()["data"]["hook_context"]["account_epoch"]
    fresh = allocation()
    if old_reset:
        # Recreate persisted pre-upgrade state: old token revoked, new instance
        # already bound, no identity/epoch on Worker, rdv_required + last fault.
        updated = select_mode(worker, "switch_account")
        bind(updated)
        with SessionLocal() as db:
            row = db.get(Worker, worker["id"])
            row.hook_runtime_context = {"rdv_required": True, "blocked": True,
                                        "reason_code": "HOOK_RDV_PREPARATION_REQUIRED"}
            row.run_status = "faulted"
            db.commit()
        recovered = select_mode(worker, "same_account")
        assert recovered["worker_token"] == updated["worker_token"]
        assert recovered["client_instance_id"] == "reinstalled"
    else:
        recovered = select_mode(worker)
        assert prepare(worker).status_code == 409
        bind(recovered)
    assert _heartbeat(worker, _context(old_account)).status_code == 401
    assert start(recovered).status_code == 409
    wrong = _heartbeat(recovered, _context("wxid_other", fresh), "reinstalled").json()["data"]
    assert wrong["hook_context"]["reason_code"] == "HOOK_REINSTALL_ORIGINAL_ACCOUNT_REQUIRED"
    with SessionLocal() as db:
        assert db.scalar(select(HookInstallation)).worker_id is None
        row = db.get(Worker, worker["id"])
        row.inflight_flow_state = {"status": "draining", "flow_id": "old-flow"}
        db.commit()
    held = _heartbeat(recovered, _context(old_account, fresh), "reinstalled").json()["data"]
    assert held["hook_context"]["reason_code"] == "HOOK_RDV_SETTLEMENT_REQUIRED"
    assert start(recovered, recover=True).status_code == 409
    with SessionLocal() as db:
        row = db.get(Worker, worker["id"])
        assert row.inflight_flow_state["flow_id"] == "old-flow"
        row.inflight_flow_state = {}  # Original owner has now settled it.
        db.commit()
    for _ in range(2):
        verified = _heartbeat(recovered, _context(old_account, fresh), "reinstalled").json()["data"]
        assert not verified["hook_context"]["blocked"]
        assert verified["hook_context"]["account_epoch"] == epoch
        assert verified["run_status"] != "running"
    response = start(recovered, recover=True)
    assert response.status_code == 200 and response.json()["data"]["run_status"] == "running"
    pull = client.get(f"/api/workers/{worker['id']}/tasks/pull", headers={
        "X-Worker-Token": recovered["worker_token"], "X-Client-Instance-Id": "reinstalled"})
    assert pull.status_code == 200, pull.text


@pytest.mark.parametrize(("cancel_switch", "legacy"), [(False, False), (True, False), (True, True)])
def test_same_account_reuses_original_rdv_through_client_and_http(identity_client, tmp_path, monkeypatch, cancel_switch, legacy):
    from chejin_worker_client import storage, hook_component_update
    from chejin_worker_client.hook_config import DEPLOYMENT_KEY, INSTALLATION_KEY, TRANSPORT_KEY, HookDeployment, load_hook_deployment
    from chejin_worker_client.hook_installation import launch_information
    from chejin_worker_client.hook_rdv_reprepare import _save, prepare as restore, finish
    from chejin_worker_client.models import Binding

    worker = new_bound_worker("A")
    old = None if legacy else allocation()
    account = "wxid_fixture_configured"
    previous = _heartbeat(worker, _context(account, old)).json()["data"]["hook_context"]
    updated = select_mode(worker, "switch_account" if cancel_switch else "same_account")
    fresh = prepare(worker).json()["data"] if cancel_switch else allocation()
    bind(updated)
    if cancel_switch:
        recovered = select_mode(updated, "same_account")
        assert recovered["worker_token"] == updated["worker_token"]
    def original_profile():
        return client.post(f"/api/workers/{worker['id']}/hook-original-profile",
                           headers={"X-Worker-Token": updated["worker_token"]},
                           json={"client_instance_id": "reinstalled"})
    assert original_profile().status_code == 409
    result = _heartbeat(updated, _context(account, fresh), "reinstalled").json()["data"]
    assert result["hook_context"]["reason_code"] == "HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED"
    assert start(updated, recover=True).status_code == 409
    with SessionLocal() as db:
        row = db.get(Worker, worker["id"])
        row.inflight_flow_state = {"status": "draining", "flow_id": "original"}
        db.commit()
    assert original_profile().json()["code"] == "HOOK_RDV_SETTLEMENT_REQUIRED"
    with SessionLocal() as db:
        row = db.get(Worker, worker["id"])
        assert row.inflight_flow_state["flow_id"] == "original"
        row.inflight_flow_state = {}
        db.commit()
    expected_profile = {"profile_mode": "legacy_without_rdv"} if legacy else old
    assert original_profile().json()["data"] == expected_profile

    monkeypatch.setattr(storage, "APP_DIR", tmp_path)
    monkeypatch.setattr(storage, "DB_FILE", tmp_path / "worker_client.sqlite3")
    monkeypatch.setattr(hook_component_update, "assert_wechat_stopped", lambda: None)
    dep = HookDeployment("synthetic", r"C:\Work\WeChat.exe", "a"*64, 31981, 31982,
                         rdv=fresh["rdv"], rdv_application_id=fresh["application_id"])
    binding = Binding(worker["id"], updated["worker_token"], "reinstalled", "faulted")
    storage.save_binding(binding)
    with storage.db_connection() as db:
        _save(db, DEPLOYMENT_KEY, dep.to_payload())
        _save(db, INSTALLATION_KEY, {"schema_version": 1, "api_base_url": identity_client.base_url})
        _save(db, TRANSPORT_KEY, {"mode": "hook"})
        db.commit()
    target = tmp_path / "profile.json"
    # Accidentally trying the switch tool must neither revoke this current
    # token nor prevent the operator from using the original-profile tool.
    with pytest.raises(ValueError, match="HOOK_RDV_ALLOCATION_FAILED"):
        restore(target)
    for _ in range(2):
        launch = restore(target, restore_original=True)
        expected_args = ["StartPort=31981", "ConnectType=http", "RecvType=0"]
        if not legacy:
            expected_args.append("RDV=" + old["rdv"])
        assert launch["arguments"] == expected_args
    with pytest.raises(ValueError, match="INCOMPLETE"):
        launch_information()
    finish(observe=lambda _: {"status":"read", "process_count":0, "shortcut":{
        "path_matches":True, "working_directory_matches":True, "arguments_match":True}})
    assert storage.load_binding() == binding
    restored = load_hook_deployment()
    assert restored.rdv_application_id == (None if legacy else old["application_id"])
    assert launch_information()["arguments"] == launch["arguments"]
    verified = _heartbeat(updated, _context(account, old), "reinstalled").json()["data"]
    assert verified["hook_context"]["account_epoch"] == previous["account_epoch"]
    assert not verified["hook_context"]["blocked"] and verified["run_status"] != "running"
    assert start(updated, recover=True).status_code == 200
    assert original_profile().status_code == 409
    with SessionLocal() as db:
        rows = {r.application_id:r for r in db.scalars(select(HookInstallation))}
        if legacy:
            assert len(rows) == 1
        else:
            assert rows[old["application_id"]].client_instance_id == "reinstalled"
        assert rows[fresh["application_id"]].worker_id is None

@pytest.mark.parametrize("legacy_prepared", [False, True])
def test_explicit_switch_from_reset_through_start(clean, legacy_prepared):
    old = new_bound_worker("A")
    before = _heartbeat(old, _context("wxid_fixture_a")).json()["data"]["hook_context"]
    updated = select_mode(old, "switch_account")
    switched = prepare(old).json()["data"]
    if legacy_prepared:
        with SessionLocal() as db:
            db.get(Worker, old["id"]).hook_runtime_context = {"rdv_required": True}
            db.commit()
    bind(updated)
    refused = _heartbeat(updated, _context("wxid_fixture_a", switched), "reinstalled").json()["data"]
    assert refused["hook_context"]["reason_code"] == "HOOK_RDV_NEW_ACCOUNT_REQUIRED"
    accepted = _heartbeat(updated, _context("wxid_fixture_b", switched), "reinstalled").json()["data"]
    assert not accepted["hook_context"]["blocked"]
    assert accepted["hook_context"]["account_epoch"] != before["account_epoch"]
    assert accepted["run_status"] != "running"
    assert start(updated, recover=True).status_code == 200

@pytest.mark.parametrize("single_choice", [False, True])
def test_second_clean_reinstall_replaces_only_confirmed_instance(clean, single_choice):
    old = new_bound_worker("A")
    account = "wxid_fixture_configured"
    original = allocation()
    epoch = _heartbeat(old, _context(account, original)).json()["data"]["hook_context"]["account_epoch"]
    first = select_mode(old)
    bind(first)
    def bind_again(token):
        return client.post(f"/api/workers/{old['id']}/client-bind",
                           json={"worker_token": token, "client_instance_id": "second-install"})
    revision = client.get(f"/api/workers/{old['id']}").json()["data"]["binding_revision"]
    def replace(instance):
        if single_choice:
            return client.post(f"/api/workers/{old['id']}/reset-binding", json={
                "mode": "same_account", "binding_revision": revision if instance == "reinstalled" else "0"*64})
        return client.post(f"/api/workers/{old['id']}/reset-binding",
                           json={"mode": "same_account", "binding_revision": revision, "replace_client_instance_id": instance})

    if single_choice:
        assert bind_again("wrong-token").status_code == 401
        assert replace("reinstalled").json()["data"]["worker_token"] == first["worker_token"]
    assert bind_again(first["worker_token"]).json()["code"] == "WORKER_CLIENT_ALREADY_BOUND"
    for _ in range(2):
        stale = replace("reinstalled")
        assert stale.status_code == 409 and "刷新" in stale.json()["message"]
    bind(first)  # The valid credential still authenticates the original installation.
    revision = client.get(f"/api/workers/{old['id']}").json()["data"]["binding_revision"]
    assert replace("wrong-instance").status_code == 409
    with SessionLocal() as db:
        row = db.get(Worker, old["id"])
        row.inflight_flow_state = {"status": "draining", "flow_id": "original"}
        db.commit()
    assert replace("reinstalled").json()["code"] == "HOOK_RDV_SETTLEMENT_REQUIRED"
    with SessionLocal() as db:
        row = db.get(Worker, old["id"])
        assert row.client_instance_id == "reinstalled" and row.inflight_flow_state["flow_id"] == "original"
        row.inflight_flow_state = {}
        db.commit()
    replacement = replace("reinstalled")
    assert replacement.status_code == 200, replacement.text
    second = replacement.json()["data"]
    assert second["worker_token"] != first["worker_token"]
    assert bind_again(second["worker_token"]).status_code == 200
    assert replace("reinstalled").status_code == 409
    assert _heartbeat(first, _context(account, original), "reinstalled").status_code == 401
    assert _heartbeat(second, _context(account, allocation()), "second-install").json()["data"]["hook_context"]["reason_code"] == "HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED"
    headers = {"X-Worker-Token": second["worker_token"]}
    profile = client.post(f"/api/workers/{old['id']}/hook-original-profile", headers=headers,
                          json={"client_instance_id":"second-install"})
    assert profile.json()["data"] == original
    ready = _heartbeat(second, _context(account, original), "second-install").json()["data"]
    assert not ready["hook_context"]["blocked"] and ready["hook_context"]["account_epoch"] == epoch
    assert ready["run_status"] != "running"
    started = client.post(f"/api/workers/{old['id']}/run-status", headers=headers,
                          json={"run_status":"running","client_instance_id":"second-install","recover_from_fault":True})
    assert started.status_code == 200 and started.json()["data"]["run_status"] == "running"

@pytest.mark.parametrize("single_choice", [False, True])
def test_unchecked_confirmation_after_verification_keeps_working_binding(clean, single_choice):
    worker = new_bound_worker("A")
    account = "wxid_fixture_original"
    profile = allocation()
    _heartbeat(worker, _context(account, profile))
    current = select_mode(worker)
    bind(current)
    revision = client.get(f"/api/workers/{worker['id']}").json()["data"]["binding_revision"]
    def confirm(instance):
        if single_choice:
            return client.post(f"/api/workers/{worker['id']}/reset-binding", json={
                "mode": "same_account", "binding_revision": revision})
        return client.post(f"/api/workers/{worker['id']}/reset-binding", json={
            "mode": "same_account", "binding_revision": revision, "preserve_binding": {"client_instance_id": instance}})
    assert confirm("reinstalled").json()["data"]["worker_token"] == current["worker_token"]
    verified = _heartbeat(current, _context(account, profile), "reinstalled").json()["data"]
    assert not verified["hook_context"]["blocked"]
    assert start(current).status_code == 200
    response = confirm("reinstalled")
    assert response.status_code == 409 and "刷新" in response.json()["message"]
    with SessionLocal() as db:
        row = db.get(Worker, worker["id"])
        assert row.client_instance_id == "reinstalled"
        assert row.run_status == "running"
    retry = _heartbeat(current, _context(account, profile), "reinstalled")
    assert retry.status_code == 200
    assert not retry.json()["data"]["hook_context"]["blocked"]

def test_preserve_rejects_changed_instance_and_legacy_restore_requires_matching_switch(clean):
    worker = new_bound_worker("A")
    account = "wxid_fixture_original"
    _heartbeat(worker, _context(account))
    switched = select_mode(worker, "switch_account")
    spare = prepare(worker).json()["data"]
    bind(switched)

    revision = client.get(f"/api/workers/{worker['id']}").json()["data"]["binding_revision"]
    def confirm(instance):
        return client.post(f"/api/workers/{worker['id']}/reset-binding", json={
            "mode": "same_account", "binding_revision": revision, "preserve_binding": {"client_instance_id": instance}})
    assert confirm("lost-install").status_code == 409
    assert confirm(None).status_code == 409
    assert confirm("reinstalled").json()["data"]["worker_token"] == switched["worker_token"]
    headers = {"X-Worker-Token": switched["worker_token"]}
    def profile():
        return client.post(f"/api/workers/{worker['id']}/hook-original-profile",
                           headers=headers, json={"client_instance_id": "reinstalled"})
    wrong_account = _heartbeat(switched, _context("wxid_other", spare), "reinstalled")
    assert wrong_account.json()["data"]["hook_context"]["reason_code"] == "HOOK_REINSTALL_ORIGINAL_ACCOUNT_REQUIRED"
    assert profile().status_code == 409
    wrong_rdv = "10000000" if spare["rdv"] != "10000000" else "10000001"
    wrong = _heartbeat(switched, _context(account, {**spare, "rdv": wrong_rdv}), "reinstalled")
    assert wrong.json()["data"]["hook_context"]["reason_code"] == "HOOK_RDV_CONFIGURATION_MISMATCH"
    assert profile().status_code == 409
    assert start(switched, recover=True).status_code == 409

def test_old_switch_confirmation_cannot_pause_new_account(clean):
    old = new_bound_worker("A")
    _heartbeat(old, _context("wxid_fixture_a"))
    url = f"/api/workers/{old['id']}"
    def detail():
        return client.get(url).json()["data"]
    old_request = {"mode": "switch_account", "binding_revision": detail()["binding_revision"]}
    switched = client.post(url + "/reset-binding", json=old_request).json()["data"]
    profile = prepare(old).json()["data"]
    bind(switched)
    b = _context("wxid_fixture_b", profile)
    assert not _heartbeat(switched, b, "reinstalled").json()["data"]["hook_context"]["blocked"]
    assert start(switched, recover=True).status_code == 200

    for payload in (old_request, old_request, {"force": True, "mode": "switch_account"}):
        result = client.post(url + "/reset-binding", json=payload)
        assert result.status_code == 409 and "刷新" in result.json()["message"]
        current = detail()
        assert current["run_status"] == "running" and current["client_instance_id"] == "reinstalled"
        assert current["hook_context"]["self_wxid"] == "wxid_fixture_b"
    heartbeat = client.post(url + "/heartbeat", headers={"X-Worker-Token": switched["worker_token"]},
                            json={"running_status": "idle", "run_status": "running",
                                  "client_instance_id": "reinstalled", "rpa_component_status": "ready",
                                  "wechat_status": "logged_in", "hook_context": b})
    assert heartbeat.status_code == 200 and heartbeat.json()["data"]["run_status"] == "running"

    fresh = select_mode(switched, "switch_account")
    assert fresh["worker_token"] != switched["worker_token"]
    assert fresh["client_binding_state"] == "reset_required" and fresh["run_status"] == "paused"
    assert _heartbeat(switched, b, "reinstalled").status_code == 401

def test_original_installation_can_finish_verification_after_replayed_confirmation(clean):
    worker = new_bound_worker("A")
    account = "wxid_fixture_original"
    original = allocation()
    _heartbeat(worker, _context(account, original))
    current = select_mode(worker)
    bind(current)
    url = f"/api/workers/{worker['id']}"
    payload = {"mode": "same_account", "binding_revision": client.get(url).json()["data"]["binding_revision"]}
    assert client.post(url + "/reset-binding", json=payload).json()["data"]["worker_token"] == current["worker_token"]
    conflict = client.post(url + "/client-bind", json={"client_instance_id": "other-install",
                                                       "worker_token": current["worker_token"]})
    assert conflict.json()["code"] == "WORKER_CLIENT_ALREADY_BOUND"
    assert client.post(url + "/reset-binding", json=payload).status_code == 409
    verified = _heartbeat(current, _context(account, original), "reinstalled")
    assert verified.status_code == 200 and not verified.json()["data"]["hook_context"]["blocked"]
    assert start(current).json()["data"]["run_status"] == "running"
