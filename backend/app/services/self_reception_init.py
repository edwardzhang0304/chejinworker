"""Explicit self-use import from the welcome-only 0.11.1 release."""
import hashlib
from pathlib import Path

from app.contracts.shared_rules import shared_adapter
from app.core.config import get_settings
from app.errors import AppError
from app.services import reply_bank as bank
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter

# The self-use release source (17629e10). Reject local edits to the original
# instructions instead of silently inventing a customer's current defaults.
SOURCE_HASHES = {
    "workflows/model_input_contract.py": "de768ca4b2e5b486317fe97326a217d59f6375071225830e774f3273676ef347",
    "workflows/customer_service_brain.py": "af8fc31b07f15789c5c775646473d24ae9a7590ecfbc1831654f99d6fe367a15",
    "prompts/persona.md": "77500481d57f5d06607e6f207ef6991df5c36835e8cc48f345991c4d664ea58e",
}


def check_tenant():
    if get_settings().omniauto_knowledge_tenant != "chejin":
        raise AppError("SELF_TENANT_REQUIRED", "仅支持自用单位 chejin，请核对部署配置。")


def initial_questions():
    topics = shared_adapter("reception_topics")
    personas = [{"id": key, "category": topics.PERSONA_CATEGORY, "title": title,
                 "method": options[0], "options": list(options)}
                for key, (title, options) in topics.PERSONA.items()]
    return personas + [
        {"id": key, "category": category, "title": title, "original": original,
         "method": topics.initial_method(key),
         **({"options": [topics.PRICE_FIRST_HANDOFF, topics.PRICE_QUOTE_THEN_HANDOFF]} if key == "price" else {})}
        for key, (category, title, original) in topics.TOPICS.items()
    ]


def baseline(old_runtime: Path):
    check_tenant()
    root = old_runtime / "apps/wechat_ai_customer_service"
    prompts = {}
    for file, expected in SOURCE_HASHES.items():
        content = (root / file).read_bytes()
        if hashlib.sha256(content).hexdigest() != expected:
            raise AppError("BASELINE_CHANGED", f"旧版 {file} 与自用发布记录不同，请重新核对。")
        if file in {"workflows/model_input_contract.py", "prompts/persona.md"}:
            prompts[file] = content.decode("utf-8")
    adapter = RealOmniAutoAIEngineAdapter
    adapter._load_brain()  # initialize the configured OmniAuto module path
    config = adapter._load_config()
    brain = config["customer_service_brain"]
    return {
        "tenant": "chejin",
        "release": "0.11.1/17629e10",
        "source_sha256": SOURCE_HASHES,
        "effective_config_sha256": config["_brain_config_source"]["effective_brain_sha256"],
        "prompt_sources": prompts,
        "model": brain["model"],
        "sampling": brain["_stage_sampling_snapshot"],
        "deployment_sha256": hashlib.sha256(get_settings().client_release_public_base_url.encode()).hexdigest(),
    }


def plan(db, snapshot):
    check_tenant()
    version, doc = bank.current(db)
    # Version zero is a virtual sample page. Persisted operator data is owned
    # by the operator, including drafts or suggestions referring to sample IDs.
    existing = doc["questions"] if version else []
    existing_by_id = {q["id"]: q for q in existing}
    existing_titles = {q["title"] for q in existing}
    old_questions = doc.get("self_reception_baseline", {}).get("baseline", {}).get("questions", [])
    old_categories = {q["id"]: q["category"] for q in old_questions}
    moved = []
    added, preserved = [], []
    for q in snapshot["questions"]:
        row = existing_by_id.get(q["id"])
        (preserved if row or q["title"] in existing_titles else added).append(q["id"])
        if row and row["category"] == old_categories.get(q["id"]) and row["category"] != q["category"]:
            moved.append({"id": row["id"], "from": row["category"], "to": q["category"]})
    return {"baseline": snapshot, "version": version, "added": added, "preserved": preserved, "moved": moved}


def apply_reviewed(db, actor, reviewed, snapshot):
    check_tenant()
    if reviewed.get("baseline") != snapshot:
        raise AppError("BASELINE_CHANGED", "首版清单或当前配置已变化，请重新导出核对。", 409)
    version, doc = bank.current(db)
    previous = doc.get("self_reception_baseline")
    if previous and previous["baseline"] == snapshot:
        return "already_initialized"
    if previous:
        old = previous["baseline"]
        current_by_id = {q["id"]: q for q in snapshot["questions"]}
        if ({k: v for k, v in old.items() if k != "questions"} !=
                {k: v for k, v in snapshot.items() if k != "questions"}
                or any(q["id"] not in current_by_id or
                       {**q, "category": current_by_id[q["id"]]["category"]} != current_by_id[q["id"]]
                       for q in old["questions"])):
            raise AppError("BASELINE_CHANGED", "原首版发生变化，请重新核对来源。", 409)
    if reviewed != plan(db, snapshot):
        raise AppError("REPLY_BANK_STALE", "题库或首版清单已变化，请重新核对。", 409)

    def edit(doc):
        if not version:
            doc["questions"] = []
        for move in reviewed["moved"]:
            bank.get_question(doc, move["id"])["category"] = move["to"]
        ordered = list(dict.fromkeys(q["category"] for q in snapshot["questions"]))
        used = {r["category"] for r in doc["questions"] + doc["suggestions"]}
        old_defaults = set(bank.starter()["categories"])
        if previous:
            old_defaults.update(q["category"] for q in previous["baseline"]["questions"])
        doc["categories"] = ordered + [c for c in doc["categories"]
                                       if c not in ordered and (c in used or c not in old_defaults)]
        doc["self_reception_baseline"] = {**reviewed, "added": (previous or {}).get("added", []) + reviewed["added"]}
        for item in snapshot["questions"]:
            if item["id"] not in reviewed["added"]:
                continue
            category = item["category"]
            q = bank.Question(id=item["id"], title=item["title"], category=category,
                              options=item.get("options", [item["method"]]), selected=item["method"], examples=[])
            bank.save_question(doc, q)
            bank.publish(doc, q.id, actor)
        order = {q["id"]: i for i, q in enumerate(snapshot["questions"])}
        doc["questions"].sort(key=lambda q: order.get(q["id"], len(order)))
        topics = shared_adapter("reception_topics")
        persona_ids = [q["id"] for q in doc["questions"] if q["id"] in topics.PERSONA]
        if persona_ids:
            doc["persona_section"] = {"category": topics.PERSONA_CATEGORY, "question_ids": persona_ids}

    bank.save(db, actor, version, "initialize_self_0111", edit)
    return "initialized"
