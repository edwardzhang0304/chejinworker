"""First-install preparation. Never starts WeChat or imports business state."""
import json
import uuid
import secrets
import re
from dataclasses import replace
from pathlib import Path
import requests
from .atomic_json import atomic_json
from .hook_installation import validate_profile, deployment_launch_information


def request_json(url, headers, payload):
    # No redirects: an installation proof must never follow a response to another host.
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.post(url, headers=headers,
                json=payload, timeout=(5, 15), allow_redirects=False,
                stream=True)
            with response:
                raw = response.raw.read(8193, decode_content=True)
                if len(raw) > 8192:
                    raise ValueError("HOOK_RDV_RESPONSE_TOO_LARGE")
                value = json.loads(raw)
                if not isinstance(value, dict) or response.status_code != 200 or value.get("code") != "OK":
                    raise ValueError("HOOK_RDV_ALLOCATION_FAILED")
                return value["data"]
    except (requests.RequestException, KeyError, TypeError, json.JSONDecodeError):
        raise ValueError("HOOK_RDV_ALLOCATION_UNAVAILABLE") from None


def request_allocation(url, application_id, proof):
    return request_json(url + "/hook-installations/allocate",
        {"X-Installation-Proof": proof}, {"application_id": application_id})

def prepare_profile(profile, target, *, allocate=request_allocation):
    target = Path(target)
    url, deployment = validate_profile(profile)
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8-sig"))
        validate_profile(existing)
        if existing["api_base_url"] != url or existing["deployment"]["wechat_exe"] != deployment.wechat_exe:
            raise ValueError("HOOK_INSTALL_EXISTING_CONFIG_MISMATCH")
        return existing  # Legacy and allocated profiles remain byte-for-byte intact.
    if deployment.rdv is not None:
        raise ValueError("HOOK_RDV_GENERIC_PROFILE_MUST_BE_EMPTY")
    state_path = target.with_name("rdv-application.json")
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if (set(state) != {"application_id", "api_base_url", "wechat_exe", "installation_proof"}
                or state["api_base_url"] != url or state["wechat_exe"] != deployment.wechat_exe):
            raise ValueError("HOOK_RDV_APPLICATION_CONFIGURATION_CHANGED")
    else:
        state = {"application_id": str(uuid.uuid4()), "installation_proof": secrets.token_urlsafe(32), "api_base_url": url, "wechat_exe": deployment.wechat_exe}
        atomic_json(state_path, state)  # Must complete before any network request.
    from .shared_rules import hook_rdv_rules as rules
    if not rules.valid_application_id(state["application_id"]):
        raise ValueError("HOOK_RDV_APPLICATION_INVALID")
    proof = state["installation_proof"]
    if not isinstance(proof, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", proof):
        raise ValueError("HOOK_RDV_PROOF_INVALID")
    receipt = allocate(url, state["application_id"], proof)
    if (not isinstance(receipt, dict) or set(receipt) != {"application_id", "rdv"}
            or receipt["application_id"] != state["application_id"] or not rules.valid_rdv(receipt["rdv"])):
        raise ValueError("HOOK_RDV_RESPONSE_INVALID")
    deployment = replace(deployment, rdv=receipt["rdv"], rdv_application_id=receipt["application_id"])
    result = {**profile, "deployment": deployment.to_payload()}
    atomic_json(target, result)
    persisted = json.loads(target.read_text(encoding="utf-8"))
    if persisted != result:
        raise ValueError("HOOK_RDV_PERSISTENCE_FAILED")
    validate_profile(persisted)
    return persisted


def run_cli(args):
    from .config import CONFIG
    from .release_transport import selected_release_channel
    if selected_release_channel(CONFIG.app_dir) != "gray-hook" or args.write_report is None:
        raise ValueError("HOOK_INSTALL_BUILD_REQUIRED")
    source = args.hook_prepare_profile or args.hook_profile_launch_info
    profile = json.loads(source.read_text(encoding="utf-8-sig"))
    if args.hook_prepare_profile:
        # Same original existing-data guard as the standalone new-PC installer.
        if args.hook_profile_output is None:
            raise ValueError("HOOK_RDV_PROFILE_OUTPUT_REQUIRED")
        import importlib.util
        import sys
        guard_path = (Path(sys._MEIPASS) / "new_pc_guard" / "guard.py" if getattr(sys, "frozen", False)
                      else Path(__file__).resolve().parents[2] / "ops" / "new_pc_guard" / "guard.py")
        spec = importlib.util.spec_from_file_location("_chejin_setup_guard", guard_path)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        saved = (json.loads(args.hook_profile_output.read_text(encoding="utf-8-sig"))
                 if args.hook_profile_output.exists() else None)
        if not guard.inspect(CONFIG.app_dir, saved)["allowed"]:
            raise ValueError("HOOK_INSTALL_EXISTING_DATA_REQUIRES_REVIEW")
        prepare_profile(profile, args.hook_profile_output)
        atomic_json(args.write_report, {"prepared": True})
    else:
        url, deployment = validate_profile(profile)
        atomic_json(args.write_report, deployment_launch_information(
            {"schema_version": 1, "api_base_url": url}, deployment))
    return 0
