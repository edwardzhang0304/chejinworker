from copy import deepcopy

import pytest

from apps.wechat_ai_customer_service.workflows.model_input_contract import brain_model_view, review_model_view


def project(authority, protocol, stage):
    if stage == "review":
        return review_model_view({"authority_evidence_summary": authority, "catalog_protocol": protocol})
    return brain_model_view({"content_basis": authority, "catalog_protocol": protocol}, default_principles={})


@pytest.mark.parametrize("stage", ["draft", "review"])
def test_duplicate_catalog_fields_only_in_model_view(stage):
    description = "原漆 / 备注：仅供参考"
    prefix = "原始备注：车辆描述：" + description + " / 排量：2.9T"
    field = "车辆描述：" + description
    specs = [prefix + " / " + field, field, prefix + " / " + field + " ", prefix + " / " + field + " / 独有备注"]
    products = [{"id": str(i), "source_type": "chejin_backend", "specs": text,
                 "public_details": {"customer_description": description}} for i, text in enumerate(specs)]
    products.append({**products[0], "source_type": "legacy"})
    rows = [{"id": key, "sender": "customer", "content": "还有吗"} for key in ("1", "2")]
    authority = {"product_master": {"items": products}}
    protocol = {"sources": rows, "receipt": {"query": {"source_evidence": deepcopy(rows)}}}
    original = deepcopy((authority, protocol))
    result = project(authority, protocol, stage)
    items = result.get("content_basis", result.get("authority_evidence_summary"))["product_master"]["items"]
    assert [row["specs"] for row in items] == [prefix, "", specs[2], specs[3], specs[0]]
    assert all(row["public_details"]["customer_description"] == description for row in items)
    assert result["catalog_protocol"]["sources"] == rows
    assert result["catalog_protocol"]["receipt"]["query"] == {"source_evidence_ref": "catalog_protocol.sources"}
    assert (authority, protocol) == original


@pytest.mark.parametrize("change", ["id", "sender", "content", "order", "missing", "incomplete", "empty", "whitespace"])
def test_distinct_or_unverifiable_source_tables_survive(change):
    rows = [{"id": key, "sender": "customer", "content": "同一句"} for key in ("1", "2")]
    if change == "incomplete":
        del rows[0]["sender"]
    elif change in {"empty", "whitespace"}:
        rows[0]["content"] = "" if change == "empty" else " \t"
    evidence = deepcopy(rows)
    if change in {"id", "sender", "content"}:
        evidence[0][change] = "另一个值"
    elif change == "order":
        evidence.reverse()
    elif change == "missing":
        evidence.pop()
    protocol = {"sources": rows, "receipt": {"query": {"source_evidence": evidence}}}
    assert project({}, protocol, "review")["catalog_protocol"] == protocol
