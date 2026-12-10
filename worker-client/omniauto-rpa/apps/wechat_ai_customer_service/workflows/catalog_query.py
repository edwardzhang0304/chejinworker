"""Hook Brain catalog contract: AI meaning, deterministic tenant inventory query.

No customer-language parsing, provider calls, business state writes or sends.
Receipts are constructed here, never accepted from a model response.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any

from apps.wechat_ai_customer_service.workflows.model_input_contract import ALTERNATIVE_CAR_GUIDANCE
from apps.wechat_ai_customer_service.workflows.catalog_budget import amount_role, catalog_budget_around_upper, budget_statement
from apps.wechat_ai_customer_service.adapters.vehicle_fields import (
    canonical_enum, numeric_field, ENERGY_TYPES, DRIVE_TYPES, SERIES_OPTIONS,
    CATALOG_FILTER_TYPES, catalog_text_value, factual_number_spans, registration_month,
)


SENT_ALTERNATIVE_KINDS = {"confirmed_native_reply", "confirmed_before_alternatives"}

PROTOCOL = "vehicle_query_v1"
MODEL_QUERY_CONTRACT = "vehicle_need_v2"
SHORT_SOURCE_CONTRACT = "vehicle_need_v3"
TEXT_FIELDS = {field for field, kind in CATALOG_FILTER_TYPES.items() if kind == "text"}
NUMBER_FIELDS = {field for field, kind in CATALOG_FILTER_TYPES.items() if kind == "number"}
DATE_FIELDS = {field for field, kind in CATALOG_FILTER_TYPES.items() if kind == "year_month"}
QUERY_REQUIRED_FIELDS = ("version", "operation", "requirement_state", "budget", "filters", "reference_ids",
                         "exclude_ids", "sort", "source_ids", "unsupported_requirements", "interpretation")
QUERY_ENVELOPE_EXAMPLE = {"catalog_query": {
    "version": 1, "operation": "search", "requirement_state": "clear",
    "budget": {"state": "not_mentioned", "unit": "万元", "source_ids": []},
    "filters": [], "name_queries": [], "reference_ids": [], "exclude_ids": [], "sort": "price_asc",
    "source_ids": ["消息ID"], "unsupported_requirements": [], "interpretation": "按客户原话说明需求与待核验条件",
}}
QUERY_FORMAT_INSTRUCTION = (
    "首轮查车必须输出完整外层对象，不能把QUERY字段直接放在最外层。合法结构示例（值须按真实需求替换）："
    + json.dumps(QUERY_ENVELOPE_EXAMPLE, ensure_ascii=False, separators=(",", ":"))
    + "。catalog_query内必填字段：" + ",".join(QUERY_REQUIRED_FIELDS)
    + "；只有name_queries可省略。sort即使没有预算也必须填写，只能选price_asc/price_desc/budget_distance；"
      "不支持的筛选或排序条件保留在unsupported_requirements，不得省略字段或假装已筛选。"
      "所有预算状态均须保留unit=万元；不允许用示例值替客户设预算。"
)

QUERY_INSTRUCTION = """
本轮车辆事实只能通过 catalog_query 获取。未查询不代表没有库存；历史推荐不是当前库存证明。
先理解完整当前消息和历史，分清当前总预算、以前预算、首付、月供、否定、指代及拒绝旧推荐。
需要库存、价格、车辆参数、实拍、推荐或比较时，首轮只输出 {"catalog_query": QUERY}，不同时输出回复。
无需车辆事实的闲聊/常识可直接输出原 BrainPlan；意思含糊可用原 send_reply + ask_clarifying_question。
QUERY字段说明：version为整数1；operation选search/details/compare；requirement_state选clear/uncertain。
budget.state选specified/unlimited/not_mentioned/uncertain，unit固定万元。
filters每项为{"field":"brand","op":"eq","value":"大众","source_ids":["消息ID"]}这样的条件对象。
name_queries每项为{"text":"客户点名的完整车型称呼","kind":"reference","source_ids":["消息ID"]}，kind选reference/exclude。
预算 specified 时 upper/around 仅填写 value，range 仅填写 lower/upper；其他状态不填金额或mode；not_mentioned使用source_ids=[]。
指定上限预算对象示例：{"state":"specified","unit":"万元","mode":"upper","value":4,"source_ids":["消息ID"]}。
指定区间预算对象示例：{"state":"specified","unit":"万元","mode":"range","lower":3,"upper":5,"source_ids":["消息ID"]}。金额必须来自真实预算，不照抄示例。
当前未提但历史有可靠预算时应解析成 specified 并引用该历史消息；未设预算询问品牌允许 not_mentioned。
unlimited 只用于客户明确取消预算，uncertain 用于含糊或矛盾。首付/月供不等于总价，不用最近出现的数字覆盖总预算。
先把客户需求对应到已有筛选能力：品牌用 brand（如大众）；车系分类用 series（如德系车）；车身类型用 model（如轿车、SUV、MPV）；能源用 energy_type；驱动方式用 drive_type；车辆所在地用 location；排量用 displacement（如1.5T）。这些文字条件要某一个值时用 eq，接受多个值时用 in。
这里的 model 是车身类型，不是具体车名。客户要轿车，可以直接按 model 筛选，不要误写成不支持；合法条件示例为 {"field":"model","op":"eq","value":"轿车","source_ids":["客户提出该需求的消息ID"]}。客户点名宝马320Li等具体车辆名称，使用 name_queries；示例不是默认需求，不能替客户补条件。
里程 mileage_km（公里）、容量 battery_capacity_kwh（度）、油耗 fuel_consumption_l_per_100km（升/百公里）、电耗 electric_consumption_kwh_per_100km（度/百公里）用 eq/gte/lte。排量是文字，不能据此作数值大小比较。
外观颜色用 exterior_color，内饰颜色用 interior_color，支持 eq/in；白和白色等基本颜色同义，不把珍珠白、米白或双色擅自合并。首次上牌日期用 first_registration，值为YYYY-MM，支持eq/gte/lte；某年内用该年01到12月的两个条件。点名车系用search，年款保留在name_queries.text（如22款雅阁），不上牌日期筛；事故史仍待核实。
确实无法用现有条件表达的需求放在 unsupported_requirements，这里只能填文字列表，例如 ["无大修"]，不能填带text或source_ids的对象；没有这类要求就填 []。文字筛选只支持等于或多选，不支持不等于；客户只说不要SUV时，不能擅自改成只要轿车而漏掉MPV等其他类型，应保留未核实的排除要求。车源缺少字段也不能当作满足，不能为了完成查询丢掉客户条件。
name_queries可为空；首次点名车型用name_queries，程序按全库公开名称/型号/别名字面匹配；不要编造ID。品牌找车用filters，不是name_queries。多义或未找到须澄清，不等于没有库存。reference_ids/exclude_ids只允许known_ids中有可信来源的ID；历史仅有名称则按名称查，不自造ID。
所有条件先查全库再限制展示。拒绝旧推荐用 exclude_ids；点名旧车问价比较用 reference_ids。
客户说“第一个/另一台/那台车”等延续上轮推荐时，先看known_ids里已确认发送的reply_text及vehicle_name，把实际话术中的顺序和名称对应到车辆ID；known_ids本身的排列不是推荐顺序。能确定所指就用reference_ids，不要把全名改成简称重新做name_queries。排除所指车用exclude_ids，比较用多个reference_ids。不能唯一确定就澄清，不猜选。历史名称与话术只用于理解指代，车辆状态、参数及实拍以本轮查询为准。
引用ID必须来自附带的消息来源表/历史推荐记录，不得编造。query_id/tenant/snapshot/统计由程序生成，不要输出。
查车输出最外层只有 catalog_query 一个字段；写完它的内容后直接结束整个对象，外层不能再加第二个字段，也不能附加回复或格式说明。
around只表示客户说的目标金额，程序按统一已批准范围换算，不自行发明范围。
第二轮收到程序查询回执后，只输出原BrainPlan；不得再次查询或改变需求。保持不确定条件说明；
推荐依据recommendations中的ID及product_master对应车源，references中的ID仅用于点名事实，不能用超预算references挤掉预算内推荐。
零匹配只代表回执所列条件范围；未知字段/不支持条件不等于全店无车。
数量/最低最高报价必须声明facts_claimed：fact_type=catalog_match_count/catalog_price_min/catalog_price_max，
source_level=catalog_query，source_id=程序query_id，value=准确数值（价格单位万元，数量0也须声明）。
只有完整查询且无未知字段/未核验条件/未解决指代才可用此聚合权威；正文必须限定相同查询范围。
"""

QUERY_INSTRUCTION += "\n可用能源值：" + json.dumps(ENERGY_TYPES, ensure_ascii=False) + "；驱动：" + json.dumps(DRIVE_TYPES, ensure_ascii=False) + "；车系：" + json.dumps(SERIES_OPTIONS, ensure_ascii=False)
QUERY_INSTRUCTION += "\n" + QUERY_FORMAT_INSTRUCTION


V2_QUERY_EXAMPLE = deepcopy(QUERY_ENVELOPE_EXAMPLE)
V2_QUERY_EXAMPLE["catalog_query"].pop("version")
V2_QUERY_EXAMPLE["catalog_query"].pop("sort")
V2_QUERY_EXAMPLE["catalog_query"]["budget"].pop("unit")


def model_contract(protocol: dict) -> str:
    value = protocol.get("model_query_contract", PROTOCOL)
    if value not in (PROTOCOL, MODEL_QUERY_CONTRACT, SHORT_SOURCE_CONTRACT):
        raise CatalogQueryError("unsupported_model_query_contract", fields=["model_query_contract"])
    return value


def query_format_instruction(contract: str = PROTOCOL) -> str:
    if contract == PROTOCOL:
        return QUERY_FORMAT_INSTRUCTION
    model_contract({"model_query_contract": contract})
    if contract == SHORT_SOURCE_CONTRACT:
        return (
            "示例：M1客户‘8–15万’，M2客服‘按2020年起上牌筛？’，M3客户‘可以，新一点的就行’。"
            "已接受一个筛法，立即输出："
            '{"catalog_query":{"operation":"search","requirement_state":"clear",'
            '"budget":{"state":"specified","mode":"range","lower":8,"upper":15,"source_ids":["M1"]},'
            '"filters":[{"field":"first_registration","op":"gte","value":"2020-01","source_ids":["M2","M3"]}],'
            '"source_ids":["M1","M2","M3"],"reference_ids":[],"exclude_ids":[],'
            '"unsupported_requirements":[],"interpretation":"按已确认条件查车"}}。'
            "若M3说‘可以，但最多10万’，保留已接受的条件，预算用upper、value=10，引用M3。"
            "若上句让客户二选一，‘可以’仍未选明，先问清。"
            "按实际sources选编号和值；reference_ids/exclude_ids填车源ID。示例字段必填，不填version/unit。"
            'name_queries可选；明确要求排序才填sort，如{"value":"price_asc","source_ids":["M3"]}，'
            "可选price_asc/price_desc/budget_distance。"
        )
    example = json.dumps(V2_QUERY_EXAMPLE, ensure_ascii=False, separators=(",", ":"))
    return (
        "首轮查车必须输出唯一完整外层对象，合法示例（值须按真实需求替换）："
        + example
        + "。catalog_query必填：" + ",".join(k for k in QUERY_REQUIRED_FIELDS if k not in {"version", "sort"})
        + "；name_queries可省略。version由程序提供，不用复述。budget金额value/lower/upper均为万元，"
          "如80000元须理解为8；不输出unit，不猜测含糊金额。"
          "sort仅在客户有明确排序偏好时填写对象，例如"
        + '{"value":"price_asc","source_ids":["原话消息ID"]}'
        + "，value只能为price_asc/price_desc/budget_distance。"
          "没有明确偏好请省略sort，程序按已确认规则排序：有明确预算优先接近budget_bounds.target，无预算价格升序。"
          "禁止用默认排序代替客户明确偏好；不支持的条件/排序保留unsupported_requirements。"
          "业务字段/显式空列表仍必填，不得照抄示例或将遗漏条件补为空。"
    )


def query_instruction(contract: str = PROTOCOL, *, understanding_only: bool = False) -> str:
    if contract != PROTOCOL and understanding_only:
        from apps.wechat_ai_customer_service.workflows.model_input_contract import UNDERSTANDING
        understanding = UNDERSTANDING.replace('"消息ID"', '"M1"') if contract == SHORT_SOURCE_CONTRACT else UNDERSTANDING
        return (understanding + "\n可用能源值：" + json.dumps(ENERGY_TYPES, ensure_ascii=False)
                + "；驱动：" + json.dumps(DRIVE_TYPES, ensure_ascii=False)
                + "；车系：" + json.dumps(SERIES_OPTIONS, ensure_ascii=False)
                + "\n" + query_format_instruction(contract))
    instruction = ALTERNATIVE_CAR_GUIDANCE + "\n" + QUERY_INSTRUCTION
    if understanding_only:
        instruction = re.sub(r"第二轮收到程序查询回执后.*?(?=\n可用能源值)", "", instruction, flags=re.S)
    if contract == PROTOCOL:
        return instruction
    # Shared semantic instructions, with only the v1 wire metadata examples removed.
    common = instruction.removesuffix("\n" + QUERY_FORMAT_INSTRUCTION)
    common = common.replace("QUERY字段说明：version为整数1；", "QUERY字段说明：")
    common = common.replace("，unit固定万元。", "；所有金额字段以万元计，固定单位由程序提供。")
    common = common.replace('"unit":"万元",', '')
    return common + "\n" + query_format_instruction(contract)


# These are the three existing sort values. Both routes read the same
# chronological instructions; they do not infer a fourth ordering policy.
_SORT_INSTRUCTION = re.compile(
    r"(?P<price_asc>便宜的?先(?:给我看|看|推荐)?|便宜(?:的)?优先|(?:价格)?从低到高|低价优先)"
    r"|(?P<price_desc>贵的?先(?:给我看|看|推荐)?|贵的?优先|(?:价格)?从高到低|高价优先)"
    r"|(?P<budget_distance>(?:最?接近|贴近)预算(?:的)?|按预算距离)"
    r"|(?P<reset>(?:取消|不用|不再|不按|不需要)(?:之前的?|原来(?:的)?)?(?:价格)?排序|排序(?:随意|不限))")


def sort_instructions(text):
    """Yield only affirmative instructions or an explicit withdrawal, in order."""
    for match in _SORT_INSTRUCTION.finditer(text):
        clause = re.split(r"[。；;，,！？!?]", text[:match.start()])[-1]
        if re.search(r"之前说|原来说|以前说|如果|假如|是否", clause):
            continue
        revoked = bool(re.search(r"(?:不要|不再|不用|别|取消|不按)(?:按|看|选|按原来)?\s*$", clause))
        yield match, match.lastgroup, revoked


def effective_customer_sort(sources, supplied, supplied_ids):
    chosen = None
    for source in sources:
        if source.get("sender") not in {"customer", "client"}:
            continue
        text = budget_statement(source["content"])["remainder"]
        instructions = list(sort_instructions(text))
        if not instructions and supplied and source["id"] in supplied_ids:
            # A cited message alone is not a sorting request. Apply the same
            # ordering-intent requirement to the first and later preferences;
            # otherwise preserve the customer's previous order or our default.
            if re.search(r"排序|优先|先看|先推荐|排前", text):
                chosen = (supplied, list(supplied_ids))
        for _, value, revoked in instructions:
            if value == "reset" or revoked:
                if value == "reset" or chosen is None or chosen[0] == value:
                    chosen = None
            else:
                chosen = (value, [source["id"]])
    return chosen


# An unambiguous request for different vehicles, not for another attribute.
def _asks_for_alternative_cars(text: str) -> bool:
    return bool(re.fullmatch(
        r"(?:那|请问)?(?:还有|有没有|有|想看|看看|换)(?:别的|其[他它]的?)(?:车源|车型|车|选择|推荐)?"
        r"(?:吗|么|呢|吧|啊)?[？?！!。]*", text.strip()
    ))


def _validate_budget_sources(query, sources, contract):
    from apps.wechat_ai_customer_service.workflows.catalog_budget import explicit_total_budget, stated_query_budget

    cited = set(query["budget"].get("source_ids", []))
    bounds = query["budget_bounds"]
    customers = [s for s in sources if s.get("sender") in ("customer", "client")]
    if contract == SHORT_SOURCE_CONTRACT and bounds:
        # Once a customer explicitly changes the amount, an earlier citation
        # expires. Unrelated follow-ups do not change the current budget.
        active = None
        cited_amounts = []
        for source in customers:
            amount = stated_query_budget(source["content"], established=active is not None)
            if amount and amount != active:
                active = amount
                cited_amounts.clear()
            if source["id"] in cited:
                cited_amount = amount or budget_statement(source["content"])["budget"]
                if cited_amount:
                    cited_amounts.append(cited_amount)
        if active:
            if not cited_amounts:
                raise CatalogQueryError("budget_source_missing_explicit_amount", fields=["budget.source_ids"])
            if not any(bounds == {k:v for k,v in value.as_dict().items() if k != "kind"}
                       for value in cited_amounts):
                raise CatalogQueryError("budget_conflicts_with_explicit_source", fields=["budget", "budget.source_ids"])
            return
    explicit_budget = None
    for source in customers:
        if source["id"] in cited and budget_statement(source["content"])["present"]:
            explicit_budget = explicit_total_budget(source["content"])
    if explicit_budget and bounds != {k:v for k,v in explicit_budget.as_dict().items() if k != "kind"}:
        raise CatalogQueryError("budget_conflicts_with_explicit_source", fields=["budget", "budget.source_ids"])


def normalize_model_query(raw: Any, sources: list[dict], *, known_ids: dict | None = None,
                          contract: str = PROTOCOL, current_ids=None) -> dict:
    """Adapt trusted wire identity once; never infer a contract from model fields."""
    if contract == PROTOCOL:
        query = normalize_query(raw, sources, known_ids=known_ids)
        _record_sent_exclusions(query, known_ids, sources, current_ids)
        return query
    model_contract({"model_query_contract": contract})
    if not isinstance(raw, dict):
        raise CatalogQueryError("invalid_query_schema", fields=["catalog_query"])
    candidate = deepcopy(raw)
    redundant = []
    if "version" in candidate:
        if type(candidate["version"]) is not int or candidate["version"] != 1:
            raise CatalogQueryError("model_contract_metadata_conflict", fields=["version"])
        redundant.append("version")
    candidate["version"] = 1
    budget = candidate.get("budget")
    if isinstance(budget, dict):
        if "unit" in budget:
            if budget["unit"] != "万元":
                raise CatalogQueryError("model_contract_metadata_conflict", fields=["budget.unit"])
            redundant.append("budget.unit")
        budget["unit"] = "万元"
    explicit = "sort" in raw
    sort_sources = []
    if explicit:
        sort = raw["sort"]
        if not isinstance(sort, dict) or set(sort) != {"value", "source_ids"}:
            raise CatalogQueryError("invalid_sort_preference", fields=["sort"])
        sort_sources = _ids(sort["source_ids"], field="sort.source_ids",
                            allowed={item["id"] for item in sources}, required=True)
        candidate["sort"] = sort["value"]
    else:
        # Validate all business fields first; never infer unlimited or a budget.
        candidate["sort"] = "price_asc"
    query = normalize_query(candidate, sources, known_ids=known_ids)
    _validate_budget_sources(query, sources, contract)
    preference = effective_customer_sort(sources, candidate["sort"] if explicit else None, sort_sources)
    explicit = preference is not None
    if explicit:
        query["sort"], sort_sources = preference
        query["source_ids"] = list(dict.fromkeys([*query["source_ids"], *sort_sources]))
    else:
        query["sort"] = "budget_distance" if query["budget_bounds"] else "price_asc"
        sort_sources = []
    _record_sent_exclusions(query, known_ids, sources, current_ids)
    query.update(model_query_contract=contract, raw_model_query=deepcopy(raw),
                 sort_origin="customer_explicit" if explicit else "program_default",
                 sort_source_ids=sort_sources, redundant_metadata=redundant)
    return query


def _record_sent_exclusions(query, known_ids, sources, current_ids):
    """Bind explicit relative requests to this conversation's settled vehicle IDs."""
    known_ids = known_ids or {}
    sent_ids = {key for key, links in known_ids.items()
                if any(isinstance(link, dict) and link.get("kind") in SENT_ALTERNATIVE_KINDS for link in links)}
    customers = [row for row in sources if row["sender"] in {"customer", "client"}]
    current = customers[-1:] if current_ids is None else [row for row in customers if row["id"] in current_ids]
    # Later messages in the same batch may withdraw an earlier choice.
    mode = None
    for row in current:
        for clause in re.split(r"[，,。；;！？!?]", row["content"]):
            words = clause.strip()
            if _asks_for_alternative_cars(words):
                mode = "others"
            elif re.search(r"(?:刚才|上次|上一|刚刚|之前|那)[^，。！？]{0,7}(?:辆|台|款)", words):
                if re.search(r"(?:还是看|看回)(?:看)?(?:刚才|上次|上一|刚刚|之前|那)", words):
                    mode = "revisit"
                elif re.search(r"不是不要|别排除|不要排除|不换", words):
                    mode = "keep"
                elif re.search(r"不要|不看|排除|换一[辆台]", words):
                    mode = "exclude_last"
    if mode == "revisit":
        # A confirmed ID can be looked up again. Never infer identity from the
        # rank of a vehicle in the old recommendation list.
        if not query["name_queries"] and not query["reference_ids"]:
            if len(sent_ids) != 1:
                raise CatalogQueryError("missing_referenced_vehicle", fields=["reference_ids"])
            key = next(iter(sent_ids))
            query["reference_ids"] = [key]
            query["id_sources"][key] = deepcopy(known_ids[key])
        if query["reference_ids"]:
            query["operation"] = "details"
            query["exclude_ids"] = [key for key in query["exclude_ids"] if key not in query["reference_ids"]]
            query["id_sources"] = {k: query["id_sources"][k] for k in query["reference_ids"] + query["exclude_ids"]}
    if mode == "keep" and set(query["exclude_ids"]) & sent_ids:
        raise CatalogQueryError("previous_vehicle_exclusion_revoked", fields=["exclude_ids"])
    if mode in {"others", "exclude_last"}:
        eligible = sent_ids if mode == "others" else {
            key for key in sent_ids if any(isinstance(link, dict) and link.get("kind") == "confirmed_native_reply" for link in known_ids[key])}
        if query["operation"] != "search" or eligible.intersection(query["reference_ids"]):
            raise CatalogQueryError("alternative_search_conflicts_with_reference", fields=["operation", "reference_ids"])
        if not eligible or (mode == "exclude_last" and len(eligible) != 1):
            query["unresolved_previous_exclusion"] = True
        else:
            selected = sorted(eligible.union(query["exclude_ids"]))
            query["exclude_ids"] = selected
            query["id_sources"].update({key: deepcopy(known_ids[key]) for key in selected})
    if sent_ids and query["operation"] == "search":
        query["previously_shown_ids"] = sorted(sent_ids)
    selected = query["exclude_ids"]
    query["alternative_search"] = bool(selected) and query["operation"] == "search" and all(
        any(isinstance(link, dict) and link.get("kind") in SENT_ALTERNATIVE_KINDS
            for link in query["id_sources"][key]) for key in selected
    )


