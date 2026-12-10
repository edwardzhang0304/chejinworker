"""Capture actual provider traffic from a cold Brain process for each generation."""

import hashlib
import json
import threading
import time

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from test_hook_business_http import clean
from test_c3_api import _setup_bound_conversation, _ingest, _collect, _generate
from test_phase3_operations import data


def publish(method, *, title=None, key="price"):
    bank = data("GET", "/reply-settings")
    q = next(item for item in bank["questions"] if item["id"] == key)
    if title is not None:
        q["title"] = title
    q["selected"] = method
    q["options"].append(method)
    saved = data(
        "PUT",
        "/reply-settings/question",
        json={"version": bank["version"], "question": q},
    )
    data(
        "POST",
        f"/reply-settings/questions/{key}/apply",
        json={"version": saved["version"]},
    )


def test_live_batch_publication_during_model_call(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "omniauto_knowledge_tenant", "self")
    monkeypatch.setattr(settings, "c3_ai_adapter_mode", "real")
    monkeypatch.setattr(settings, "c3_batch_retry_delay_seconds", 3600)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "isolated-test-only")
    worker, binding = _setup_bound_conversation()
    question = "您好，想先了解下买车流程"
    prior, latest = "先确定用车场景甲版", "先了解预算范围乙版"
    # Only intercept serialized transport requests inside the normal child process.
    # No live endpoint or model credentials are needed for this test.
    entry = tmp_path / "local_model_transport.py"
    entry.write_text(
        "from pathlib import Path\nimport time, json, io, uuid\n"
        "from apps.wechat_ai_customer_service import llm_config\n"
        "from app.services.ai_provider_worker import main\n"
        f"folder = Path({str(tmp_path)!r})\n"
        "def local(request, **kwargs):\n"
        "    record = folder / (str(time.time_ns())+'-'+uuid.uuid4().hex)\n"
        "    record.write_bytes(request.data)\n"
        "    record.rename(record.with_suffix('.wire'))\n"
        f"    if {prior!r} in json.dumps(json.loads(request.data), ensure_ascii=False) and not (folder/'published').exists():\n"
        "        for i in range(300):\n"
        "            if (folder/'published').exists(): break\n"
        "            time.sleep(0.05)\n"
        "    return io.BytesIO(json.dumps({'choices':[{'message':{'content':'{'},'finish_reason':'stop'}]}).encode())\n"
        "llm_config.llm_urlopen = local\nraise SystemExit(main())\n"
    )
    monkeypatch.setattr(RealOmniAutoAIEngineAdapter, "_provider_worker_script", entry)
    errors = []
    stop = threading.Event()

    def requests():
        return [
            json.dumps(json.loads(f.read_bytes())["messages"], ensure_ascii=False)
            for f in sorted(tmp_path.glob("*.wire"))
        ]

    def publish_during_call():
        while not stop.wait(0.025):
            if any(prior in wire for wire in requests()):
                try:
                    publish(latest)
                except Exception as exc:
                    errors.append(str(exc))
                finally:
                    (tmp_path / "published").touch()
                return

    thread = threading.Thread(target=publish_during_call, daemon=True)
    thread.start()
    try:
        cid = binding["conversation_id"]
        bank = data("GET", "/reply-settings")
        assert bank["version"] == 0 and not bank["history"]
        baseline_id = _collect(cid, _ingest(worker, cid, "rules-before", question))[
            "batch_id"
        ]
        _generate(baseline_id)
        baseline = requests()
        assert baseline and all("单位接待偏好" not in wire for wire in baseline)
        config = RealOmniAutoAIEngineAdapter._load_config()
        # Archive the actual synthetic baseline wire and its configured route;
        # transport headers and credentials are never part of the artifact.
        (tmp_path / "self-baseline.json").write_text(
            json.dumps(
                {
                    "tenant": settings.omniauto_knowledge_tenant,
                    "reply_bank_version": bank["version"],
                    "config_sha256": config["_brain_config_source"][
                        "effective_brain_sha256"
                    ],
                    "model": config["customer_service_brain"]["model"],
                    "baseline_batch": baseline_id,
                    "wire_sha256": [
                        hashlib.sha256(r.encode()).hexdigest() for r in baseline
                    ],
                },
                ensure_ascii=False,
            )
        )
        publish(prior)
        first = _collect(cid, _ingest(worker, cid, "rules-round-a", question))[
            "batch_id"
        ]
        first_run = _generate(first)
        assert (tmp_path / "published").exists() and not errors, (
            len(requests()),
            errors,
            first_run.get("error_code"),
        )
        old = [r for r in requests() if prior in r or latest in r]
        assert len(old) >= 2 and all(prior in r and latest not in r for r in old)
        start = len(requests())
        second = _collect(cid, _ingest(worker, cid, "rules-round-b", question))[
            "batch_id"
        ]
        assert first != second
        _generate(second)
        new = [r for r in requests()[start:] if latest in r or prior in r]
        assert new and all(latest in r and prior not in r for r in new)
        with SessionLocal() as db:
            for batch_id, expected in [(first, prior), (second, latest)]:
                snap = db.get(MessageBatch, batch_id).ai_request_snapshot
                assert snap["operator_reply_rules"][0]["method"] == expected
        bank = data("GET", "/reply-settings")
        rolled = data(
            "POST",
            "/reply-settings/questions/price/apply",
            json={"version": bank["version"], "rollback": 0},
        )
        assert rolled["history"]["price"][0]["version"] == 3
        start = len(requests())
        restored = _collect(cid, _ingest(worker, cid, "rules-restored", question))[
            "batch_id"
        ]
        _generate(restored)
        restored_requests = requests()[start:]
        assert restored_requests and all(
            "单位接待偏好" not in r for r in restored_requests
        )
        assert all(prior not in r and latest not in r for r in restored_requests)
        print(
            f"Formal provider requests with rules: first batch {len(old)} A only, next batch {len(new)} B only"
        )
    finally:
        stop.set()
        thread.join()
