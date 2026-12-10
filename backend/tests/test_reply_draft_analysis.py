import pytest

from app.errors import AppError
from app.services import reply_bank


def test_no_duplicate_model_call_for_same_successful_analysis(monkeypatch):
    doc = reply_bank.starter()
    calls = []
    def model(prompt, payload):
        calls.append(payload["operator_input"])
        if len(calls) == 1:
            raise AppError("MODEL_TIMEOUT", "超时", 503)
        return {"suggestions": []}

    monkeypatch.setattr(reply_bank, "ask_model", model)
    with pytest.raises(AppError):
        reply_bank.analyze(doc, "price", "请按例子分析")
    reply_bank.analyze(doc, "price", "请按例子分析")
    reply_bank.analyze(doc, "price", "请按例子分析")
    assert len(calls) == 2
    reply_bank.get_question(doc, "price")["examples"].append({"ask": "能再便宜吗", "reply": "请销售核实"})
    reply_bank.analyze(doc, "price", "请按例子分析")
    assert len(calls) == 3


def test_starter_options_only_return_selected_existing_answers(monkeypatch):
    doc = reply_bank.starter()
    doc["questions"][0]["options"] = ["像专业顾问", "先核实已有的费用政策"]
    def matching(prompt, payload):
        assert payload["title"] == "报价含过户费吗"
        return {"choices": [row["id"] for row in payload["candidates"] if row["option"] == "先核实已有的费用政策"]}

    monkeypatch.setattr(reply_bank, "ask_model", matching)
    assert reply_bank.starter_options(doc, "报价含过户费吗") == ["先核实已有的费用政策"]
    monkeypatch.setattr(reply_bank, "ask_model", lambda *args: {"choices": [-1]})
    with pytest.raises(AppError):
        reply_bank.starter_options(doc, "报价含过户费吗")


def test_pending_analysis_uses_saved_input_and_rejects_superseded_ticket(monkeypatch):
    doc = reply_bank.starter()
    q = reply_bank.Question.model_validate(reply_bank.get_question(doc, "price"))
    reply_bank.save_question(doc, q, "第一次的销售原话")
    first = doc["pending_analysis"]["price"]["id"]
    q.title = "改后的题意"
    reply_bank.save_question(doc, q, "第二次的销售原话")
    ticket = doc["pending_analysis"]["price"]["id"]
    assert ticket != first
    calls = []

    def model(_prompt, data):
        calls.append(data["operator_input"])
        if len(calls) == 1:
            raise AppError("UNAVAILABLE", "超时", 503)
        return {"suggestions": []}

    monkeypatch.setattr(reply_bank, "ask_model", model)
    with pytest.raises(AppError) as replaced:
        reply_bank.analyze_saved(doc, "price", "", first)
    assert replaced.value.code == "ANALYSIS_REPLACED"
    with pytest.raises(AppError):
        reply_bank.analyze_saved(doc, "price", "", ticket)
    assert doc["pending_analysis"]["price"]["id"] == ticket
    doc["categories"].append("乙新增的分类")
    reply_bank.analyze_saved(doc, "price", "过期页面的文本", ticket)
    assert calls == ["第二次的销售原话", "第二次的销售原话"]
    assert not doc["pending_analysis"]