class CatalogQueryError(ValueError):
    def __init__(self, code: str, *, fields: list[str] | None = None):
        super().__init__(code)
        # Only validator-owned paths, never customer text or rejected values.
        self.fields = list(dict.fromkeys(fields or []))[:20]


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def rejected_field_evidence(raw: Any, fields: list[str]) -> list[dict]:
    """Describe validator-selected fields without retaining arbitrary values."""
    result = []
    for field in fields[:20]:
        value, present = raw, True
        if field == "<unexpected_fields>":
            result.append({"field": field})
            continue
        for key in ([] if field == "catalog_query" else field.split(".")):
            if isinstance(value, list) and key.isdecimal() and int(key) < len(value):
                value = value[int(key)]
            elif isinstance(value, dict) and key in value:
                value = value[key]
            else:
                present = False
                break
        item = {"field": field, "present": present}
        if present:
            item.update(value_type=type(value).__name__, value_sha256=fingerprint(value))
        result.append(item)
    return result


def message_sources(evidence: dict) -> list[dict]:
    rows = [*(evidence.get("conversation", {}).get("history") or []), *(evidence.get("current_batch") or [])]
    sources = {}
    for row in rows:
        key = str(row.get("id") or row.get("message_event_id") or "")
        if key:
            sources[key] = {"id": key, "sender": row.get("sender") or row.get("sender_role", ""), "content": row.get("content", "")}
    return list(sources.values())


def catalog_source_table(evidence: dict) -> dict[str, str]:
    """Resolve batch-local numbers only for messages visible in this attempt."""
    visible = {row["id"] for row in message_sources(evidence)}
    order = evidence["catalog_source_order"]
    if len(set(order)) != len(order) or not visible.issubset(order):
        raise CatalogQueryError("catalog_source_order_invalid", fields=["source_ids"])
    return {f"M{index}": key for index, key in enumerate(order, 1) if key in visible}


def short_source_prompt(view: dict, evidence: dict) -> None:
    # view is the model-only copy. Never change the frozen evidence or customer text.
    table = catalog_source_table(evidence)
    aliases = {original: short for short, original in table.items()}
    protocol = view["catalog_protocol"]
    for row in protocol["sources"]:
        row["id"] = aliases[row["id"]]
    current = view["current_message"]
    current["message_ids"] = [aliases[key] for key in current.get("message_ids", []) if key in aliases]
    preparation = protocol.get("preparation", {})
    if "source_ids" in preparation:
        preparation["source_ids"] = [aliases[key] for key in preparation["source_ids"]]
    for links in protocol.get("known_ids", {}).values():
        for link in links:
            # Vehicle identifiers remain authoritative. A link outside the visible
            # message window provides vehicle context but is not a query citation.
            original = link.pop("source_id", None)
            if original in aliases:
                link["source_id"] = aliases[original]


def resolve_query_sources(raw, evidence):
    """Translate only message-reference fields on the model/query boundary."""
    query = deepcopy(raw)
    if not isinstance(query, dict):
        return query
    table = catalog_source_table(evidence)
    allowed = set(table)

    def resolve(node, field):
        if not isinstance(node, dict) or "source_ids" not in node:
            return
        ids = _ids(node["source_ids"], field=field, allowed=allowed)
        node["source_ids"] = [table[key] for key in ids]

    resolve(query, "source_ids")
    for key in ("budget", "sort"):
        resolve(query.get(key), key + ".source_ids")
    for key in ("filters", "name_queries"):
        if isinstance(query.get(key), list):
            for index, node in enumerate(query[key]):
                resolve(node, f"{key}.{index}.source_ids")
    return query


def prepare_catalog_need(evidence: dict) -> dict:
    result = _prepare_catalog_need(evidence)
    current = " ".join(m["content"] for m in message_sources({"current_batch": evidence.get("current_batch") or []})
                       if m["sender"] in ("customer", "client"))
    result.update(catalog_answer_goal(current, non_inventory=result["route"] == "non_inventory"))
    return result


def catalog_answer_goal(current: str, *, non_inventory: bool = False) -> dict:
    """Freeze what an answer must deliver, independently of query routing.

    A request for choices does not depend on an explicit noun (车). Count and
    recommendation requests can coexist; negated requests are not obligations.
    Unrecognized intent remains unknown, never a permission to answer counts.
    """
    summary = False
    recommendation = _asks_for_alternative_cars(current)
    choice = r"推荐|介绍|挑选|挑几|选几|看看|给我看|给我发|有哪些|有什么|哪(?:些|款|辆|台)|有没有[^，,。；;！？!?]*(?:合适|适合)"
    statistics = r"多少(?:台|辆|款)|几(?:台|辆|款)|数量|价格区间|最低价|最高价"
    for clause in re.split(r"[，,。；;！？!?]", current):
        # Limit negation to its requested action, not the whole utterance.
        clean = re.sub(r"(?:不用|不要|不必|无需|别)(?:再|给我|帮我|只)?(?:" + choice + r")", "", clause)
        recommendation |= bool(re.search(choice, clean))
        clean = re.sub(r"(?:不用|不要|不必|无需|别)(?:只)?(?:告诉我|报|说|统计)?(?:" + statistics + r")", "", clause)
        summary |= bool(re.search(statistics, clean))
    goal = "non_inventory" if non_inventory or not current.strip() else (
        "recommendation" if recommendation else "summary" if summary else "uncertain")
    return {"answer_goal": goal, "asks_summary": summary,
            "requires_recommendation": True if goal == "recommendation" else None if goal == "uncertain" else False}


