import json
from pathlib import Path

import pytest
from sqlalchemy import select, func

import test_hook_native_send_http as native
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.c3 import MessageBatch, ReplyAction, SentAck
from app.models.knowledge_management import ManagedKnowledgeRevision
from app.models.operations import ReplyBank
from app.services import reply_bank
from app.services.ai_adapter import RealOmniAutoAIEngineAdapter
from test_c3_api import _create_listed_vehicle
from test_hook_business_http import clean
from test_phase3_operations import data


def model_suggestions(instruction, payload):
    note = payload["operator_input"]
    knowledge = "指帕拉梅拉" in note
    return {"suggestions": [{"kind": "车型别名知识" if knowledge else "新增问题",
            "title": "门店车型别名" if knowledge else "称呼偏好", "target": payload["question"]["id"],
            "original": note, "text": note, "category": "接待风格", "basis": note, "reason": "本地配置模型替身"}]}


@pytest.mark.parametrize(("alias", "published"), [("帕梅", False), ("帕梅", True), ("青岚九号", False), ("青岚九号", True)])
def test_alias_draft_to_inventory_and_observed_ack(monkeypatch, tmp_path, alias, published):
    settings = get_settings()
    monkeypatch.setattr(settings, "omniauto_knowledge_tenant", "chejin")
    monkeypatch.setattr(settings, "c3_ai_adapter_mode", "real")
    monkeypatch.setattr(settings, "feishu_app_id", "")
    monkeypatch.setattr(settings, "c3_omniauto_config_path", str(Path(__file__).parents[1] / "configs/chejin_c3_brain.json"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setenv("PRICE_POLICY_WIRES", str(tmp_path))
    monkeypatch.setattr(RealOmniAutoAIEngineAdapter, "_provider_worker_script",
                        Path(__file__).parent / "fixtures/reply_alias_provider.py")
    monkeypatch.setattr(reply_bank, "ask_model", model_suggestions)
    w, task, account, binding = native.bound()
    vehicle_id = _create_listed_vehicle("2024款帕拉梅拉")
    note = "帕美、帕梅都指帕拉梅拉" if alias == "帕梅" else "本店的青岚九号指帕拉梅拉"
    draft = data("POST", "/knowledge/items", json={"title": "原有别名草稿", "content": note})
    bank = data("GET", "/reply-settings")
    with SessionLocal() as db:
        db.add(ReplyBank(tenant_id="control-unit", document={"untouched": True}, published=[], version=13))
        db.commit()
    category = "/reply-settings/questions/price/analyze"
    bank = data("POST", category, json={"version": bank["version"], "note": note})
    sg = bank["suggestions"][-1]
    path = "/reply-settings/suggestions/" + sg["id"] + "/knowledge-draft"
    bank = data("POST", path, json={"version": bank["version"]})
    assert bank["suggestions"][-1]["knowledge_item_id"] == draft["id"]
    reopened = data("POST", path, json={"version": bank["version"]})
    assert reopened == bank
    preference = "客户叫帕美，我们也叫帕美"
    bank = data("POST", category, json={"version": bank["version"], "note": preference})
    style = bank["suggestions"][-1]
    assert style["kind"] == "新增问题"
    accepted = data("POST", "/reply-settings/suggestions/" + style["id"], json={"version": bank["version"], "suggestion": style})
    assert any(q["title"] == "称呼偏好" and q["category"] == "接待风格" and q["options"] == [preference]
               for q in accepted["questions"])
    previous = data("GET", "/knowledge/summary")["current_release"]["version"]
    preview = data("POST", "/knowledge/releases/preview", json={"item_id": draft["id"], "operation": "create",
                       "expected_updated_at": draft["updated_at"]})
    assert preview["can_publish"]
    assert [item["id"] for item in data("GET", "/reply-settings")["suggestions"]] == [sg["id"]]
    if published:
        data("POST", "/knowledge/releases", json={"preview_id": preview["preview_id"], "content_digest": preview["content_digest"]})
    assert [item["id"] for item in data("GET", "/reply-settings")["suggestions"]] == ([] if published else [sg["id"]])
    current = data("GET", "/knowledge/summary")["current_release"]["version"]
    assert (previous != current) == published
    history = native.coverage(binding)
    for scan in history["scans"]:
        rows = scan["databases"][0]["pages"][0]
        rows[0]["StrContent"] = "想看车"
        rows[1]["StrContent"] = "有" + alias + "吗"
    monkeypatch.setattr(native, "bound", lambda: (w, task, account, binding))
    monkeypatch.setattr(native, "coverage", lambda _: history)
    _, permit = native.settle_native_history_match("unique", monkeypatch)
    wires = [json.loads(f.read_text()) for f in sorted(tmp_path.glob("wire-*.json"))]
    understanding = json.JSONDecoder().raw_decode(wires[0][-1]["content"])[0]["brain_input"]
    assert (note in json.dumps(understanding["content_basis"], ensure_ascii=False)) == published
    assert preference not in str(understanding["content_basis"]["formal_knowledge_sources"])
    with SessionLocal() as db:
        chk = db.get(ReplyBank, "control-unit")
        assert chk.version == 13 and chk.document == {"untouched": True}
        assert db.scalar(select(func.count()).select_from(ManagedKnowledgeRevision).where(
            ManagedKnowledgeRevision.content == preference)) == 0
        act = db.get(ReplyAction, permit["reply_action_id"])
        batch = db.get(MessageBatch, act.batch_id)
        result = batch.ai_response_snapshot["raw_payload"]["omniauto_brain_result"]
        receipt = result["catalog_protocol"]["receipt"]
        match = receipt["name_results"][0]
        assert match["matched_ids"] == ([vehicle_id] if published else [])
        assert ("12.88万元" in permit["reply_text"]) == published
        assert len(list(db.scalars(select(SentAck).where(SentAck.reply_action_id == act.id)))) == 1
        evidence = dict(original=note, question=history["scans"][0]["databases"][0]["pages"][0][1]["StrContent"],
                        knowledge_draft_id=draft["id"], previous_release=previous, active_release=current, model_had_fact=published,
                        conversation=binding["conversation_id"], query=receipt["query_id"], matched_ids=match["matched_ids"],
                        actual_price=12.88 if published else None, text=permit["reply_text"], task=permit["task_id"],
                        ack=db.scalar(select(SentAck.id).where(SentAck.reply_action_id==act.id)), other_tenant_version=chk.version)
    print(json.dumps(evidence, ensure_ascii=False))


def test_alias_evidence_must_be_customer_and_published():
    from apps.wechat_ai_customer_service.workflows import catalog_query as catalog

    name = {"text": "帕梅", "kind": "reference", "source_ids": ["m1"],
            "knowledge_alias": {"canonical": "帕拉梅拉", "source_id": "k1"}}
    message = {"id": "m1", "sender": "client", "content": "有帕梅吗"}
    entry = {"release_id": "r1", "revision_id": "rev", "content": "帕梅指帕拉梅拉"}
    for altered_message, entries in [
        (message, {}), (message, {"k1": {**entry, "release_id": None}}),
        (message, {"k1": {**entry, "content": "帕美指帕拉梅拉"}}),
        (message, {"k1": {**entry, "content": "帕梅指另一车系"}}),
        ({**message, "content": "有卡宴吗"}, {"k1": entry}),
        ({**message, "sender": "agent"}, {"k1": entry}),
    ]:
        with pytest.raises(catalog.CatalogQueryError, match="knowledge_alias_not_grounded"):
            catalog._verified_alias_targets([name], [altered_message], entries)
    targets = catalog._verified_alias_targets([name], [message], {"k1": entry})
    unrelated = {"id": "other", "data": {"name": "帕梅"}}
    assert not catalog.resolve_names([name], [unrelated], search=True, alias_targets=targets)[0]["matched_ids"]


@pytest.mark.parametrize("change", ["legacy", "title", "content"])
def test_alias_only_completes_for_its_published_draft(monkeypatch, change):
    from copy import deepcopy
    from test_knowledge_management import _confirm, _preview, _update_draft

    note = "帕美、帕梅都指帕拉梅拉"
    monkeypatch.setattr(reply_bank, "ask_model", model_suggestions)
    monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    base = "/reply-settings"
    bank = data("POST", base + "/questions/price/analyze", json={"version": 0, "note": note})
    alias_id = bank["suggestions"][0]["id"]
    bank = data("POST", base + "/suggestions/" + alias_id + "/knowledge-draft", json={"version": bank["version"]})
    suggestion = bank["suggestions"][0]
    item = data("GET", "/knowledge/items/" + suggestion["knowledge_item_id"])
    assert item["draft_revision_id"] == suggestion["knowledge_draft_revision_id"]
    bank = data("POST", base + "/questions/price/analyze",
                json={"version": bank["version"], "note": "客户叫帕美，我们也叫帕美"})
    style_id = bank["suggestions"][-1]["id"]
    with SessionLocal() as db:
        owner = db.get(ReplyBank, "chejin")
        doc = deepcopy(owner.document)
        if change == "legacy":
            doc["suggestions"][0].pop("knowledge_draft_revision_id")
            owner.document = doc
        db.add(ReplyBank(tenant_id="other-unit", document=deepcopy(doc), published=[], version=25))
        db.commit()

    def pending():
        return [s["id"] for s in data("GET", base)["suggestions"]]

    def publish(draft):
        _confirm(_preview({"item_id": draft["id"], "operation": draft["draft_operation"],
                           "expected_updated_at": draft["updated_at"]}))

    # Publishing a different item with the very same text does not count.
    other = data("POST", "/knowledge/items", json={"title": "另一条知识", "content": note})
    publish(other)
    assert pending() == [alias_id, style_id]

    if change != "content":
        if change == "title":
            renamed = _update_draft(item, title="运营核对后的题名")
            assert renamed["draft_revision_id"] != item["draft_revision_id"] and renamed["content"] == note
            item = renamed
        publish(item)
        owner_pending = pending()
        assert owner_pending == [style_id]
        # Even a stale client using a different unit's linked item/revision
        # cannot close that unit's suggestion.
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "other-unit")
        assert pending() == [alias_id, style_id]
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", "chejin")
    else:
        changed = _update_draft(item, content="帕梅专指试验中的另一个车系。")
        assert changed["draft_revision_id"] != item["draft_revision_id"]
        publish(changed)
        owner_pending = pending()
        assert owner_pending == [alias_id, style_id]
    details = data("GET", "/knowledge/items/" + item["id"])
    print(json.dumps(dict(probe=change, item=item["id"], linked=suggestion["knowledge_draft_revision_id"],
                          published=details["current_revision_id"], final_content=details["published_content"],
                          expected_fact=note, alias_id=alias_id, style_id=style_id,
                          other_item=other["id"], owner_pending=owner_pending), ensure_ascii=False))
