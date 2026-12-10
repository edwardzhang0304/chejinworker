import hashlib
from collections import Counter
from copy import deepcopy
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.request_context import ActorContext
from app.errors import AppError
from app.services import reply_bank as bank, self_reception_init as init
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from test_hook_business_http import clean


def review_snapshot():
    return {"release": "0.11.1/17629e10", "tenant": "chejin", "questions": init.initial_questions()}


def operator():
    return ActorContext(uuid4(), "自用测试", "admin", None, None, str(uuid4()))


def initialize(db):
    snapshot = review_snapshot()
    reviewed = init.plan(db, snapshot)
    assert init.apply_reviewed(db, operator(), reviewed, snapshot) == "initialized"
    return reviewed


def test_native_prompt_equivalence_and_individual_rollback(monkeypatch):
    monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    RealOmniAutoAIEngineAdapter._load_brain()
    from apps.wechat_ai_customer_service.workflows import model_input_contract as contract
    from apps.wechat_ai_customer_service.adapters.reception_topics import decision_preferences, is_persona_rule, model_preferences
    from apps.wechat_ai_customer_service.workflows.customer_service_brain import build_brain_runtime_principles

    # SHA-256 of actual constants in the self-use welcome-only release.
    expected = (("c56a043ee9d3233602f9b34b8c358124a2b9a110dd27d47ccf22f6e6c35f26c6", contract.generation_instructions),
                ("9237496b3a4c7c15cbca26b5f79ef62eecf84d37a4e600631b243e62981a1590", contract.prepared_instructions),
                ("9624212518a4d28a4e9cffbe8ea20028d20ea9469468648e357f50907c2a40d6", contract.reception_style))
    with SessionLocal() as db:
        reviewed = initialize(db)
        rules = bank.effective(db)
        assert len(rules) == len(reviewed["added"]) == 22
        assert [r["id"] for r in model_preferences(rules)] == ["self0111-advisor", "self0111-expertise"]
        assert not decision_preferences(rules)
        doc = bank.view(db)
        assert doc["categories"] == ["人设风格", "需求沟通", "选车推荐", "价格沟通", "日常跟进", "销售交接"]
        assert [Counter(q["category"] for q in doc["questions"])[c] for c in doc["categories"]] == [6, 4, 4, 2, 4, 2]
        assert all(hashlib.sha256(fn(rules).encode()).hexdigest() == digest for digest, fn in expected)
        for item in reviewed["baseline"]["questions"]:
            key = item["id"]
            def edit(doc):
                q = bank.get_question(doc, key)
                q["selected"] = "测试的新答法。"
                q["options"].append(q["selected"])
                bank.publish(doc, key, operator())
            bank.save(db, operator(), bank.current(db)[0], "publish", edit)
            edited = bank.effective(db)
            wire = contract.generation_instructions(edited) + contract.prepared_instructions(edited)
            if key in {"self0111-chase", "self0111-resume"}:
                assert item["original"] in build_brain_runtime_principles(settings={})["conversation_strategy"]
                assert item["original"] not in build_brain_runtime_principles(settings={}, rules=edited)["conversation_strategy"]
            if key not in doc["persona_section"]["question_ids"]:
                assert "、议价探底、" not in wire
                assert "没有适用答法而客户已在议价探底" in wire
            if "original" in item and key != "price":
                assert item["original"] not in wire
            assert contract.HANDOFF_ACTION in wire and contract.FACTS in wire
            assert "问贷款（含利息、首付、月供）" in wire
            assert next(r["method"] for r in model_preferences(edited) if r["id"] == key) == "测试的新答法。"
            if key in doc["persona_section"]["question_ids"]:
                assert not decision_preferences(edited)
                assert "、议价探底、" in wire
            # Re-running initialization after an edit never restores a stale draft.
            before = bank.view(db)
            assert init.apply_reviewed(db, operator(), reviewed, review_snapshot()) == "already_initialized"
            assert bank.view(db) == before
            bank.save(db, operator(), before["version"], "rollback",
                      lambda doc: bank.publish(doc, key, operator(), 1))
            assert all(is_persona_rule(r) for r in model_preferences(bank.effective(db)))
        assert all(fn(bank.effective(db)) == fn([]) for _, fn in expected)
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "customer-other")
        assert not bank.effective(db)
        with pytest.raises(AppError, match="仅支持自用"):
            init.apply_reviewed(db, operator(), reviewed, review_snapshot())
        assert bank.current(db)[0] == 0