def _prepare_catalog_need(evidence: dict) -> dict:
    """Conservative program-first routing, before any model call.

    Only fully consumed, unambiguous shopping statements execute directly.
    Unknown conditions/negation/references use the existing AI interpretation
    path and then the SAME normalize_model_query/execute_query functions.
    """
    protocol = evidence.get("catalog_protocol") or {}
    if model_contract(protocol) == PROTOCOL:
        return {"route": "semantic", "reason": "legacy_query_contract"}
    sources = message_sources(evidence)
    current_ids = {str(m.get("id") or m.get("message_event_id") or "") for m in evidence.get("current_batch") or []}
    customer = [m for m in sources if m["sender"] in ("customer", "client")]
    current = [m for m in customer if m["id"] in current_ids]
    if not current:
        return {"route": "semantic", "reason": "business_trigger_or_missing_customer_source"}
    social_phrase = re.compile(r"[\s，。！？!?]*(你好|您好|在吗|谢谢|好的|再见)[\s，。！？!?]*")
    current_phrases = [social_phrase.fullmatch(m["content"]) for m in current]
    if any(match and match.group(1) == "好的" for match in current_phrases):
        # Only the model can distinguish agreement to a proposal from a polite closing.
        return {"route": "semantic", "reason": "contextual_acknowledgement", "source_ids": [m["id"] for m in current]}
    if all(current_phrases):
        return {"route": "non_inventory", "reason": "plain_social_turn", "source_ids": [m["id"] for m in current]}
    budget = {"state": "not_mentioned", "source_ids": []}
    used = []
    # This grammar does not guess brands or strip adjectives. Any unconsumed
    # phrase (e.g. 纯电/年份/不要/刚才那辆) requires semantic supplementation.
    phrases = (
        "我想买", "想买", "买一台", "一台", "你们", "你这边", "请问", "那请问", "我想", "想看看", "看看",
        "有什么合适的车", "有什么车", "有哪些车", "什么车", "哪些车", "什么合适的车", "合适", "代步车", "二手车", "车",
        "总预算", "预算", "总价", "车价", "别超过", "不超过", "最多", "至多", "上限", "以内", "以下", "左右", "上下",
        "附近", "封顶", "出头", "的", "了", "吗", "呢", "呀", "啊", "我", "给", "看", "有", "买", "推荐", "先",
        "总共多少台", "多少辆", "多少台", "几辆", "几台", "价格区间", "最低价", "最高价",
    )
    filler = re.compile("|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True)))
    for message in customer:
        text = message["content"]
        if social_phrase.fullmatch(text):
            continue
        parsed = budget_statement(text)
        remainder = parsed["remainder"]
        order_spans = list(sort_instructions(remainder))
        for match, _, _ in reversed(order_spans):
            remainder = remainder[:match.start()] + " " * len(match.group()) + remainder[match.end():]
        remainder = filler.sub("", remainder)
        remainder = re.sub(r"[\s，,。；;！？!?、：:]", "", remainder)
        # Multiple monetary directives can express a correction/conflict. The
        # old parser's last-number policy alone cannot authorize this route.
        if remainder or parsed["unconsumed_comparisons"] or len(parsed["recognized_spans"]) > 1:
            return {"route": "semantic", "reason": "unresolved_conditions_or_context", "source_ids": [message["id"]]}
        if not parsed["present"] and not order_spans and not re.search(r"车|推荐|多少台|多少辆|几台|几辆|价格", text):
            return {"route": "semantic", "reason": "no_complete_catalog_request"}
        if parsed["present"]:
            value = parsed["budget"]
            if value is None:
                budget = {"state": "unlimited", "source_ids": [message["id"]]}
            elif value.kind == "floor":
                return {"route": "semantic", "reason": "budget_floor_requires_interpretation"}
            else:
                budget = {"state": "specified", "source_ids": [message["id"]],
                          "mode": {"cap": "upper", "range": "range", "around": "around"}[value.kind]}
                if value.kind == "range":
                    budget.update(lower=value.lower, upper=value.upper)
                else:
                    budget["value"] = value.target
        used.append(message["id"])
    raw = {"operation": "search", "requirement_state": "clear", "budget": budget,
           "filters": [], "name_queries": [], "reference_ids": [], "exclude_ids": [],
           "source_ids": used, "unsupported_requirements": [], "interpretation": "程序完整解析明确车辆请求"}
    preference = effective_customer_sort(sources, None, [])
    if preference:
        raw["sort"] = {"value": preference[0], "source_ids": preference[1]}
    normalized = normalize_model_query(raw, sources, contract=model_contract(protocol), known_ids=protocol.get("known_ids"),
                                       current_ids=current_ids)
    return {"route": "direct", "reason": "complete_explicit_conditions", "query": normalized, "source_ids": used}


def _ids(value: Any, *, field: str, allowed: set[str] | None = None, required: bool = False) -> list[str]:
    if not isinstance(value, list) or len(value) > 100 or any(not isinstance(v, str) or not v for v in value):
        raise CatalogQueryError("invalid_id_list", fields=[field])
    result = list(dict.fromkeys(value))
    if required and not result:
        raise CatalogQueryError("missing_message_source", fields=[field])
    if allowed is not None and not set(result) <= allowed:
        raise CatalogQueryError("message_source_not_in_frozen_conversation", fields=[field])
    return result


def _number(value: Any, *, field: str, zero: bool = False) -> float:
    if type(value) not in {int, float}:
        raise CatalogQueryError("invalid_numeric_constraint", fields=[field])
    try:
        number = float(value)
    except OverflowError as exc:
        raise CatalogQueryError("invalid_numeric_constraint", fields=[field]) from exc
    if not math.isfinite(number) or number < 0 or (number == 0 and not zero):
        raise CatalogQueryError("invalid_numeric_constraint", fields=[field])
    return number


def normalize_query(raw: Any, sources: list[dict], *, known_ids: dict | None = None) -> dict:
    keys = set(QUERY_REQUIRED_FIELDS)
    if not isinstance(raw, dict):
        raise CatalogQueryError("invalid_query_schema", fields=["catalog_query"])
    if set(raw) - {"name_queries"} != keys or type(raw.get("version")) is not int or raw["version"] != 1:
        fields = sorted(keys - set(raw))
        if set(raw) - keys - {"name_queries"}:
            fields.append("<unexpected_fields>")
        if type(raw.get("version")) is not int or raw.get("version") != 1:
            fields.append("version")
        raise CatalogQueryError("invalid_query_schema", fields=fields)
    for field, choices in (("operation", {"search", "details", "compare"}), ("requirement_state", {"clear", "uncertain"})):
        if not isinstance(raw[field], str) or raw[field] not in choices:
            raise CatalogQueryError("invalid_query_operation", fields=[field])
    allowed = {s["id"] for s in sources}
    query = deepcopy(raw)
    query["source_ids"] = _ids(raw["source_ids"], field="source_ids", allowed=allowed, required=True)
    for key in ("reference_ids", "exclude_ids"):
        query[key] = _ids(raw[key], field=key)
        if key == "reference_ids" and len(query[key]) > 20:
            raise CatalogQueryError("too_many_referenced_vehicles", fields=['reference_ids'])
    if set(query["reference_ids"]) & set(query["exclude_ids"]):
        raise CatalogQueryError("reference_exclusion_conflict", fields=['reference_ids', 'exclude_ids'])
    known_ids = known_ids or {}
    if not set(query["reference_ids"] + query["exclude_ids"]) <= set(known_ids):
        raise CatalogQueryError("vehicle_id_without_trusted_conversation_source", fields=['reference_ids', 'exclude_ids'])
    query["id_sources"] = {key: deepcopy(known_ids[key]) for key in query["reference_ids"] + query["exclude_ids"]}
    names = raw.get("name_queries", [])
    if not isinstance(names, list) or len(names) > 10:
        raise CatalogQueryError("invalid_name_queries", fields=['name_queries'])
    for index, name in enumerate(names):
        path = f"name_queries.{index}"
        if not isinstance(name, dict) or set(name) - {"knowledge_alias"} != {"text", "kind", "source_ids"}:
            raise CatalogQueryError("invalid_name_query", fields=[path])
        if not isinstance(name["kind"], str) or name["kind"] not in {"reference", "exclude"}:
            raise CatalogQueryError("invalid_name_query", fields=[f"{path}.kind"])
        if not isinstance(name["text"], str) or not 1 <= len(name["text"].strip()) <= 200:
            raise CatalogQueryError("invalid_name_query", fields=[f"{path}.text"])
        if "knowledge_alias" in name:
            alias = name["knowledge_alias"]
            if (not isinstance(alias, dict) or set(alias) != {"canonical", "source_id"} or
                    not all(isinstance(v, str) and 0 < len(v.strip()) <= 160 for v in alias.values())):
                raise CatalogQueryError("invalid_knowledge_alias", fields=[f"{path}.knowledge_alias"])
        _ids(name["source_ids"], field=f"{path}.source_ids", allowed=allowed, required=True)
    query["name_queries"] = deepcopy(names)
    if raw["operation"] in {"details", "compare"} and not (query["reference_ids"] or any(n["kind"] == "reference" for n in names)):
        raise CatalogQueryError("missing_referenced_vehicle", fields=['reference_ids', 'name_queries'])
    if not isinstance(raw["sort"], str) or raw["sort"] not in {"price_asc", "price_desc", "budget_distance"}:
        raise CatalogQueryError("unsupported_sort", fields=['sort'])
    if not isinstance(raw["interpretation"], str) or not raw["interpretation"].strip() or len(raw["interpretation"]) > 1500:
        raise CatalogQueryError("missing_need_interpretation", fields=['interpretation'])
    unsupported = raw["unsupported_requirements"]
    if not isinstance(unsupported, list) or len(unsupported) > 20 or any(not isinstance(s, str) or len(s) > 200 for s in unsupported):
        raise CatalogQueryError("invalid_unsupported_requirements", fields=['unsupported_requirements'])
    budget = deepcopy(raw["budget"])
    # An absent budget has no evidence to cite. Normalize only this empty metadata;
    # specified/unlimited/uncertain constraints still require the declared fields.
    if isinstance(budget, dict) and budget.get("state") == "not_mentioned":
        budget.setdefault("source_ids", [])
    query["budget"] = budget
    if not isinstance(budget, dict):
        raise CatalogQueryError("invalid_budget_state_or_unit", fields=["budget"])
    budget_errors = []
    if not isinstance(budget.get("state"), str) or budget["state"] not in {"specified", "unlimited", "not_mentioned", "uncertain"}:
        budget_errors.append("budget.state")
    if budget.get("unit") != "万元":
        budget_errors.append("budget.unit")
    if budget_errors:
        raise CatalogQueryError("invalid_budget_state_or_unit", fields=budget_errors)
    state = budget["state"]
    _ids(budget.get("source_ids"), field="budget.source_ids", allowed=allowed, required=state in {"specified", "unlimited"})
    expected = {"state", "unit", "source_ids"}
    bounds = None
    if state == "specified":
        mode = budget.get("mode")
        if not isinstance(mode, str):
            raise CatalogQueryError("invalid_budget_mode", fields=["budget.mode"])
        if mode == "range":
            expected |= {"mode", "lower", "upper"}
            lower, upper = _number(budget.get("lower"), field="budget.lower", zero=True), _number(budget.get("upper"), field="budget.upper")
            if lower > upper:
                raise CatalogQueryError("inverted_budget_range", fields=['budget.lower', 'budget.upper'])
            target = (lower + upper) / 2
        elif mode in {"upper", "around"}:
            expected |= {"mode", "value"}
            target = _number(budget.get("value"), field="budget.value")
            upper = catalog_budget_around_upper(target) if mode == "around" else target
            lower = max(0.0, target - (upper - target)) if mode == "around" else 0.0
        else:
            raise CatalogQueryError("invalid_budget_mode", fields=["budget.mode"])
        bounds = {"lower": lower, "upper": upper, "target": target, "unit": "万元"}
    if set(budget) != expected:
        raise CatalogQueryError("invalid_budget_fields", fields=["budget"])
    query["budget_bounds"] = bounds
    filters = raw["filters"]
    if not isinstance(filters, list) or len(filters) > 20:
        raise CatalogQueryError("invalid_filters", fields=['filters'])
    for index, f in enumerate(filters):
        path = f"filters.{index}"
        if not isinstance(f, dict) or set(f) != {"field", "op", "value", "source_ids"}:
            raise CatalogQueryError("invalid_filter_schema", fields=[path])
        _ids(f["source_ids"], field=f"{path}.source_ids", allowed=allowed, required=True)
        for key in ("field", "op"):
            if not isinstance(f[key], str):
                raise CatalogQueryError("invalid_filter_schema", fields=[f"{path}.{key}"])
        if f["field"] in TEXT_FIELDS and f["op"] in {"eq", "in"}:
            values = [f["value"]] if f["op"] == "eq" else f["value"]
            if not isinstance(values, list) or not values or len(values) > 20 or any(not isinstance(v, str) or not v.strip() or len(v) > 100 for v in values):
                raise CatalogQueryError("invalid_text_filter", fields=[f"{path}.value"])
        elif f["field"] in NUMBER_FIELDS and f["op"] in {"eq", "lte", "gte"}:
            _number(f["value"], field=f"{path}.value", zero=True)
        elif f["field"] in DATE_FIELDS and f["op"] in {"eq", "lte", "gte"}:
            if registration_month(f["value"]) is None:
                raise CatalogQueryError("invalid_registration_month", fields=[f"{path}.value"])
        else:
            raise CatalogQueryError("unsupported_filter_must_be_explicit", fields=[f"{path}.field", f"{path}.op"])
    if names and query["operation"] == "search":
        # Validate the schema and every citation first. Then remove conditions
        # attributed solely to a plain name request, before interpreting enums.
        plain_ids = _plain_model_sources(names, sources)
        query["filters"] = _ground_named_filters(query["filters"], sources, plain_ids)
        if query["budget"]["source_ids"] and set(query["budget"]["source_ids"]) <= plain_ids:
            query["budget"] = {"state": "not_mentioned", "unit": "万元", "source_ids": []}
            query["budget_bounds"] = None
            if query["sort"] == "budget_distance":
                query["sort"] = "price_asc"
    for index, f in enumerate(query["filters"]):
        if f["field"] in {"energy_type", "drive_type", "series"}:
            try:
                f["value"] = canonical_enum(f["field"], f["value"]) if f["op"] == "eq" else [canonical_enum(f["field"], v) for v in f["value"]]
            except ValueError as exc:
                raise CatalogQueryError("unsupported_vehicle_enum", fields=[f"filters.{index}.value"]) from exc
    query["request"] = deepcopy(raw)
    query["source_evidence"] = deepcopy(sources)
    return query


def normalized_name(value: str) -> str:
    # Preserve all meaningful digits/punctuation: 1.5T and 2.0T must not collapse.
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


# A trim or body style may be concatenated to the Chinese series on import.
# These are vehicle descriptors rather than a dictionary of model names.
_TRIM_START = re.compile(r"两厢|三厢|旅行版|运动版|豪华版|旗舰版|尊贵版|经典版|混动版|双擎|插电混动")
_YEAR_SUFFIX = r"((?:19|20)\d{2}|\d{2})\s*年?款"
_MODEL_YEAR = re.compile(r"(?<!\d)" + _YEAR_SUFFIX)
# A model code must be complete (A4 vs A4L), but a stated year may touch it (卡宴22款).
_SERIES_END = rf"(?:(?![a-z0-9])|(?={_YEAR_SUFFIX}))"


def _model_year(match):
    digits = match[1]
    return int(digits) if len(digits) == 4 else int(digits) + (1900 if int(digits) >= 70 else 2000)


# Exact series synonyms; arbitrary similar spellings do not establish stock.
_SERIES_SYNONYMS = (("保时捷", ("帕美", "帕纳梅拉", "帕拉梅拉", "panamera")),
                    ("保时捷", ("卡宴", "cayenne")), ("本田", ("雅阁", "accord")))


def _series_spellings(series):
    for make, aliases in _SERIES_SYNONYMS:
        if series in aliases or series in {make + alias for alias in aliases}:
            return set(aliases) | {make + alias for alias in aliases}
    return {series}


# Only discard a predicate when its entire cited message is a plain named-car
# request. Extra qualifiers, negations and references to prior conditions survive.
_NAME_REQUEST_PREFIX = re.compile(r"(?:你好|您好|请问|麻烦|你们|店里|现在|目前|库存里|我|想|要|看一下|看看|看|还有没有|有没有|还有|有|找|一台|一辆|下|[，, ])")
_NAME_REQUEST_SUFFIX = re.compile(r"(?:这款车|这款|的车|的|在售|有货|还有没有|有没有|有吗|吗|么|呢|发给我|发我|看一下|看看|[？?！!。，, ])")


def _ground_named_filters(filters, sources, plain_ids):
    """A citation for a model or color does not authorize an origin category."""
    customer_text = {s["id"]: s["content"] for s in sources if s["sender"] in {"customer", "client"}}
    kept = []
    for f in filters:
        if set(f["source_ids"]) <= plain_ids and f["field"] != "series":
            # A complete bare name/year is evidence for neither paint nor a
            # budget. Explicit modifiers are not members of plain_ids.
            continue
        cited = [customer_text[i] for i in f["source_ids"] if i in customer_text]
        values = f["value"] if f["op"] == "in" else [f["value"]]
        if f["field"] in {"exterior_color", "interior_color"} and cited:
            # Compare only explicit color units in the cited evidence. A
            # different color cannot silently replace the requested value.
            if any(m[0].rstrip("的 ").endswith("色") for text in cited for m in re.finditer(_COLOR_MODIFIER, text)):
                if any(not any(catalog_text_value(f["field"], v) in text for text in cited)
                       for v in values if catalog_text_value(f["field"], v)):
                    raise CatalogQueryError("color_conflicts_with_source", fields=["filters"])
        if f["field"] != "series":
            kept.append(f)
            continue
        supported = [v for v in values if v in SERIES_OPTIONS and any(_mentions_category(text, v) for text in cited)]
        if supported:
            kept.append({**f, "value": supported if f["op"] == "in" else supported[0]})
    return kept


def _mentions_category(text, category):
    if category == "其他":
        # “还有其他颜色吗” is not the inventory category “其他”.
        return bool(re.search(r"(?:分类|类别|车系)[为是选填：:「“\s]*其[他它]|其[他它](?:类(?:别)?|车系)", text))
    return category.removesuffix("车") in text


# A color qualifies the car without changing which model its year refers to.
_COLOR_MODIFIER = r"(?:珍珠白|米白|[黑白灰银红蓝绿黄棕金紫橙])色?的?\s*"


def _name_patterns(series, makes):
    spellings = _series_spellings(normalized_name(series))
    token = "(?:" + "|".join(map(re.escape, sorted(spellings, key=len, reverse=True))) + ")"
    if makes:
        token = "(?:" + "|".join(map(re.escape, makes)) + ")?" + token
    # Alphanumeric series must match a whole code, e.g. A4 cannot match A4L.
    token = r"(?<![a-z0-9])(?P<spoken>" + token + r")" + _SERIES_END
    # A stated color can intervene: “24款白色的帕美” still specifies a model year.
    color_modifier = rf"(?P<modifier>{_COLOR_MODIFIER})?"
    before = _MODEL_YEAR.pattern + r"\s*的?\s*" + color_modifier + token
    after = token + r"\s*[,、]?的?(?:也|还是)?(?:我?只?要|我?想看|我?想要)?(?:的是)?\s*" + _MODEL_YEAR.pattern
    patterns = [re.compile(expr, re.I) for expr in (before, after)]
    standalone = re.compile(token, re.I)
    return standalone, patterns


def _series_text(name):
    text = unicodedata.normalize("NFKC", name["text"]).strip()
    return _MODEL_YEAR.sub("", text, count=1).strip().strip("的").strip()


def _plain_model_sources(names, sources):
    plain = set()
    for name in names:
        series = _series_text(name)
        if not series:
            continue
        token, dated = _name_patterns(series, ())
        for row in sources:
            if row["id"] not in name["source_ids"] or row["sender"] not in {"customer", "client"}:
                continue
            speech = unicodedata.normalize("NFKC", row["content"])
            for pattern in (*dated, token):
                for m in pattern.finditer(speech):
                    if (not m.groupdict().get("modifier") and not _NAME_REQUEST_PREFIX.sub("", speech[:m.start()])
                            and not _NAME_REQUEST_SUFFIX.sub("", speech[m.end():])):
                        plain.add(row["id"])
    return plain


def _explicit_other_name(text, token, filters, source_id):
    """A literal availability object can contradict a reference even when the
    object is absent from this tenant's stock. Only a positive name span
    establishes a conflict; missing this form does not change a condition."""
    asked = re.fullmatch(r"(?:那|请问)?(?:还有没有|有没有|还有|有)(.+?)(?:吗|么|呢)[？?！!。]*", text.strip())
    if not asked or token.search(asked[1]):
        return False
    item = _MODEL_YEAR.sub("", asked[1])
    for f in filters:
        if f["field"] in TEXT_FIELDS and source_id in f["source_ids"]:
            for value in (f["value"] if f["op"] == "in" else [f["value"]]):
                item = item.replace(value, "")
    item = _NAME_REQUEST_SUFFIX.sub("", item)
    return bool(re.fullmatch(r"[A-Za-z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff.-]+", item)) and item not in {"现车", "库存", "车源", "现货", "在售"}


_ANY_MODEL_YEAR = re.compile(r"(?:年份|年款)(?:都)?(?:不限|都行|无所谓)|(?:不[限定挑]|各个|所有)(?:年份|年款)")
_KEEP_MODEL_YEAR = re.compile(r"(?:年款|年份)(?:照旧|不变)|(?:沿用|照|按)(?:之前|原来|上次)的?(?:年款|年份)")


def _ground_name(name, sources, makes, catalog_terms, *, named_search, sole_name, current_ids, filters):
    """Resolve the proposed series and its applicable, customer-stated model year."""
    series = _series_text(name)
    if not series:
        return name
    token, dated = _name_patterns(series, makes)
    result = dict(name)
    selecting = named_search and sole_name and name["kind"] == "reference"
    customers = [row for row in sources if row["sender"] in {"customer", "client"}]
    active_ids = set(current_ids) or {row["id"] for row in customers[-1:]}
    cited = set(name["source_ids"])
    known_years = {}
    active_years = {}
    last_stated_years = {}
    joined_digit_sources = set()
    ambiguous_target_has_year = False
    conflict_id = None
    ambiguous_id = None
    previous_sole_target = False
    for row in customers:
        text = unicodedata.normalize("NFKC", row["content"])
        mention = token.search(text)
        current = row["id"] in active_ids
        if mention:
            result["customer_name"] = mention["spoken"]
        # Only distinct inventory identities matter. Synonyms of this series
        # have already been consumed by token; vehicle ID/price is never guessed.
        remainder = token.sub(" ", text)
        others = catalog_terms.search(remainder) if catalog_terms else None
        other_subject = bool(others) or (not mention and _explicit_other_name(text, token, filters, row["id"]))
        years = {_model_year(m): row["id"] for m in _MODEL_YEAR.finditer(remainder)}
        # The split between model-code digits and year digits needs confirmation (A422款).
        if mention and mention["spoken"][-1].isdigit() and text[mention.end():mention.end() + 1].isdigit():
            joined_digit_sources.add(row["id"])
        if _ANY_MODEL_YEAR.search(text):
            active_years = {}
            last_stated_years = {}
        elif _KEEP_MODEL_YEAR.search(text) and not re.search(r"(?:不用|不要|无需|不再)(?:沿用|照|按)", text):
            active_years = last_stated_years.copy()
        elif mention and (previous_sole_target or not other_subject):
            if not previous_sole_target:
                active_years = {}
            if years:
                active_years = years
        elif other_subject:
            active_years = {}
        elif previous_sole_target and years:
            active_years = years
        if years:
            last_stated_years = years
        if selecting and current:
            if other_subject and not mention:
                conflict_id = row["id"]
                ambiguous_id = None
            elif mention:
                conflict_id = None
                ambiguous_id = row["id"] if others else None
                ambiguous_target_has_year = bool(others) and any(pattern.search(text) for pattern in dated)
        if bool(mention) != other_subject:
            previous_sole_target = bool(mention)
        if not current and row["id"] not in cited:
            continue
        # With multiple named series, the model assigns the year. Check that
        # the customer actually said it, and keep the source for semantic review.
        if not others or mention or (row["id"] in cited and current_ids and not current):
            known_years.update(years)
    if conflict_id:
        result["subject_conflict_source_id"] = conflict_id
        return result
    if ambiguous_id:
        result["subject_review_source_id"] = ambiguous_id
    proposed = _MODEL_YEAR.search(unicodedata.normalize("NFKC", name["text"]))
    chosen = _model_year(proposed) if proposed else None
    if selecting and not ambiguous_id:
        known_years = active_years
        if len(active_years) == 1:
            chosen = next(iter(active_years))
        elif active_years and chosen not in active_years:
            result["model_year_scope_uncertain"] = True
    if chosen in known_years:
        result["text"] = f"{chosen}款{series}"
        result["source_ids"] = list(dict.fromkeys([*name["source_ids"], known_years[chosen]]))
        if known_years[chosen] in joined_digit_sources:
            result["model_year_scope_uncertain"] = True
    else:
        if proposed:
            result["text"] = series
        if ((ambiguous_id and (ambiguous_target_has_year or (proposed and known_years)))
                or joined_digit_sources.intersection(known_years.values())):
            result["model_year_scope_uncertain"] = True
    return result


def _series_keys(title, brand):
    """Series at the head of a public model title, with optional make and bilingual name."""
    title = _MODEL_YEAR.sub("", unicodedata.normalize("NFKC", title).casefold(), count=1).strip()
    brand = brand.strip().casefold()
    if brand and title.startswith(brand):
        title = title[len(brand):].lstrip()
    # Keep complete model tokens (A4L, ID.4, 3系); never search arbitrary
    # substrings of a trim, registration date, engine size or sales description.
    tokens = re.match(r"([\u4e00-\u9fff]+|[a-z0-9]+(?:[.·-][a-z0-9]+)*)(?:\s*([a-z0-9]+(?:[.-][a-z0-9]+)*|系|级))?", title)
    if not tokens:
        return set()
    first, second = tokens.groups()
    keys = {first}
    base = _TRIM_START.split(first, maxsplit=1)[0]
    if len(base) >= 2:
        keys.add(base)
    if second in {"系", "级"}:
        keys = {first + second}
    elif second and re.fullmatch(r"[\u4e00-\u9fff]+", first):
        if re.fullmatch(r"[0-9]+|[a-z]+[0-9]+[a-z0-9]*", second):
            # 海豹06 and 海豹 are distinct names, as are alphanumeric model codes.
            keys = {first + second}
        elif second[0].isalpha():
            keys.add(first + second)
            if second not in {"ev", "suv", "phev", "dm-i", "plus", "pro", "max"}:
                keys.add(second)
    return {k for k in keys if len(k) >= 2 and not k.isdigit()}


def resolve_names(names: list[dict], rows: list[dict], *, search=False, alias_targets=None) -> list[dict]:
    results = []
    for name in names:
        key = normalized_name(name["text"])
        year_match = _MODEL_YEAR.search(key)
        series = _MODEL_YEAR.sub("", key, count=1)
        year = _model_year(year_match) if year_match else None
        exact, family, unknown_year = [], [], []
        canonical = (alias_targets or {}).get(key)
        spellings = _series_spellings(canonical or series)
        recognized = False
        conflict = name.get("subject_conflict_source_id")
        for row in (() if conflict else rows):
            data = row.get("data") or {}
            details = data.get("additional_details") or {}
            title = data.get("name") or ""
            labels = [title, details.get("model"), *(data.get("aliases") or [])]
            candidate = {"id": row["id"], "name": title}
            if not canonical and key and key in {normalized_name(v) for v in labels if isinstance(v, str)}:
                exact.append(candidate)
            brand = details.get("brand") or ""
            keys = _series_keys(title, brand)
            model_title = details.get("model") or ""
            if model_title and model_title != title and model_title not in {"轿车", "SUV", "MPV", "跑车", "皮卡"}:
                keys.update(_series_keys(model_title, brand))
            keys.update(normalized_name(brand) + k for k in tuple(keys) if brand)
            keys.update(normalized_name(v) for v in (data.get("aliases") or []) if isinstance(v, str))
            if not spellings.intersection(keys):
                continue
            recognized = True
            listed_years = {_model_year(m) for label in (title, model_title)
                            for m in _MODEL_YEAR.finditer(unicodedata.normalize("NFKC", label))}
            if year and len(listed_years) != 1:
                unknown_year.append(row["id"])
            elif not year or year in listed_years:
                family.append(candidate)
        # Only a positive inventory search authorizes a list. A reference
        # for comparison or exclusion still needs a unique vehicle.
        group = recognized and search and name["kind"] == "reference"
        matches = family if group else exact or family
        matches.sort(key=lambda r: str(r["id"]))
        status = "series" if group else "unique" if len(matches) == 1 else "ambiguous" if matches or conflict else "not_found"
        result = {**deepcopy(name), "normalized_text": key, "match_scope": "authorized_active_tenant_snapshot",
                  "status": status, "matched_ids": [m["id"] for m in matches], "match_count": len(matches),
                  "candidates": matches[:20], "truncated": len(matches) > 20}
        if group and year:
            result.update(model_year=year, unknown_year_ids=unknown_year)
        results.append(result)
    return results


def inventory_snapshot(runtime) -> list[dict]:
    # Storage implementation is tenant-scoped and unpaginated; never use UI list APIs.
    return [r for r in runtime.list_items("products") if isinstance(r, dict)
            and r.get("status", "active") in {"active", "approved", "published"}]


def snapshot_id(rows: list[dict]) -> str:
    return fingerprint(sorted(rows, key=lambda r: str(r.get("id") or "")))


def _selection_blockers(query: dict, names: list[dict], available_ids: set[str]) -> list[str]:
    """Locate uncertainty from validated conditions, never from interpretation prose."""
    reasons = []
    if query.get("unresolved_previous_exclusion"):
        reasons.append("unresolved_previous_exclusion")
    if query["budget"]["state"] == "uncertain":
        reasons.append("budget_uncertain")
    if any(n["status"] not in {"unique", "series"} for n in names):
        reasons.append("name_unresolved")
    if any(n.get("model_year_scope_uncertain") for n in names):
        reasons.append("model_year_scope_uncertain")
    for field in ("reference_ids", "exclude_ids"):
        if set(query[field]) - available_ids:
            reasons.append("missing_" + field)
    if query["requirement_state"] == "uncertain":
        reasons.append("uncertainty_scope_unresolved")
    if query["unsupported_requirements"]:
        reasons.append("unsupported_scope_unresolved")
    # Contradictory supported conditions cannot be interpreted as real zero stock.
    for field in sorted(TEXT_FIELDS | NUMBER_FIELDS | DATE_FIELDS):
        filters = [f for f in query["filters"] if f["field"] == field]
        if field in TEXT_FIELDS and filters:
            sets = [{catalog_text_value(field, v) for v in ([f["value"]] if f["op"] == "eq" else f["value"])} for f in filters]
            if not set.intersection(*sets):
                reasons.append("conflicting_filter:" + field)
        elif filters:
            value = lambda f: registration_month(f["value"]) if field in DATE_FIELDS else f["value"]
            lower = max((value(f) for f in filters if f["op"] in {"gte", "eq"}), default=0)
            upper = min((value(f) for f in filters if f["op"] in {"lte", "eq"}), default=math.inf)
            if lower > upper:
                reasons.append("conflicting_filter:" + field)
    return reasons


def _known_conditions_evaluable(query: dict, blockers: list[str]) -> bool:
    hard = [reason for reason in blockers if reason not in {"uncertainty_scope_unresolved", "unsupported_scope_unresolved"}]
    return not hard and (not blockers or bool(query["filters"] or query["budget_bounds"] or query["exclude_ids"]))


def _receipt_query_blockers(receipt: dict) -> list[str] | None:
    query = receipt.get("query") or {}
    if not {"requirement_state", "budget", "budget_bounds", "filters", "reference_ids", "exclude_ids", "unsupported_requirements"} <= set(query):
        return None  # Older non-query/OCR projections retain their own contract.
    known_ids = set(query["reference_ids"] + query["exclude_ids"])
    known_ids -= set(receipt.get("missing_reference_ids", []) + receipt.get("missing_exclude_ids", []))
    return _selection_blockers(query, receipt.get("name_results", []), known_ids)


def receipt_state(receipt: dict) -> str:
    """One interpretation for new and persisted receipts; unknown never means zero."""
    if receipt.get("scan_complete") is not True:
        return "unavailable"
    blockers = set(_receipt_query_blockers(receipt) or []) | set(receipt.get("clarification_reasons") or [])
    # Unsupported stock evidence is not an ambiguous customer request. Keep
    # legacy receipts conservative unless their query explicitly proves this.
    unsupported_only = (blockers == {"unsupported_scope_unresolved"}
                        and (receipt.get("query") or {}).get("requirement_state") == "clear"
                        and receipt.get("evaluation_version") == 1)
    if ((blockers and not unsupported_only) or receipt.get("missing_reference_ids")
            or receipt.get("missing_exclude_ids")
            or any(n.get("status") not in {"unique", "series"} for n in receipt.get("name_results", []))):
        return "clarification_required"
    # Older uncertain receipts skipped every row. Their numeric zero/candidates
    # cannot acquire authority merely by being loaded by a newer consumer.
    if receipt.get("requirement_uncertain") and receipt.get("evaluation_version") != 1:
        return "clarification_required"
    if receipt.get("unsupported_requirements"):
        return "partial" if unsupported_only or not receipt.get("requirement_uncertain") else "clarification_required"
    if receipt.get("unknown_field_count") or receipt.get("unknown_fields"):
        return "partial"
    if receipt.get("requirement_uncertain"):
        return "clarification_required"
    return "complete"


def receipt_view(receipt: dict) -> dict:
    """Sanitize a copy for consumers without rewriting historical evidence."""
    result = deepcopy(receipt)
    state = receipt_state(receipt)
    # Old clear queries really evaluated their supported conditions. Retain
    # those immutable facts for clarification, never their full-match license.
    query = receipt.get("query") or {}
    old_blockers = _receipt_query_blockers(receipt)
    legacy_evaluated = (receipt.get("evaluation_version") is None and receipt.get("scan_complete") is True
                        and old_blockers is not None and _known_conditions_evaluable(query, old_blockers)
                        and query["requirement_state"] == "clear" and not receipt.get("requirement_uncertain"))
    if legacy_evaluated and state == "clarification_required" and "known_conditions_evaluated" not in receipt:
        result.update(known_conditions_evaluated=True, known_condition_match_count=receipt.get("match_count"),
                      known_condition_facts=deepcopy(receipt.get("recommendations", [])),
                      known_condition_scope={"budget": deepcopy(query["budget"]), "filters": deepcopy(query.get("filters", [])),
                                             "exclude_ids": deepcopy(query.get("exclude_ids", [])), "evaluated": True,
                                             "scan_complete": True, "derived_from": "legacy_executed_query"})
        for product in result["known_condition_facts"]:
            product["selection_role"] = "known_condition_context"
    result["evaluation_state"] = state
    if state != "complete":
        result.update(match_count=None, price_min=None, price_max=None)
    if state in {"clarification_required", "unavailable"}:
        result["recommendations"] = []
        if not result.get("known_conditions_evaluated") or state == "unavailable":
            result.update(known_condition_match_count=None, known_condition_facts=[])
    return result


RECEIPT_INSTRUCTION = (
    "查询回执evaluation_state=complete才表示全部条件核实，match_count=0才是真零匹配。"
    "partial表示库存资料或筛选能力不足，不代表客户没说清；match_count=null不是0。可以介绍recommendations或known_condition_facts里的具体车型和真实价格，"
    "必须说明pending_conditions尚未核实，不得称候选满足全部条件或给全条件最低价。"
    "clarification_required表示关键条件不明确，必须用ask_clarifying_question针对原话中的实际未知点澄清，车型未认出只问品牌或全称，不说库存没查到；series按车系列候选。"
    "沿用已确认的颜色、预算和上牌范围；库存缺资料就说明待核实项。"
    "举例两台不等于仅有两台；声称总数才核对全范围。"
    "known_condition_facts是已执行条件下的有序材料，举例也沿原排序、说明未知字段，不能说已按未支持的年份筛选。"
    "reply_target点名目标按所问字段回答，仅引用所指车；未唯一定位就澄清。"
    "库存数量、上下界和实际展示台数各按所指范围；客户说的首付、月供是客户意向，不是可办方案。"
    "年份基准已确认就沿用；确实不明才问年份。"
    "scanned_count只表示读取库存行数，不是匹配数或正文展示数；已知条件数量见known_condition_match_count，"
    "不得扩大其范围。依据、版本、来源均由程序维护，无需复制来源表。"
)


def _energy_distribution(values, unresolved=0):
    """Aggregate before truncation. Unknown records cannot establish absence."""
    counts = dict.fromkeys(ENERGY_TYPES, 0)
    for value in values:
        if value in counts:
            counts[value] += 1
        else:
            unresolved += 1
    return counts, unresolved


def _common_public_uses(details):
    """Keep only affirmative public uses shared by every car of an energy type."""
    common = {}
    for item in details:
        energy = item.get("energy_type")
        if energy not in ENERGY_TYPES:
            continue
        description = item.get("customer_description") or ""
        uses = set()
        if isinstance(description, str) and not re.search(r"不|未|仅|只|除非|但|如果|需要|需核实", description):
            for clause in re.split(r"[，,。；;！!]", description):
                stated = re.fullmatch(r"(?:适合|适用于)([\u4e00-\u9fff]{2,12})", clause.strip())
                if stated:
                    uses.add(stated[1])
                    uses.add(re.sub(r"^(?:日常城市|城市|日常|家庭)(?=.{2,})", "", stated[1]))
        if energy in common:
            common[energy].intersection_update(uses)
        else:
            common[energy] = uses
    return {key: sorted(values) for key, values in common.items() if values}


def _verified_alias_targets(names, sources, formal_sources):
    targets = {}
    for name in names:
        alias = name.get("knowledge_alias")
        if not alias:
            continue
        entry = formal_sources.get(alias["source_id"]) or {}
        spoken = normalized_name(_series_text(name))
        canonical = normalized_name(alias["canonical"])
        statement = normalized_name(entry.get("content") or "")
        cited = (row for row in sources if row["id"] in name["source_ids"] and row["sender"] in {"client", "customer"})
        if (not entry.get("revision_id") or not entry.get("release_id") or not spoken or not canonical
                or spoken not in statement or canonical not in statement
                or not any(spoken in normalized_name(row["content"]) for row in cited)):
            raise CatalogQueryError("knowledge_alias_not_grounded", fields=["name_queries.knowledge_alias"])
        key = normalized_name(name["text"])
        if key in targets and targets[key] != canonical:
            raise CatalogQueryError("conflicting_knowledge_alias", fields=["name_queries.knowledge_alias"])
        targets[key] = canonical
    return targets


def execute_query(query: dict, runtime, *, scope: dict, limit: int = 8, sources=(), formal_sources=None, image_counts=None) -> dict:
    from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import catalog_product_payload
    rows = inventory_snapshot(runtime)
    bounds = query["budget_bounds"]
    if query["name_queries"]:
        makes = sorted({normalized_name(make) for row in rows
                        if isinstance(make := (row["data"].get("additional_details") or {}).get("brand"), str) and make.strip()})
        terms = {alias for _, aliases in _SERIES_SYNONYMS for alias in aliases}
        for row in rows:
            data = row["data"]
            details = data.get("additional_details") or {}
            terms.update(_series_keys(data.get("name") or "", details.get("brand") or ""))
        catalog_terms = re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, sorted(terms, key=len, reverse=True)))
                                   + ")" + _SERIES_END, re.I) if terms else None
        evidence = query.get("source_evidence") or sources
        grounded = [_ground_name(n, evidence, makes, catalog_terms, named_search=query["operation"] == "search",
                                 sole_name=len(query["name_queries"]) == 1,
                                 current_ids=scope.get("current_message_ids", ()), filters=query["filters"]) for n in query["name_queries"]]
        source_ids = dict.fromkeys([*query["source_ids"], *(i for n in grounded for i in n["source_ids"])])
        query = {**query, "name_queries": grounded, "source_ids": list(source_ids)}
    alias_targets = _verified_alias_targets(query["name_queries"], sources, formal_sources or {})
    name_results = resolve_names(query["name_queries"], rows, search=query["operation"] == "search", alias_targets=alias_targets)
    conflicting_subject = any(n.get("subject_conflict_source_id") for n in name_results)
    blockers = _selection_blockers(query, name_results, {r["id"] for r in rows})
    can_evaluate = _known_conditions_evaluable(query, blockers)
    matches, references, unknown = [], [], {}
    excluded = set(query["exclude_ids"])
    ref_ids = set(query["reference_ids"])
    named_references = [n for n in name_results if n["kind"] == "reference"]
    for match in name_results:
        if match["status"] == "unique":
            (ref_ids if match["kind"] == "reference" else excluded).update(match["matched_ids"])
        elif (len(named_references) > 1 and match["kind"] == "reference"
              and match["status"] == "series" and len(match["matched_ids"]) == 1):
            ref_ids.update(match["matched_ids"])
    # An explicit reference and exclusion of the same vehicle is contradictory.
    opposite_names = {n["normalized_text"] for n in name_results if n["kind"] == "exclude"}
    if ref_ids & excluded or any(n["kind"] == "reference" and n["normalized_text"] in opposite_names for n in name_results):
        raise CatalogQueryError("reference_exclusion_conflict", fields=['reference_ids', 'exclude_ids'])
    series_results = [n for n in name_results if n["status"] == "series"]
    selection_ids = ref_ids | {i for n in series_results for i in n["matched_ids"]}
    unknown_year_ids = {i for n in series_results for i in n.get("unknown_year_ids", [])} - selection_ids
    for row in rows:
        data = row.get("data") or {}
        payload = catalog_product_payload(row)
        count = image_counts.get(row["id"]) if image_counts else None
        if payload.get("source_type") == "chejin_backend" and type(count) is int and count >= 0:
            payload["public_details"]["image_count"] = count
        payload["version"] = fingerprint(row)
        price = data.get("price")
        price_valid = type(price) in {int, float} and math.isfinite(price) and price > 0
        if row["id"] in ref_ids and not conflicting_subject and not query.get("unresolved_previous_exclusion"):
            payload["selection_role"] = "referenced_vehicle"
            payload["within_budget"] = (bounds["lower"] <= price <= bounds["upper"]) if bounds and price_valid else None
            references.append(deepcopy(payload))
        if row["id"] in excluded or not can_evaluate:
            continue
        if series_results and row["id"] not in selection_ids and row["id"] not in unknown_year_ids:
            continue
        missing = ["model_year"] if row["id"] in unknown_year_ids else []
        fits = True
        if bounds:
            if not price_valid:
                missing.append("price")
            elif not bounds["lower"] <= price <= bounds["upper"]:
                fits = False
        for index, f in enumerate(query["filters"]):
            value = (data.get("additional_details") or {}).get(f["field"])
            if value is None or value == "":
                missing.append(f["field"])
            elif f["field"] in TEXT_FIELDS:
                options = [f["value"]] if f["op"] == "eq" else f["value"]
                actual = catalog_text_value(f["field"], value)
                if actual is None:
                    missing.append(f["field"])
                else:
                    fits &= actual in {catalog_text_value(f["field"], v) for v in options}
            elif f["field"] in DATE_FIELDS:
                actual, expected = registration_month(value), registration_month(f["value"])
                if actual is None:
                    missing.append(f["field"])
                else:
                    fits &= (actual == expected if f["op"] == "eq" else
                             actual <= expected if f["op"] == "lte" else actual >= expected)
            else:
                numeric = numeric_field(f["field"], value)
                if numeric is None:
                    missing.append(f["field"])
                else:
                    expected = Decimal(str(f["value"]))
                    fits &= (numeric == expected if f["op"] == "eq" else
                             numeric <= expected if f["op"] == "lte" else numeric >= expected)
        if missing and fits:
            unknown[row["id"]] = missing
        if fits and not missing:
            payload["selection_role"] = "budget_match" if bounds else "query_match"
            matches.append(payload)
    energy_counts, missing_energy = _energy_distribution(
        ((p.get("public_details") or {}).get("energy_type") for p in matches), len(unknown))
    stock_counts, stock_unknown = _energy_distribution(
        ((r["data"].get("additional_details") or {}).get("energy_type") for r in rows))
    energy_prices = {}
    for item in matches:
        energy = (item.get("public_details") or {}).get("energy_type")
        if energy not in ENERGY_TYPES:
            continue
        stats = energy_prices.setdefault(energy, {"min":None, "max":None, "unknown":0})
        price = item.get("price")
        if type(price) not in (float,int) or not math.isfinite(price) or price <= 0:
            stats["unknown"] += 1
        else:
            stats["min"] = min(price, stats["min"]) if stats["min"] is not None else price
            stats["max"] = max(price, stats["max"]) if stats["max"] is not None else price
    def rank(p):
        value = p.get("price")
        valid = type(value) in {int, float} and math.isfinite(value) and value > 0
        if not valid:
            return (1, 0, str(p["id"]))
        score = (-value if query["sort"] == "price_desc" else
                 abs(value - bounds["target"]) if bounds and query["sort"] == "budget_distance" else value)
        return (0, score, str(p["id"]))
    matches.sort(key=rank)
    references.sort(key=lambda p: str(p["id"]))
    prices = [r["price"] for r in matches if type(r.get("price")) in {int, float} and math.isfinite(r["price"]) and r["price"] > 0]
    receipt = {"protocol": PROTOCOL, "query_id": fingerprint({"scope": scope, "query": query}),
               "scope": deepcopy(scope), "tenant_id": str(runtime.tenant_id),
               "snapshot_id": snapshot_id(rows), "query": deepcopy(query),
               "scan_complete": True, "scanned_count": len(rows), "match_count": len(matches),
               "unknown_fields": unknown, "unknown_field_count": len(unknown),
               "unsupported_requirements": query["unsupported_requirements"],
               "missing_reference_ids": sorted(ref_ids - {r["id"] for r in references}),
               "requirement_uncertain": query["requirement_state"] == "uncertain" or any(b != "unsupported_scope_unresolved" for b in blockers), "name_results": name_results,
               "evaluation_version": 1, "clarification_reasons": blockers,
               "known_conditions_evaluated": can_evaluate,
               "known_energy_prices": energy_prices,
               "known_price_min": min(prices) if prices else None,
               "known_price_max": max(prices) if prices else None,
               "stock_energy_counts": stock_counts, "stock_energy_unknown_rows": stock_unknown,
               "stock_common_public_uses": _common_public_uses((r["data"].get("additional_details") or {}) for r in rows),
               "known_common_public_uses": _common_public_uses((p.get("public_details") or {}) for p in matches),
               "known_energy_counts": energy_counts if can_evaluate else None,
               "known_energy_unknown_rows": missing_energy if can_evaluate else None,
               "known_condition_match_count": len(matches) if can_evaluate else None,
               "known_condition_facts": [],
               "known_condition_scope": {"budget": deepcopy(query["budget"]), "filters": deepcopy(query["filters"]),
                                         "exclude_ids": sorted(excluded), "scan_complete": True, "evaluated": can_evaluate},
               "pending_conditions": {"unsupported_requirements": deepcopy(query["unsupported_requirements"]),
                                      "unknown_fields": deepcopy(unknown), "clarification_reasons": blockers},
               "missing_exclude_ids": sorted(excluded - {r["id"] for r in rows}),
               "price_unknown_count": len(matches) - len(prices),
               "price_min": min(prices) if prices else None, "price_max": max(prices) if prices else None,
               "recommendations": matches[:max(0, limit)], "references": references,
               "truncated": len(matches) > limit, "created_at": time.time()}
    repeated = set(query.get("previously_shown_ids", ())) - set(query["reference_ids"])
    if any(p["id"] in repeated for p in receipt["recommendations"]):
        receipt["previously_shown_candidates"] = [p["id"] for p in receipt["recommendations"] if p["id"] in repeated]
    if blockers and can_evaluate:
        receipt["known_condition_facts"] = receipt["recommendations"]
        for product in receipt["known_condition_facts"]:
            product["selection_role"] = "known_condition_context"
        receipt["recommendations"] = []
    return receipt_view(receipt)


