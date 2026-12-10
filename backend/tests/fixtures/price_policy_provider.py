"""Isolated catalog reads and a model stub driven by the serialized provider request."""
import io
import json
import os
import time
from pathlib import Path

from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.vehicle import KnowledgeItem
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from app.services.ai_provider_worker import main

RealOmniAutoAIEngineAdapter._load_brain()
from apps.wechat_ai_customer_service import llm_config
from apps.wechat_ai_customer_service.adapters.reception_topics import PRICE_QUOTE_THEN_HANDOFF
from apps.wechat_ai_customer_service.workflows import reply_evidence_builder


class IsolatedCatalog:
    tenant_id = "chejin"

    def list_items(self, kind, **kwargs):
        with SessionLocal() as db:
            rows = db.scalars(select(KnowledgeItem).where(
                KnowledgeItem.tenant_id == self.tenant_id, KnowledgeItem.category_id == kind,
                KnowledgeItem.status == "active",
            ))
            return [row.payload for row in rows]


def ordinary_reply(text, need, mode="direct_answer"):
    return {"can_answer": True, "understanding": {"need": need}, "answer_mode": mode,
            "reply_strategy": {}, "reply_segments": [text],
            "risk": {"risk_level": "low", "risk_tags": [], "needs_handoff": False},
            "recommended_action": "send_reply", "confidence": 0.98, "reason": need}


def model_answer(messages):
    content = messages[-1]["content"]
    data = json.JSONDecoder().raw_decode(content)[0]
    scenario = os.environ.get("PRICE_POLICY_SCENARIO")
    promise = "我帮你查一下这台车的价格。"
    if "review_request" in data:
        review = {"claim_kind": "factual", "verdict": "pass", "confidence": 0.99,
                "semantic_errors": [], "hard_boundary_concerns": [], "warnings": [],
                "repair_instruction": "", "customer_visible_risk": "low", "reason": "测试审核通过。"}
        if data["review_request"].get("check_requested_action") and scenario != "missing_verdict":
            if data["review_request"]["draft_reply"] == promise:
                review.update(required_action="quote_public_price", verdict="repair", semantic_errors=["本轮未答报价"],
                              repair_instruction="按本轮查库结果回答。")
            elif scenario == "truthful_empty":
                assert data["review_request"]["catalog_protocol"]["receipt"]["scan_complete"]
                review["required_action"] = "reply"
        return review
    brain = data.get("brain_input", {})
    protocol = brain.get("catalog_protocol", {})
    history = protocol.get("sources", [])
    if protocol.get("phase") == "not_queried":
        if scenario == "greeting":
            return ordinary_reply("您好！", "回应问候")
        delayed = PRICE_QUOTE_THEN_HANDOFF in content or (
            "先查公开价并报价，再议价才转销售。" in content and any("帕美" in msg["content"] for msg in history))
        if not delayed or any("还能再便宜" in msg["content"] for msg in history):
            return {"can_answer": False, "understanding": {"need": "议价"}, "answer_mode": "handoff",
                    "reply_strategy": {}, "reply_segments": ["我请销售同事和您沟通。"],
                    "risk": {"risk_level": "low", "risk_tags": [], "needs_handoff": True,
                             "handoff_reason": "customer_high_intent"},
                    "recommended_action": "handoff", "confidence": 0.98, "reason": "按本轮规则交接。"}
        requires_query = protocol.get("required_action") in ("catalog_query", "quote_public_price")
        if scenario in {"declared", "omitted", "stubborn", "missing_verdict", "truthful_empty"} and (
                not requires_query or scenario == "stubborn"):
            return ordinary_reply(promise, "查指定车型的公开售价",
                                  "quote_product_fact" if scenario == "declared" else "direct_answer")
        return {"catalog_query": {"operation": "search", "requirement_state": "clear",
                "budget": {"state": "not_mentioned", "source_ids": []}, "filters": [],
                "source_ids": ["M1", "M2"], "reference_ids": [], "exclude_ids": [],
                "unsupported_requirements": [], "interpretation": "查客户所指车辆的公开售价",
                "name_queries": [{"text": "2024款保时捷帕美" if scenario == "custom" else "2024款发送门禁测试车", "kind": "reference", "source_ids": ["M1"]}]}}
    if scenario == "truthful_empty":
        assert not brain.get("content_basis", {}).get("product_master", {}).get("items")
        return ordinary_reply("这台车的公开售价目前无法核实，您能确认一下完整车型吗？", "本轮未查到价格")
    if scenario == "after_lookup":
        return ordinary_reply(promise, "报价")
    products = brain.get("content_basis", {}).get("product_master", {}).get("items", [])
    # Deliberately hallucinate when the catalog is empty, even on repair attempts.
    price = products[0]["price"] if products else 12.88
    name = products[0]["name"] if products else "2024款发送门禁测试车"
    text = f"{name}这台目前售价{price}万元。"
    if "像一位熟悉保时捷的顾问" in content:
        text += "想了解配置的话，咱们可以逐项看。"
    elif "像一位熟悉多个品牌的选车顾问" in content:
        text += "您也可以说说用途，咱们一起比较。"
    return {"can_answer": True, "understanding": {"need": "报价"}, "answer_mode": "quote_product_fact",
            "reply_strategy": {}, "reply_segments": [text],
            "risk": {"risk_level": "low", "risk_tags": [], "needs_handoff": False},
            "recommended_action": "send_reply", "confidence": 0.98, "reason": "测试报价。"}


def local(request, **kwargs):
    folder = Path(os.environ["PRICE_POLICY_WIRES"])
    messages = json.loads(request.data)["messages"]
    (folder / f"wire-{len(list(folder.glob('wire-*.json')))}.json").write_text(
        json.dumps(messages, ensure_ascii=False))
    if (folder / "hold-first").exists() and not (folder / "released").exists():
        deadline = time.monotonic() + 10
        while not (folder / "released").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("operator did not release the first recorded request")
            time.sleep(0.01)
    answer = model_answer(messages)
    return io.BytesIO(json.dumps({"choices": [{"message": {"role": "assistant", "content":
        json.dumps(answer, ensure_ascii=False)}, "finish_reason": "stop"}]}).encode())


if __name__ == "__main__":
    reply_evidence_builder.KnowledgeRuntime = IsolatedCatalog
    llm_config.llm_urlopen = local
    raise SystemExit(main())
