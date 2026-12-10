"""Only the provider and inventory connection are substituted. Input comes from the production prompt."""
import json

import price_policy_provider as provider


def answer(messages):
    payload = json.JSONDecoder().raw_decode(messages[-1]["content"])[0]
    if "review_request" in payload:
        return {"claim_kind": "factual", "verdict": "pass", "confidence": 0.99,
                "semantic_errors": [], "hard_boundary_concerns": [], "warnings": [],
                "repair_instruction": "", "customer_visible_risk": "low", "reason": "合成审核"}
    brain = payload["brain_input"]
    protocol = brain["catalog_protocol"]
    source = protocol["sources"][-1]
    alias = source["content"].removeprefix("有").removesuffix("吗")
    if protocol["phase"] == "not_queried":
        name = {"text": alias, "kind": "reference", "source_ids": [source["id"]]}
        for sid, row in brain["content_basis"]["formal_knowledge_sources"].items():
            if alias in row["content"] and "指帕拉梅拉" in row["content"]:
                name["knowledge_alias"] = {"canonical": "帕拉梅拉", "source_id": sid}
        return {"catalog_query": {"operation": "search", "requirement_state": "clear",
                "budget": {"state": "not_mentioned", "source_ids": []}, "filters": [],
                "source_ids": [source["id"]], "reference_ids": [], "exclude_ids": [],
                "unsupported_requirements": [], "interpretation": "查客户说的车", "name_queries": [name]}}
    products = brain["content_basis"]["product_master"]["items"]
    if products:
        return provider.ordinary_reply(f"有一台{alias}，公开售价{products[0]['price']}万元。", "按库存回复", "quote_product_fact")
    return provider.ordinary_reply("方便确认一下车型全称吗？", "核对车型", "ask_clarifying_question")


if __name__ == "__main__":
    provider.model_answer = answer
    provider.reply_evidence_builder.KnowledgeRuntime = provider.IsolatedCatalog
    provider.llm_config.llm_urlopen = provider.local
    raise SystemExit(provider.main())