def receipt_products(receipt: dict) -> list[dict]:
    """Project allowed vehicle materials once, including persisted receipts."""
    view = receipt_view(receipt)
    items = [*view.get("recommendations", []), *view.get("known_condition_facts", [])]
    known = {p["id"] for p in items}
    items.extend(p for p in view.get("references", []) if p["id"] not in known)
    return items


def _legacy_alternative_turn(words):
    """Read old settled actions which predate the persisted exclusion list."""
    if _asks_for_alternative_cars(words):
        return True
    for clause in re.split(r"[，,。；;！？!?]", words):
        clause = re.sub(r"(?:别的|其[他它]的?)(?:外观颜色|内饰颜色|颜色|配置|照片|图片|细节)", "", clause)
        if not re.search(r"别的|其他|其它|另(?:外|有)|同类|替代|备选", clause):
            continue
        if re.search(r"(?:不用|不必|无需|不要|别|不想|不看)(?:再|给我|帮我)?(?:推荐|介绍|看|考虑|其他|另外)", clause):
            continue
        if re.search(r"推荐|介绍|看看|还有|有没有|有哪些|挑|找|换|给我", clause):
            return True
    return False


def reply_target(receipt, evidence):
    """Describe the requested object, not the implementation of its stock lookup."""
    query = receipt["query"]
    ids = set(receipt.get("scope", {}).get("current_message_ids", []))
    current = [m for m in message_sources(evidence) if m["id"] in ids and m["sender"] in ("customer", "client")]
    words = " ".join(m["content"] for m in current)
    names = [n for n in receipt.get("name_results", []) if n["kind"] == "reference"]
    named = [n for n in names if any(m["id"] in n["source_ids"] and normalized_name(n["text"]) in normalized_name(m["content"]) for m in current)]
    # A named car can occur in a comparison or in a request for alternatives.
    # Such mentions alone do not turn a list into an exclusive price request.
    alternatives = bool(query.get("exclude_ids") and query.get("reference_ids"))
    direct = query.get("operation") in {"details", "compare"} or bool(names and receipt.get("references"))
    if not direct or any(n["status"] == "series" for n in names):
        return {"kind": "list", "source_ids": [m["id"] for m in current]}
    requested = named or names
    if not named and names and not query.get("reference_ids"):
        return {"kind":"unresolved_reference", "source_ids":[m["id"] for m in current], "vehicle_ids":[]}
    resolved = all(n["status"] == "unique" for n in requested)
    target_ids = sorted({key for n in requested for key in n["matched_ids"]} or set(query["reference_ids"]))
    if not resolved or not target_ids or not set(target_ids) <= {p["id"] for p in receipt["references"]}:
        return {"kind":"unresolved_reference", "source_ids":[m["id"] for m in current], "vehicle_ids":[]}
    return {"kind":"reference_and_list" if alternatives else "named_reference", "source_ids":[m["id"] for m in current], "vehicle_ids":target_ids,
            "asks_price": bool(re.search(r"价格|报价|售价|多少钱|几万", words))}