def test_existing_draft_conflict_stale_review_and_source_drift(monkeypatch):
    monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    snap = review_snapshot()
    with SessionLocal() as db:
        plan = init.plan(db, snap)
        assert bank.current(db)[0] == 0 and not bank.effective(db)
        q = bank.Question(id="operator-price", title=next(q["title"] for q in snap["questions"] if q["id"] == "self0111-price"), category="询价",
                          options=["我的草稿"], selected="我的草稿", examples=[])
        bank.save(db, operator(), 0, "draft", lambda doc: bank.save_question(doc, q))
        with pytest.raises(AppError, match="已变化"):
            init.apply_reviewed(db, operator(), plan, snap)
        plan = init.plan(db, snap)
        assert plan["preserved"] == ["self0111-price", "price"]
        changed = deepcopy(snap)
        changed["model"] = "changed"
        with pytest.raises(AppError, match="已变化"):
            init.apply_reviewed(db, operator(), plan, changed)
        assert bank.current(db)[0] == 1
        init.apply_reviewed(db, operator(), plan, snap)
        _, doc = bank.current(db)
        assert bank.get_question(doc, q.id) == q.model_dump()
        assert not doc["history"].get(q.id)
        assert {q["id"] for q in doc["questions"]} >= {"price", "budget", "operator-price"}
        assert "self0111-price" not in [r["id"] for r in bank.effective(db)]


def legacy_snapshot(snapshot, old_count):
    new_ids = {"price", "self0111-resists", "self0111-appointment", "self0111-multiple",
               "self0111-changed", "self0111-count", "self0111-chase", "self0111-resume"}
    legacy = {
        "询价": ["self0111-price", "price"],
        "接待风格": ["self0111-" + k for k in ("stock-phrases", "opening", "tone", "example", "social", "handoff", "resists")],
        "购车需求": ["self0111-" + k for k in ("clarify", "recommend", "alternatives", "car-name", "multiple", "changed", "count", "ambiguous")],
        "客户跟进": ["self0111-chase", "self0111-resume"],
        "到店预约": ["self0111-appointment"],
    }
    old_by_id = {key: c for c, keys in legacy.items() for key in keys}
    old = {**snapshot, "questions": [
        {**q, "category": old_by_id[q["id"]]} for q in snapshot["questions"]
        if q["id"] in old_by_id and (old_count == 20 or q["id"] not in new_ids)
    ]}
    assert len(old["questions"]) == old_count
    return old


@pytest.mark.parametrize("old_count", [12, 20])
def test_extend_previous_questions_preserves_operator_edits(monkeypatch, old_count):
    monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    snapshot = review_snapshot()
    old = legacy_snapshot(snapshot, old_count)
    with SessionLocal() as db:
        init.apply_reviewed(db, operator(), init.plan(db, old), old)
        def update_tone(doc):
            q = bank.get_question(doc, "self0111-tone")
            q["selected"] = "称呼使用您。"
            q["options"].append(q["selected"])
            bank.publish(doc, q["id"], operator())
            q["examples"].append({"ask": "你好", "reply": "您好"})
            doc["categories"].append("运营自建")
            bank.get_question(doc, "self0111-opening")["category"] = "运营自建"
        bank.save(db, operator(), 1, "publish", update_tone)
        plan = init.plan(db, snapshot)
        before = bank.view(db)
        assert len(plan["added"]) == 22 - old_count
        assert len(plan["moved"]) == old_count - 1
        init.apply_reviewed(db, operator(), plan, snapshot)
        assert init.apply_reviewed(db, operator(), plan, snapshot) == "already_initialized"
        rules = bank.effective(db)
        after = bank.view(db)
        assert bank.get_question(after, "self0111-opening")["category"] == "运营自建"
        assert bank.get_question(after, "self0111-tone")["examples"] == [{"ask": "你好", "reply": "您好"}]
        assert {k: after["history"][k] for k in before["history"]} == before["history"]
        assert len(rules) == 22
        assert all(r["id"] == r["native_topic"] for r in rules)
        assert next(r for r in rules if r["id"] == "self0111-tone")["method"] == "称呼使用您。"
