"""Publish during an actual vehicle_need_v3 model request; all transport is local."""

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.contracts.shared_rules import shared_adapter
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import Conversation, HandoffEvent, MessageBatch, ReplyAction
from app.models.task import Task
from app.services import hook_history_service
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from test_hook_business_http import clean, client, post
from test_hook_history_review import add_message
import test_hook_native_send_http as native
from test_reply_settings_live_generation import publish


RULE_A = "了解购车需求时，第一句先问主要用途。"
RULE_B = "了解购车需求时，第一句先问预算范围。"
ANSWERS = {
    RULE_A: "您主要是日常通勤，还是周末全家出行？",
    RULE_B: "您这次看车的预算大概是多少？",
}


def ordinary_plan(method):
    return {
        "can_answer": True,
        "understanding": {"user_intent": "了解购车需求"},
        "answer_mode": "ask_clarifying_question",
        "reply_strategy": {"style": "简短"},
        "evidence_used": {},
        "facts_claimed": [],
        "reply_segments": [ANSWERS[method]],
        "risk": {"risk_level": "low", "risk_tags": [], "needs_handoff": False},
        "recommended_action": "send_reply",
        "confidence": 0.98,
        "reason": "询问客户购车偏好。",
    }


@pytest.mark.parametrize("initialized", [False, True], ids=["operator-question", "initialized-question"])
def test_hook_switch_rules_with_inflight_retry_creates_two_send_tasks(
    monkeypatch, tmp_path, initialized
):
    settings = get_settings()
    monkeypatch.setattr(settings, "omniauto_knowledge_tenant", "chejin" if initialized else "self")
    monkeypatch.setattr(settings, "c3_ai_adapter_mode", "real")
    monkeypatch.setattr(
        settings,
        "c3_omniauto_config_path",
        str(Path(__file__).resolve().parents[1] / "configs/chejin_c3_brain.json"),
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "isolated-test-only")
    monkeypatch.setattr(settings, "feishu_app_id", "")
    monkeypatch.setenv("TEST_RULE_SWITCH_WIRES", str(tmp_path))
    entry = Path(__file__).parent / "fixtures/reply_rule_switch_provider.py"
    monkeypatch.setattr(RealOmniAutoAIEngineAdapter, "_provider_worker_script", entry)
    worker, task, account, binding = native.bound()
    snapshot = native.coverage(binding)
    for scan in snapshot["scans"]:
        rows = scan["databases"][0]["pages"][0]
        rows[0]["StrContent"] = "我打算买第一辆车。"
        rows[1]["StrContent"] = "要先告诉你哪些需求？"
    monkeypatch.setattr(native, "bound", lambda: (worker, task, account, binding))
    monkeypatch.setattr(native, "coverage", lambda _: snapshot)
    key = "self0111-clarify" if initialized else "price"
    if initialized:
        from test_self_reception_init import initialize
        with SessionLocal() as db:
            initialize(db)
    publish(RULE_A, key=key, title="客户问应该先提供哪些购车信息时怎么回")
    stop = threading.Event()
    errors, calls = [], []

    def model():
        while not stop.wait(0.005):
            for wire in tmp_path.glob("*.wire"):
                response = wire.with_suffix(".reply")
                if response.exists():
                    continue
                try:
                    messages = json.loads(wire.read_bytes())["messages"]
                    content = messages[-1]["content"]
                    if '"review_request"' in content:
                        value = {
                            "verdict": "pass",
                            "catalog_claim_kind": "non_inventory",
                            "required_action": "reply",
                            "confidence": 0.99,
                            "semantic_errors": [],
                            "hard_boundary_concerns": [],
                            "customer_visible_risk": "low",
                            "repair_instruction": "",
                            "reason": "仅询问客户偏好，没有报价或承诺。",
                            "policy_refs": {},
                        }
                    else:
                        methods = [m for m in ANSWERS if m in content]
                        assert len(methods) == 1, (methods, content[:120])
                        if initialized:
                            system = messages[0]["content"]
                            assert "只追问真正影响回答的一个关键信息" not in system
                            assert "命中优先交销售" in system
                        calls.append(methods[0])
                        if len(calls) == 1:
                            # The child's first serialized request exists. Hold its
                            # response until B is committed; fail just this call.
                            assert methods == [RULE_A]
                            publish(RULE_B, key=key)
                            value = None
                        else:
                            value = ordinary_plan(methods[0])
                    body = (
                        b"503"
                        if value is None
                        else json.dumps(
                            {
                                "choices": [
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": json.dumps(
                                                value, ensure_ascii=False
                                            ),
                                        },
                                        "finish_reason": "stop",
                                    }
                                ]
                            }
                        ).encode()
                    )
                except Exception as exc:
                    errors.append(repr(exc))
                    body = b"503"
                pending = wire.with_suffix(".tmp")
                pending.write_bytes(body)
                pending.replace(response)

    provider = threading.Thread(target=model, daemon=True)
    provider.start()
    try:
        # Reconcile the first generated action through native history so the next
        # incoming message starts a new turn on exactly the same conversation.
        history, permit = native.settle_native_history_match("unique", monkeypatch)
        assert not errors, errors
        assert calls == [RULE_A, RULE_A], calls
        assert permit["reply_text"] == ANSWERS[RULE_A]
        second = add_message(history, index=4, text="那我接下来还要提供什么信息？")
        since = int(binding["history_since_create_time"])
        for scan in second["scans"]:
            row = scan["databases"][0]["pages"][0][-1]
            row.update(
                CreateTime=str(since + 52), Sequence=str((since + 52) * 1000 + 1)
            )
            scan["observed_at"] = datetime.fromtimestamp(
                since + 55, timezone.utc
            ).isoformat()
        monkeypatch.setattr(
            hook_history_service,
            "utcnow",
            lambda: datetime.fromtimestamp(since + 65, timezone.utc),
        )
        result = post(
            worker,
            f"/workers/{worker['id']}/wechat/native-history/coverage",
            {
                **account,
                "binding_id": binding["binding_id"],
                "binding_revision": binding["binding_revision"],
                "capture_id": str(uuid4()),
                "coverage": second,
                "coverage_digest": shared_adapter("hook_contract_rules").digest(second),
            },
        )
        assert result.status_code == 200, result.text
        bid = result.json()["data"]["message_batch"]["batch_id"]
        headers = {
            "X-Worker-Token": worker["worker_token"],
            "X-Client-Instance-Id": worker["instance"],
        }
        for _ in range(2):
            polled = client.get(
                f"/api/workers/{worker['id']}/wechat/message-batches/{bid}",
                headers=headers,
            )
            assert polled.status_code == 200, polled.text
        assert not errors, errors
        assert calls == [RULE_A, RULE_A, RULE_B], calls
        cid = binding["conversation_id"]
        with SessionLocal() as db:
            pairs = db.execute(
                select(Task, ReplyAction)
                .join(ReplyAction, Task.reply_action_id == ReplyAction.id)
                .where(ReplyAction.conversation_id == cid)
                .order_by(Task.created_at)
            ).all()
            assert len(pairs) == 2
            assert (
                len(
                    list(
                        db.scalars(
                            select(ReplyAction).where(
                                ReplyAction.conversation_id == cid
                            )
                        )
                    )
                )
                == 2
            )
            for (send, action), method in zip(pairs, [RULE_A, RULE_B]):
                batch = db.get(MessageBatch, action.batch_id)
                assert batch.conversation_id == cid and batch.decision == "send_reply"
                assert (
                    batch.ai_request_snapshot["model_query_contract"]
                    == "vehicle_need_v3"
                )
                assert (
                    next(r["method"] for r in batch.ai_request_snapshot["operator_reply_rules"] if r["id"] == key)
                    == method
                )
                assert (
                    send.task_type == "chat_reply"
                    and action.reply_text == ANSWERS[method]
                )
                accounting = batch.ai_response_snapshot["raw_payload"][
                    "omniauto_brain_result"
                ]["model_call_accounting"]
                attempts = [
                    (a["stage"], a["status"]) for a in accounting["http_attempts"]
                ]
                if method == RULE_A:
                    assert attempts == [
                        ("brain_llm", 503),
                        ("brain_llm_unavailable_retry", 200),
                        ("semantic_reviewer", 200),
                    ]
                    assert accounting["completion_outcome"] == "recovered"
                else:
                    assert attempts == [("brain_llm", 200), ("semantic_reviewer", 200)]
                    assert accounting["completion_outcome"] == "first_pass"
            assert (
                pairs[0][0].id == permit["task_id"]
                and pairs[0][0].status == "completed"
            )
            assert [pair[1].status for pair in pairs] == ["sent", "queued"]
            assert pairs[1][1].batch_id == bid and pairs[1][0].status == "pending"
            assert not list(
                db.scalars(
                    select(HandoffEvent).where(HandoffEvent.conversation_id == cid)
                )
            )
            assert db.get(Conversation, cid).status != "waiting_sales_reply"
            print(
                "Hook vehicle_need_v3: wire A -> 503 -> A; next turn B; two send tasks, zero handoffs"
            )
    finally:
        stop.set()
        provider.join()