def attach_receipt(evidence: dict, receipt: dict) -> None:
    receipt = receipt_view(receipt)
    preparation = (evidence.get("catalog_protocol") or {}).get("preparation")
    if preparation and receipt.get("query"):
        receipt["reply_target"] = reply_target(receipt, evidence)
    evidence["catalog_protocol"] = {"protocol": PROTOCOL, "phase": "queried", "receipt": receipt,
                                    "model_query_contract": model_contract(evidence.get("catalog_protocol") or {})}
    if preparation is not None:
        evidence["catalog_protocol"]["preparation"] = deepcopy(preparation)
    items = receipt_products(receipt)
    knowledge = evidence["knowledge"]
    knowledge["product_master"] = {"items": items, "catalog_selection": receipt,
                                   "authority_level": "product_master", "can_authorize_product_facts": True}
    knowledge["evidence"]["products"] = items
    knowledge["evidence"]["catalog_candidates"] = items
    evidence.setdefault("audit_summary", {})["catalog_selection"] = receipt
    # Preserve formal IDs, replace only product IDs through the existing collector.
    from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import collect_evidence_ids
    evidence["evidence_ids"] = collect_evidence_ids(knowledge)


def prepare_catalog_round(*, evidence: dict, settings: dict, brain_input: dict, runtime_factory, image_counts=None) -> dict:
    """Prepare a direct receipt or record why the existing AI path is needed."""
    preparation = prepare_catalog_need(evidence)
    if (model_contract(evidence["catalog_protocol"]) == SHORT_SOURCE_CONTRACT
            and preparation["route"] == "semantic"
            and preparation["reason"] != "business_trigger_or_missing_customer_source"):
        preparation["check_requested_action"] = True
    evidence["catalog_protocol"]["preparation"] = deepcopy(preparation)
    if preparation["route"] != "direct":
        return preparation
    runtime = runtime_factory()
    scope = {"conversation_id": brain_input["target"]["conversation_id"],
             "current_message_ids": brain_input["current_message"]["message_ids"]}
    receipt = execute_query(preparation["query"], runtime, scope=scope, sources=message_sources(evidence), image_counts=image_counts,
                            limit=min(20, max(1, int(settings.get("max_catalog_candidates") or 8))))
    attach_receipt(evidence, receipt)
    return preparation


def model_receipt_view(receipt: dict) -> dict:
    """A model needs query semantics and evidence, not wire version labels."""
    result = deepcopy(receipt)
    result.pop("protocol", None)
    result.pop("model_query_contract", None)
    # Prior receipts can carry internal metadata from the retired wording gate.
    for name in result.get("name_results", []):
        name.pop("other_customer_series", None)
    if isinstance(result.get("query"), dict):
        result["query"].pop("model_query_contract", None)
    return result


def model_protocol_view(protocol: dict) -> dict:
    """Hide wire identifiers only; retain all conditions and source references."""
    result = deepcopy(protocol)
    result.pop("protocol", None)
    result.pop("model_query_contract", None)
    receipt = result.get("receipt")
    if isinstance(receipt, dict):
        result["receipt"] = model_receipt_view(receipt)
    return result


def prompt_protocol(evidence: dict, *, for_review: bool = False) -> dict | None:
    protocol = evidence.get("catalog_protocol")
    if not protocol:
        return None
    result = model_protocol_view(protocol)
    if evidence.get("required_catalog_action"):
        result["required_action"] = evidence["required_catalog_action"]
    receipt = result.get("receipt")
    # Keep all original message sources once, including uncited history.
    # The reviewer must still see requirements omitted by an understanding call.
    result["sources"] = message_sources(evidence)
    if receipt:
        receipt = result["receipt"] = model_receipt_view(receipt_view(receipt))
        if any(n.get("subject_conflict_source_id") for n in receipt.get("name_results", [])):
            receipt["clarification_instruction"] = "只核对想看的车型，可提及新旧车名。审核按实际含义区分确认与推销，不能推荐或报价。"
        elif any(n.get("subject_review_source_id") for n in receipt.get("name_results", [])):
            receipt["clarification_instruction"] = "同句点名多款车。按客户原话核对本轮要看的对象，查询选错或指向不清就只确认，不用候选车报价。"
        # Prompt-only projection: original receipts/snapshots retain the full audit.
        for key in ("created_at", "scope", "tenant_id", "snapshot_id", "evaluation_version"):
            receipt.pop(key, None)
        query = receipt.get("query") or {}
        # `request` repeats the accepted query. The raw model proposal is useful
        # to the existing reviewer, but not to the writer after normalization.
        query.pop("request", None)
        query.pop("previously_shown_ids", None)
        query.pop("redundant_metadata", None)
        query.pop("version", None)
        if not for_review:
            query.pop("raw_model_query", None)
        for match in receipt.get("name_results", []):
            match["matched_ids"] = match["matched_ids"][:20]
        for key in ("recommendations", "references", "known_condition_facts"):
            if key in receipt:
                receipt[key] = [p["id"] for p in receipt[key]]
    return result


def _has_ungrounded_vehicle_price(body):
    """A conflict receipt has no authority for a vehicle price."""
    for number in factual_number_spans(body):
        role = amount_role(body, number["start"])
        if role == "车价" or (number["unit"] == "万元" and role != "预算"):
            return True
    return False


def needs_action_review(protocol, plan):
    return (protocol.get("phase") == "not_queried"
            and (protocol.get("preparation") or {}).get("check_requested_action") is True
            and plan.get("recommended_action") == "send_reply")


def catalog_action_pending(evidence):
    protocol = evidence.get("catalog_protocol") or {}
    if evidence.get("required_catalog_action") not in ("catalog_query", "quote_public_price"):
        return False
    receipt = protocol.get("receipt") or {}
    return not (protocol.get("phase") == "queried" and receipt.get("query_id") and receipt.get("scan_complete"))


def query_plan_errors(plan: dict, evidence: dict) -> list[str]:
    protocol = evidence.get("catalog_protocol")
    if not protocol:
        return []  # OCR compatibility retains its existing contract.
    if catalog_action_pending(evidence):
        return ["required_catalog_query_missing"]
    if any(k in plan for k in ("catalog_query", "catalog_receipt")):
        return ["catalog_intermediate_or_forged_receipt_not_sendable"]
    receipt = receipt_view(protocol.get("receipt") or {})
    if any(n.get("subject_conflict_source_id") for n in receipt.get("name_results", [])):
        body = unicodedata.normalize("NFKC", "。".join(plan.get("reply_segments") or []))
        product_ids = (plan.get("evidence_used") or {}).get("product_ids")
        vehicle_facts = any(f.get("source_level") == "product_master" for f in plan.get("facts_claimed", []))
        if (plan.get("answer_mode") != "ask_clarifying_question" or product_ids or vehicle_facts
                or _has_ungrounded_vehicle_price(body)):
            return ["conflicting_vehicle_requires_clarification"]
    if receipt.get("query", {}).get("alternative_search"):
        from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import excluded_offer_error
        issue = excluded_offer_error(plan.get("reply_segments") or [], receipt)
        if issue:
            return [issue]
    # Real product facts still pass the existing fact/ID validator as well.
    products = (plan.get("evidence_used") or {}).get("product_ids") or []
    facts = [f for f in plan.get("facts_claimed", []) if f.get("source_level") == "product_master"]
    if (products or facts) and not receipt.get("scan_complete"):
        return ["current_inventory_not_queried"]
    errors = []
    for fact in plan.get("facts_claimed", []):
        if fact.get("source_level") == "catalog_query" or fact.get("fact_type") in AGGREGATES:
            field = AGGREGATES.get(fact.get("fact_type"))
            energy = fact.get("scope_energy") or []
            expected = scoped_aggregate_value(receipt,field,energy) if energy or field == 'stock_count' else receipt.get(field)
            if (not field or fact.get("source_level") != "catalog_query"
                    or (not energy and not aggregate_fact_ready(receipt, field))
                    or fact.get("source_id") != receipt.get("query_id") or expected is None
                    or (field in {"price_min", "price_max"} and receipt.get("price_unknown_count"))):
                errors.append("invalid_catalog_aggregate_source")
                continue
            try:
                value = Decimal(str(fact.get("value")))
                if not value.is_finite() or value != Decimal(str(expected)):
                    errors.append("catalog_aggregate_value_mismatch")
            except (InvalidOperation, ValueError):
                errors.append("invalid_catalog_aggregate_value")
    return errors


AGGREGATES = {"catalog_match_count": "match_count", "catalog_price_min": "price_min", "catalog_price_max": "price_max",
              "catalog_scanned_count": "scanned_count", "catalog_stock_count": "stock_count", "catalog_known_condition_count": "known_condition_match_count",
              "catalog_known_price_min":"known_price_min", "catalog_known_price_max":"known_price_max"}


def scoped_aggregate_value(receipt, field, energy):
    """Look up a witnessed metric in the full evaluated scope, never the displayed page."""
    if field == "stock_count":
        if not receipt.get("scan_complete") or not isinstance(energy, (list,tuple)):
            return None
        if not energy:
            return receipt.get("scanned_count")
        if receipt.get("stock_energy_unknown_rows") != 0 or not all(isinstance(k, str) and k in ENERGY_TYPES for k in energy):
            return None
        counts = receipt.get("stock_energy_counts") or {}
        return sum(counts[k] for k in set(energy)) if set(energy) <= set(counts) else None
    if not receipt.get("known_conditions_evaluated") or receipt.get("unknown_field_count"):
        return None
    if not energy:
        return receipt.get(field) if aggregate_fact_ready(receipt, field) else None
    if not isinstance(energy, (list,tuple)) or not all(isinstance(k,str) for k in energy):
        return None
    kinds = set(energy)
    if not kinds <= set(ENERGY_TYPES) or receipt.get("known_energy_unknown_rows") != 0:
        return None
    counts = receipt.get("known_energy_counts") or {}
    if field == "known_condition_match_count":
        return sum(counts.get(k, 0) for k in kinds)
    ranges = [v for k,v in (receipt.get("known_energy_prices") or {}).items() if k in kinds]
    if not ranges or any(v["unknown"] for v in ranges):
        return None
    if field == "known_price_min":
        return min(v["min"] for v in ranges)
    if field == "known_price_max":
        return max(v["max"] for v in ranges)
    return None


def aggregate_ready(receipt):
    return receipt_state(receipt) == "complete"


def aggregate_fact_ready(receipt, field):
    if field in {"scanned_count", "stock_count"}:
        return receipt.get("scan_complete") is True
    if field in {"known_condition_match_count", "known_price_min", "known_price_max"}:
        view = receipt_view(receipt)
        return bool(view.get("scan_complete") is True and view.get("known_conditions_evaluated")
                    and not view.get("unknown_field_count") and view.get(field) is not None
                    and (field == "known_condition_match_count" or not view.get("price_unknown_count")))
    return aggregate_ready(receipt)


def _source_statement_texts(content):
    return [part.strip() for part in re.findall(r".+?(?:[。！？!?；;\n]+|$)", content, re.S) if part.strip()]


def standard_source_refs(mapping):
    """Only complete, contiguous published answers are controlled policy text."""
    statements = list(mapping["statements"].items())
    texts = [row["text"].strip() for _, row in statements]
    refs = {}
    for key, source in mapping["knowledge"].items():
        if not source.get("release_id") or not source.get("revision_id"):
            continue
        parts = _source_statement_texts(source["content"])
        for start in range(len(texts)):
            if parts and texts[start:start + len(parts)] == parts:
                for sid, _ in statements[start:start + len(parts)]:
                    refs.setdefault(sid, []).append(key)
    return refs


def _bind_clearance(evidence, plan, kind, *, method, reason, refs, validated=None):
    from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import join_reply_segments
    from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import reply_authority_snapshot
    proof = {"reply": fingerprint(join_reply_segments(plan["reply_segments"]).strip()),
             "protocol": fingerprint(evidence["catalog_protocol"]), "kind": kind}
    if (evidence.get("catalog_protocol") or {}).get("preparation"):
        proof.update(version=3, method=method, reason=reason, source_refs=deepcopy(refs),
                     authority=fingerprint(reply_authority_snapshot(evidence)),
                     plan=fingerprint(plan), policy_map=fingerprint(evidence["policy_reference_map"]),
                     segment_vehicle_ids=deepcopy(validated["segment_vehicle_ids"]))
        proof['fact_findings'] = {k: deepcopy(validated[k]) for k in
            ('decision', 'semantic_findings', 'confirmed_conflicts', 'occurrences')}
        proof["segment_binding"] = fingerprint([proof["plan"],proof["reply"],proof["protocol"],proof["segment_vehicle_ids"]])
        if method == "semantic":
            history = evidence.get("review_history") or []
            proof["review_request_sha256"] = fingerprint(history[-1]["request"]) if history else None
    evidence["_catalog_clearance"] = proof


def _content_rejection(errors):
    return {"ok": False, "enforced": True, "invoked": False, "status": "program_checked",
            "verdict": "repair", "reason": errors[0], "errors": list(dict.fromkeys(errors))}


def prepared_hard_errors(evidence, plan, findings, mapping):
    """The same structural, explicit-fact and commitment boundary at both stages."""
    from apps.wechat_ai_customer_service.workflows.llm_reply_guard import has_unqualified_commitment
    refs = standard_source_refs(mapping)
    remaining = " ".join(row["text"] for sid, row in mapping["statements"].items() if sid not in refs)
    errors = query_plan_errors(plan, evidence) + findings["hard_errors"]
    if has_unqualified_commitment(remaining):
        errors.append("unsafe_commitment_without_caution")
    return list(dict.fromkeys(errors))


def _has_business_fact_explanation(text: str) -> bool:
    """Positive routing hints, never a verdict that a statement is incorrect.

    Inspect the remaining reply, not retrieved source availability or author
    labels. Topic mentions alone (including acknowledgements) are insufficient.
    Exact published answers are removed by the caller.
    """
    location = r"(?:位于|坐落于|(?:门店|本店|店铺|我们)(?:的)?(?:地址|位置)?(?:是|为|在))\s*(?!哪|何|什么|这里|那里)[^，,。！？!?；;\n]{1,60}(?:楼|层|大厦|广场|路|街|号|室)"
    terms = r"(?:报价|价格|费用|服务费|保险费|保费|收费)[^，,。！？!?；;\n]{0,16}(?:包含|包括|含|另计|另收|已确定|由.{1,12}承担)"
    return bool(re.search(location, text) or re.search(terms, text))


def prepared_review_route(evidence, plan, *, review_relevance=False):
    """Return a content decision, or the concrete dependency needing a reviewer."""
    from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import prepare_policy_reference_map, is_appointment_schedule_question
    from apps.wechat_ai_customer_service.workflows.llm_reply_guard import extract_current_message_text, commitment_review_hints
    from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import validate_reply_public_facts, validate_reviewed_reply_facts, derive_reviewed_fact_fields
    from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import validate_brain_plan, validate_policy_refs

    mapping = prepare_policy_reference_map(plan, evidence)
    refs = standard_source_refs(mapping)
    preliminary = validate_reply_public_facts(plan, evidence)
    remaining = " ".join(row["text"] for sid, row in mapping["statements"].items() if sid not in refs)
    errors = prepared_hard_errors(evidence, plan, preliminary, mapping)
    if errors:
        return _content_rejection(errors)
    protocol = evidence["catalog_protocol"]
    # A completed read with priced matches can still be followed by an empty
    # promise. Let the reviewer distinguish a real clarification from a missed quote.
    receipt = protocol.get("receipt") or {}
    checking_result = (protocol.get("preparation", {}).get("check_requested_action")
                       and plan.get("recommended_action") == "send_reply" and receipt.get("scan_complete"))
    products = (evidence.get("knowledge", {}).get("product_master") or {}).get("items", [])
    priced_ids = {p["id"] for p in products if p.get("price") is not None}
    quoted_ids = {f["source_id"] for f in preliminary["facts_claimed"] if f["fact_type"] == "price"}
    expected_price = evidence.get("required_catalog_action") == "quote_public_price"
    # Report a missing price mechanically only for a resolved target. Unknown
    # prices, competing matches and unavailable cars need an honest explanation.
    target_ids = set((receipt.get("reply_target") or {}).get("vehicle_ids") or [])
    if not target_ids:
        names = receipt.get("name_results") or []
        if len(names) == 1 and names[0].get("match_count") == 1 and not receipt.get("clarification_reasons"):
            target_ids.update(names[0].get("matched_ids") or [])
    mentions_amount = any(o.get("unit") == "万元" for o in preliminary["occurrences"])
    if (checking_result and expected_price and (target_ids & priced_ids) - quoted_ids
            and (quoted_ids or not mentions_amount)):
        return _content_rejection(["required_public_price_missing"])
    cites_result = any(f["source_level"] in ("product_master", "catalog_query")
                       for f in preliminary["facts_claimed"])
    result_needs_review = checking_result and (
        (expected_price and not quoted_ids) or (priced_ids and not cites_result and not mentions_amount))
    if needs_action_review(protocol, plan) or result_needs_review:
        return {"needs_semantic_review": True, "reason": "requested_action_unverified"}
    if review_relevance:
        return {"needs_semantic_review": True, "reason": "current_turn_relevance"}
    commitment_hints = commitment_review_hints(extract_current_message_text(evidence), "\n".join(plan["reply_segments"]))
    if commitment_hints:
        # A lexical match cannot distinguish a promise from its negation.
        # Use the existing one review, including when the phrase matches a
        # published source; source text alone is not an appointment/price lock.
        return {"needs_semantic_review": True, "reason": "commitment_semantics_pending",
                "findings": commitment_hints}
    receipt = (evidence.get("catalog_protocol") or {}).get("receipt") or {}
    names = [n for n in receipt.get("name_results", []) if n["kind"] == "reference"]
    preparation = (evidence.get("catalog_protocol") or {}).get("preparation") or {}
    if (receipt.get("previously_shown_candidates")
            or any(n.get("subject_review_source_id") or n.get("subject_conflict_source_id")
                   or n.get("year_evidence_requires_review") for n in names)
            or (names and (len(names) > 1 or receipt.get("query", {}).get("operation") == "compare"
                           or preparation.get("requires_recommendation")))):
        return {"needs_semantic_review": True, "reason": "catalog_subject_requires_review"}
    if "name_unresolved" in (receipt.get("clarification_reasons") or []):
        # A model nickname which the catalog cannot resolve establishes no
        # absence. Let the existing reviewer distinguish clarification from
        # an unsupported stock claim, including paraphrases.
        return {"needs_semantic_review": True, "reason": "catalog_name_unresolved"}
    if preliminary["semantic_findings"]:
        return {"needs_semantic_review": True, "reason": "public_fact_semantics_pending",
                "findings": preliminary["semantic_findings"]}
    formal = validate_policy_refs(refs, segments=plan["reply_segments"], mapping=mapping,
                                  customer_statements=preliminary["customer_statements"])
    covered = {(n["segment_index"], n["start"], n["end"]) for n in formal["covered_numbers"]}
    policy_amount = any(o.get("pending_policy_review") and (o["segment_index"], o["start"], o["end"]) not in covered
                        for o in preliminary["occurrences"])
    question = extract_current_message_text(evidence)
    appointment_terms_in_reply = is_appointment_schedule_question(remaining) and (
        bool(re.search(r"提前|预约|排期|直接过去|门店确认|无需确认|保证|随时", remaining)))
    if (formal["errors"] or policy_amount or appointment_terms_in_reply
            or _has_business_fact_explanation(remaining)
            or (not refs and is_appointment_schedule_question(question))):
        return {"needs_semantic_review": True, "reason": "free_policy_explanation"}
    validated = validate_reviewed_reply_facts(plan, evidence, refs=refs, mapping=mapping)
    if validated["hard_errors"]:
        return _content_rejection(validated["hard_errors"])
    if validated["semantic_findings"]:
        return {"needs_semantic_review": True, "reason": "public_fact_semantics_pending",
                "findings": validated["semantic_findings"]}
    derive_reviewed_fact_fields(plan, validated)
    check = validate_brain_plan(plan, require_fact_claims=False)
    if not check["ok"]:
        return {"ok": False, "enforced": True, "invoked": False, "status": "program_checked",
                "verdict": "repair", "reason": "invalid_final_plan", "errors": check["errors"]}
    reason = "published_standard_answer" if refs else "routine_reply_checked"
    _bind_clearance(evidence, plan, "program_checked", method="program", reason=reason, refs=refs, validated=validated)
    return {"ok": True, "enforced": True, "invoked": False, "status": "program_checked",
            "reason": reason, "errors": []}


def record_semantic_clearance(evidence, plan, raw_review, review):
    """Semantic classification + mechanical authority; never accept model-issued proof."""
    evidence.pop("_catalog_clearance", None)
    kind = raw_review.get("catalog_claim_kind")
    errors = query_plan_errors(plan, evidence)
    receipt = (evidence.get("catalog_protocol") or {}).get("receipt") or {}
    prepared = bool((evidence.get("catalog_protocol") or {}).get("preparation"))
    validated = None
    from apps.wechat_ai_customer_service.workflows.customer_service_quality_reviewer import quality_reviewer_has_valid_pass, quality_reviewer_contract_is_complete
    valid_pass = quality_reviewer_has_valid_pass(raw_review)
    if review.get("ok") and not quality_reviewer_contract_is_complete(raw_review):
        return {**review, "ok": False, "status": "error", "verdict": "block", "error_kind": "protocol",
                "errors": ["semantic_reviewer_invalid_response"], "enforced": True,
                "reason": "semantic_reviewer_invalid_response", "soft_pass_low_risk": False}
    history = evidence.get("review_history") or []
    if history and history[-1]["request"].get("check_requested_action"):
        action = raw_review.get("required_action")
        if action in ("catalog_query", "quote_public_price") and review.get("verdict") in {"pass", "repair"}:
            if evidence.get("required_catalog_action") != "quote_public_price":
                evidence["required_catalog_action"] = action
            errors.append("required_catalog_query_missing" if catalog_action_pending(evidence)
                          else "required_catalog_result_missing_from_reply")
        elif action not in ("reply", "catalog_query", "quote_public_price"):
            return {**review, "ok": False, "status": "error", "verdict": "block", "error_kind": "protocol",
                    "errors": ["review_requested_action_missing"], "enforced": True, "unavailable": True,
                    "reason": "review_requested_action_missing", "soft_pass_low_risk": False}
    if prepared:
        if review.get("customer_visible_risk") == "high":
            errors.append("semantic_reviewer_high_risk")
        from apps.wechat_ai_customer_service.workflows.vehicle_public_facts import validate_reviewed_reply_facts, derive_reviewed_fact_fields
        from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import prepare_policy_reference_map
        mapping = prepare_policy_reference_map(plan, evidence)
        # Citations are program-owned audit data, never an LLM output gate.
        # Retain only exact published-text matches; do not invent a source for
        # paraphrases. The full frozen knowledge remains bound to the review.
        refs = standard_source_refs(mapping)
        validated = validate_reviewed_reply_facts(plan, evidence, refs=refs, mapping=mapping,
            semantic_approved=bool(review.get("ok") and valid_pass))
        errors.extend(prepared_hard_errors(evidence, plan, validated, mapping))
        errors.extend(validated["errors"])
        # Classification is program-owned audit metadata, not a second vote
        # on a valid review. Mixed recommendations/summary/finance can overlap.
        kind = ("vehicle_facts" if validated["product_ids"] else
                "query_summary" if receipt.get("scan_complete") else "non_inventory")
    if kind not in {"non_inventory", "vehicle_facts", "query_summary", "uncertain"} or kind == "uncertain":
        errors.append("catalog_claim_classification_required")
    if kind in {"vehicle_facts", "query_summary"} and not receipt.get("scan_complete"):
        errors.append("current_inventory_not_queried")
    if kind == "query_summary" and not prepared:
        aggregates = [f for f in (validated["facts_claimed"] if validated else plan.get("facts_claimed", [])) if f.get("fact_type") in AGGREGATES]
        if not aggregates or any(not aggregate_fact_ready(receipt, AGGREGATES[f["fact_type"]]) for f in aggregates):
            errors.append("catalog_summary_requires_complete_scoped_facts")
    if kind == "vehicle_facts" and not prepared and not any(f.get("source_level") == "product_master" for f in (validated["facts_claimed"] if validated else plan.get("facts_claimed", []))):
        errors.append("catalog_vehicle_facts_must_be_declared")
    if errors:
        return {**review, "ok": False, "verdict": "repair", "enforced": True,
                "errors": list(dict.fromkeys([*(review.get("errors") or []), *errors])), "soft_pass_low_risk": False}
    if review.get("ok") and valid_pass:
        if prepared:
            plan.pop("policy_refs", None)  # Retired model output is not authority.
            derive_reviewed_fact_fields(plan, validated)
            from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import validate_brain_plan
            # The reviewed body is bound to the complete frozen authority.
            # Do not fabricate numeric ownership or require the author to fill
            # declarations the program could not mechanically derive.
            final_validation = validate_brain_plan(plan, require_fact_claims=False)
            if not final_validation["ok"]:
                return {**review, "ok": False, "verdict": "repair", "enforced": True,
                        "errors": final_validation["errors"], "soft_pass_low_risk": False}
        _bind_clearance(evidence, plan, kind, method="semantic", reason="required_semantic_review",
                        refs=refs if prepared else None, validated=validated)
    return review


def clearance_kind(reply, evidence):
    proof = evidence.get("_catalog_clearance") or {}
    if (evidence.get("catalog_protocol") or {}).get("preparation"):
        from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import reply_authority_snapshot
        try:
            if proof.get("authority") != fingerprint(reply_authority_snapshot(evidence)):
                return None
        except ValueError:
            return None
    if (proof.get("reply") == fingerprint(reply.strip())
            and proof.get("protocol") == fingerprint(evidence.get("catalog_protocol"))):
        return proof.get("kind")
    return None


def prepared_binding_matches(reply, plan, evidence):
    """Identity check only: the consumer does not interpret the text again."""
    from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import join_reply_segments
    proof = evidence.get("_catalog_clearance") or {}
    return bool(isinstance(plan, dict) and clearance_kind(reply, evidence)
                and proof.get("plan") == fingerprint(plan)
                and proof.get("policy_map") == fingerprint(evidence.get("policy_reference_map"))
                and reply.strip() == join_reply_segments(plan.get("reply_segments") or []).strip())


def _semantic_review_matches(proof, reviews, reply, plan, mapping):
    """Share the original review binding across live and persisted consumers."""
    if not isinstance(reviews, list) or not reviews or not isinstance(reviews[-1], dict):
        return False
    reviewed = reviews[-1]
    raw = reviewed.get("raw_result") or {}
    request = reviewed.get("request") or {}
    if not isinstance(raw, dict) or not isinstance(request, dict):
        return False
    matched = (proof.get("kind") in {"non_inventory", "vehicle_facts", "query_summary"}
               and raw.get("verdict") == "pass" and raw.get("status", "ok") == "ok"
               and reviewed.get("authority_sha256") == proof.get("authority")
               and request.get("draft_reply") == reply and request.get("policy_reference_map") == mapping)
    if request.get("check_requested_action") and raw.get("required_action") != "reply":
        return False
    if proof.get("version") == 2:
        # Persisted approvals keep the exact old citation binding.
        return (matched and raw.get("catalog_claim_kind") == proof.get("kind")
                and raw.get("policy_refs") == proof.get("source_refs") == plan.get("policy_refs"))
    from apps.wechat_ai_customer_service.workflows.customer_service_quality_reviewer import quality_reviewer_has_valid_pass
    return (matched and proof.get("version") == 3 and quality_reviewer_has_valid_pass(raw)
            and proof.get("source_refs") == standard_source_refs(mapping)
            and proof.get("review_request_sha256") == fingerprint(request)
            and "policy_refs" not in plan)


def prepared_semantic_approval_matches(reply, plan, evidence):
    """Only a current, program-bound v3 review can resolve semantic hints.

    No model flag or a routine program check supplies this authority. Historical
    v2 decisions keep their original recorded Guard result.
    """
    proof = evidence.get("_catalog_clearance") or {}
    return bool(proof.get("version") == 3 and proof.get("method") == "semantic"
                and prepared_binding_matches(reply, plan, evidence)
                and _semantic_review_matches(proof, evidence.get("review_history"), reply, plan,
                                             evidence.get("policy_reference_map") or {}))


def serialized_clearance_valid(result: dict, *, require_current=False) -> bool:
    """Recheck the existing approval across the Provider JSON boundary."""
    protocol = result.get("catalog_protocol") or {}
    if not protocol.get("preparation"):
        return True  # Persisted/OCR results retain their existing contract.
    from apps.wechat_ai_customer_service.workflows.customer_service_brain_contract import join_reply_segments
    proof = result.get("_catalog_clearance") or {}
    snapshot = result.get("reply_authority_snapshot") or {}
    plan = result.get("brain_plan") or {}
    reply = str(result.get("reply_text") or "").strip()
    if not isinstance(proof, dict) or not isinstance(plan, dict) or not isinstance(snapshot, dict):
        return False
    if catalog_action_pending(result) or (needs_action_review(protocol, plan)
            and proof.get("method") != "semantic"):
        return False
    checked_kind = proof.get("kind") in {"non_inventory", "vehicle_facts", "query_summary"}
    if "version" not in proof:
        # The prior prepared contract consisted of exactly these six digests/
        # fields. A damaged new proof must not be reinterpreted as an old one.
        if require_current or set(proof) != {"kind", "reply", "protocol", "authority", "plan", "policy_map"} or result.get("reply_check_history"):
            return False
    elif type(proof["version"]) is not int or proof["version"] not in {2, 3}:
        return False
    else:
        if require_current or "segment_binding" in proof or "segment_vehicle_ids" in proof:
            segment_ids = proof.get("segment_vehicle_ids")
            if (not isinstance(segment_ids,list) or len(segment_ids) != len(plan.get("reply_segments") or [])
                    or any(not isinstance(group,list) or not all(isinstance(v,str) for v in group) for group in segment_ids)
                    or proof.get("segment_binding") != fingerprint([proof.get("plan"),proof.get("reply"),proof.get("protocol"),segment_ids])):
                return False
        history = result.get("reply_check_history") or []
        if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
            return False
        if history[-1].get("stage") != "consume_decision" or history[-1].get("ok") is not True or history[-1].get("reply") != proof.get("reply"):
            return False
        if not isinstance(proof.get("guard"), dict) or proof["guard"].get("allowed") is not True:
            return False
        if not isinstance(proof.get("content_result"), dict) or proof["content_result"].get("ok") is not True:
            return False
        mapping = result.get("policy_reference_map") or {}
        if not isinstance(mapping, dict) or not isinstance(mapping.get("knowledge"), dict) or not isinstance(mapping.get("statements"), dict):
            return False
        if proof.get("method") == "program":
            checked_kind = (proof.get("kind") == "program_checked" and
                            proof.get("source_refs") == standard_source_refs(mapping) and
                            proof.get("reason") in {"routine_reply_checked", "published_standard_answer"})
        elif proof.get("method") == "semantic":
            checked_kind = checked_kind and _semantic_review_matches(
                proof, result.get("review_history"), reply, plan, mapping)

        else:
            return False
    return bool(reply and checked_kind
                and reply == join_reply_segments(plan.get("reply_segments") or []).strip()
                and proof.get("reply") == fingerprint(reply)
                and proof.get("protocol") == fingerprint(protocol)
                and proof.get("plan") == fingerprint(plan)
                and snapshot.get("sha256") == proof.get("authority") == fingerprint(snapshot.get("content"))
                and proof.get("policy_map") == fingerprint(result.get("policy_reference_map"))
                and (result.get("policy_reference_map") or {}).get("reply_sha256") == fingerprint(plan.get("reply_segments")))


def catalog_generation_audit(result: dict) -> dict:
    """One metadata-only projection for understanding and completion stages.

    Recovery summaries are already bounded by Brain's existing retry policy.
    Keep those summaries, never the model response body or full prompt.
    """
    return {key: deepcopy(result[key]) for key in (
        "ok", "usage", "prompt_estimate", "provider", "model", "status", "elapsed_ms",
        "error", "error_kind", "http_status", "generation_stage", "json_structure_repair",
        "json_structure_repaired", "same_capture_retry", "same_capture_parse_retry_after_unavailable",
        "previous_llm_status", "retry_reason",
    ) if key in result}


def run_catalog_round(*, first_result: dict, settings: dict, brain_input: dict, run_llm, runtime_factory, image_counts=None) -> dict:
    """At most one read-only query then one completion, inside Brain's time budget."""
    evidence = brain_input["evidence"]
    first = first_result.get("brain_plan") or {}
    if (evidence.get("catalog_protocol") or {}).get("phase") == "queried":
        # Program-prepared completion may not reopen inventory or replace the
        # frozen conditions. Any query in it reaches the ordinary validator.
        return first_result
    query_without_wrapper = "catalog_query" not in first and "operation" in first and ("budget" in first or "filters" in first)
    if not first_result.get("ok") or ("catalog_query" not in first and not query_without_wrapper):
        return first_result
    audit = {"understanding": catalog_generation_audit(first_result),
             "model_query_contract": model_contract(evidence.get("catalog_protocol") or {})}
    started = time.monotonic()
    phase = "validation"
    try:
        if "catalog_query" not in first:
            raise CatalogQueryError("catalog_query_wrapper_required", fields=["catalog_query"])
        if set(first) != {"catalog_query"}:
            raise CatalogQueryError("query_and_reply_must_be_separate", fields=["catalog_query"])
        proposal = first["catalog_query"]
        if model_contract(evidence["catalog_protocol"]) == SHORT_SOURCE_CONTRACT:
            proposal = resolve_query_sources(proposal, evidence)
        query = normalize_model_query(proposal, message_sources(evidence),
                                      contract=model_contract(evidence.get("catalog_protocol") or {}),
                                      known_ids=(evidence.get("catalog_protocol") or {}).get("known_ids"),
                                      current_ids=(brain_input.get("current_message") or {}).get("message_ids"))
        audit["validation_seconds"] = time.monotonic() - started
        phase = "inventory_query"
        runtime = runtime_factory()
        scope = {"conversation_id": brain_input["target"]["conversation_id"],
                 "current_message_ids": brain_input["current_message"]["message_ids"]}
        from apps.wechat_ai_customer_service.workflows.reply_evidence_builder import formal_knowledge_source_table
        receipt = execute_query(query, runtime, scope=scope, sources=message_sources(evidence), image_counts=image_counts,
                                formal_sources=formal_knowledge_source_table(evidence), limit=min(20, max(1, int(settings.get("max_catalog_candidates") or 8))))
        attach_receipt(evidence, receipt)
        audit["query_seconds"] = time.monotonic() - started
        phase = "completion"
        from apps.wechat_ai_customer_service.llm_config import llm_stage_context
        with llm_stage_context("completion"):
            final = run_llm(settings=settings, brain_input=brain_input)
        audit["completion"] = catalog_generation_audit(final)
        if final.get("ok"):
            candidate = final.get("brain_plan") or {}
            errors = query_plan_errors(candidate, evidence)
            # These are local content/contract findings after a successful
            # model response, not an inventory/service outage. Preserve the
            # original candidate in the existing protected attempt snapshot;
            # the normal Brain validator owns its finite repair path.
            audit["completion_validation"] = {
                "stage": "completion_validation", "ok": not errors,
                "error_codes": errors, "candidate": deepcopy(candidate),
                "candidate_sha256": fingerprint(candidate),
                "query_id": receipt["query_id"], "snapshot_id": receipt["snapshot_id"],
                "model_query_contract": model_contract(evidence.get("catalog_protocol") or {}),
            }
            if final.get("raw_response_text"):
                audit["completion_validation"]["raw_response_text"] = final["raw_response_text"]
        # A reply based on a stale catalog must not bypass existing backend invalidation.
        if final.get("ok") and snapshot_id(inventory_snapshot(runtime)) != receipt["snapshot_id"]:
            raise CatalogQueryError("catalog_changed_during_generation")
        final["catalog_stages"] = audit
        return final
    except Exception as exc:
        audit["error_type"] = type(exc).__name__
        audit["error_code"] = str(exc) if isinstance(exc, CatalogQueryError) else "catalog_query_unavailable"
        audit["query_seconds"] = time.monotonic() - started
        audit["failed_stage"] = phase
        invalid_query = phase == "validation" and isinstance(exc, CatalogQueryError)
        if invalid_query:
            audit["validation_error"] = {
                "code": str(exc), "fields": exc.fields,
                "field_evidence": ([{"field": "catalog_query", "present": False}] if query_without_wrapper else
                                   rejected_field_evidence(first.get("catalog_query"), exc.fields)),
                "query_sha256": fingerprint(first.get("catalog_query", first)),
                "envelope_present": "catalog_query" in first,
                "repair_instruction": query_format_instruction(model_contract(evidence.get("catalog_protocol") or {})),
            }
        return {"ok": False, "error": str(exc) if isinstance(exc, CatalogQueryError) else "catalog_query_unavailable",
                "error_kind": "catalog_query_validation" if invalid_query else "catalog_query_execution",
                "status": "error", "http_status": first_result.get("status"),
                "catalog_stages": audit, "provider": first_result.get("provider"), "model": first_result.get("model")}


def trusted_vehicle_ids(target_state, batch, conversation_id):
    """Only the validated backend context can contribute IDs, never Brain output/context hints."""
    context = target_state.get("chejin_brain_context") or {}
    if context.get("conversation_id") != conversation_id or not conversation_id:
        return {}
    ids = {}
    history = context.get("history") or []
    # A settled alternatives reply carries the exclusion set used for its
    # query. Old snapshots lack that field: follow consecutive settled turns
    # in their own history, stopping at a changed request or a manual reply.
    pos = len(history) - 1
    while pos >= 0 and history[pos].get("sender_role") != "self":
        pos -= 1
    kind = "confirmed_native_reply"
    while pos >= 0:
        row = history[pos]
        last = row.get("confirmed_reply")
        if not last:
            break
        carry_link = {"source_id": row["message_event_id"], "conversation_id": conversation_id,
                      "kind": "confirmed_before_alternatives", "batch": last["batch"], "native": last["native"]}
        prior = last.get("previous_alternatives")
        while pos >= 0:
            row = history[pos]
            proof = row.get("confirmed_reply") or {}
            if proof.get("batch") != last["batch"]:
                break
            link = {"source_id": row["message_event_id"], "conversation_id": conversation_id,
                    "kind": kind, "batch": proof["batch"], "native": proof["native"]}
            for key in proof["vehicles"]:
                ids.setdefault(key, []).append({**link, "vehicle_name": (proof.get("vehicle_labels") or {}).get(key, ""),
                                                 "reply_text": str(row.get("content") or "")})
            pos -= 1
        if prior is not None:
            for key, name in prior.items():
                ids.setdefault(key, []).append({**carry_link, "vehicle_name": name})
            break
        end = pos + 1
        while pos >= 0 and history[pos].get("sender_role") == "customer":
            pos -= 1
        question = " ".join(r["content"] for r in history[pos + 1:end])
        if pos < 0 or not _legacy_alternative_turn(question):
            break
        kind = "confirmed_before_alternatives"
    for row in [*(context.get("history") or []), *batch]:
        key = row.get("id") or row.get("message_event_id")
        product = row.get("server_validated_product_id")
        if row.get("message_type") == "image" and key and isinstance(product, str) and product:
            ids.setdefault(product, []).append({"source_id": key, "conversation_id": conversation_id,
                                                 "kind": "backend_validated_image"})
    return ids
