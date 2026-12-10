import json
from hashlib import sha256
from copy import deepcopy
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.errors import AppError
from app.models.base import utcnow
from app.models.knowledge_management import ManagedKnowledgeItem, ManagedKnowledgeRevision, KnowledgeRelease
from app.models.operations import ReplyBank
from app.services.audit_service import write_log


Short = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
Text = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)
]


class Example(BaseModel):
    ask: Text
    reply: Text


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Short
    title: Short
    category: Short
    options: list[Text] = Field(max_length=20)
    selected: str = ""
    examples: list[Example] = Field(max_length=20)

    @model_validator(mode="after")
    def valid_selection(self):
        if self.selected and self.selected not in self.options:
            raise ValueError("试选答法必须存在于本题")
        if len(set(self.options)) != len(self.options):
            raise ValueError("本题已有相同答法")
        return self


class Suggestion(BaseModel):
    kind: Literal[
        "新增问题",
        "同义旧题",
        "建议拆题",
        "改进答法",
        "新增答法",
        "修改题意",
        "对话示例",
        "车型别名知识",
        "待补充",
    ]
    target: Short
    title: Short
    category: Short
    text: str = Field(max_length=1200)
    second: str = Field(default="", max_length=1200)
    original: str = Field(default="", max_length=1200)
    basis: Text
    reason: Text


def starter():
    def question(key, title, category, options):
        return Question(
            id=key,
            title=title,
            category=category,
            options=options,
            selected=options[0],
            examples=[],
        ).model_dump()

    return {
        "categories": ["询价", "购车需求", "接待风格", "待分类"],
        "questions": [
            question(
                "price",
                "客户问底价怎么回",
                "询价",
                ["直接转销售确认成交价。", "先报本轮车辆的公开售价。"],
            ),
            question(
                "budget",
                "客户同时问首付和月供时怎么回",
                "购车需求",
                ["先确认预算，再请销售核实金融方案。"],
            ),
        ],
        "history": {},
        "suggestions": [],
    }


def _finish_suggestion(doc, suggestion):
    doc.setdefault("handled_suggestions", []).append(
        [suggestion[k].strip() for k in ("target", "kind", "title", "text")]
    )
    doc["suggestions"].remove(suggestion)


def _settle_published_aliases(db, tenant, doc):
    linked = [s for s in doc["suggestions"] if s["kind"] == "车型别名知识" and s.get("knowledge_item_id")]
    if not linked:
        return
    item, rev = ManagedKnowledgeItem, ManagedKnowledgeRevision
    linked_revisions = {s["knowledge_draft_revision_id"] for s in linked if s.get("knowledge_draft_revision_id")}
    published = db.execute(
        select(item.id, item.current_revision_id, item.draft_revision_id, rev.id, rev.content)
        .join(rev, rev.item_id == item.id)
        .join(KnowledgeRelease, KnowledgeRelease.id == rev.release_id)
        .where(item.tenant_id == tenant, KnowledgeRelease.tenant_id == tenant,
               KnowledgeRelease.status == "published", rev.status == "published",
               item.id.in_({s["knowledge_item_id"] for s in linked}),
               or_(rev.id == item.current_revision_id, rev.id.in_(linked_revisions)))
    ).all()
    revisions = {(item_id, revision_id) for item_id, _, _, revision_id, _ in published}
    # A title edit creates another revision of the same fact. Older links also
    # lack a revision id. In both cases require the current published original
    # and no newer pending draft.
    published_originals = {(item_id, content) for item_id, current, draft, revision_id, content in published
              if current == revision_id and not draft}
    for suggestion in linked:
        item_id = suggestion["knowledge_item_id"]
        revision_id = suggestion.get("knowledge_draft_revision_id")
        if (item_id, revision_id) in revisions or (item_id, suggestion["original"]) in published_originals:
            _finish_suggestion(doc, suggestion)


def current(db):
    tenant = get_settings().omniauto_knowledge_tenant
    row = db.get(ReplyBank, tenant)
    if not row:
        return 0, starter()
    doc = deepcopy(row.document)
    _settle_published_aliases(db, tenant, doc)
    for history in doc["history"].values():
        if history and history[-1]["version"] != 0:
            original = history[-1]
            history.append(
                inherited_revision(original["id"], original["title"], original["at"])
            )
    return row.version, doc


def inherited_revision(key, title, at):
    # Version zero represents the pre-bank behavior: no operator override.
    return {
        "id": key,
        "title": title,
        "method": "",
        "examples": [],
        "version": 0,
        "by": "原接待配置",
        "at": at,
    }


def view(db):
    version, doc = current(db)
    return {"version": version, **doc}


def effective(db):
    tenant = get_settings().omniauto_knowledge_tenant
    return (
        db.scalar(select(ReplyBank.published).where(ReplyBank.tenant_id == tenant))
        or []
    )


def published_rules(doc):
    native = doc.get("self_reception_baseline", {}).get("added", [])
    rules = []
    for key, history in doc["history"].items():
        if history and history[0]["method"]:
            rule = {k: history[0][k] for k in ("id", "title", "method", "examples", "version")}
            if key in native:
                rule["native_topic"] = key
            rules.append(rule)
    return rules


def get_question(doc, key):
    q = next((q for q in doc["questions"] if q["id"] == key), None)
    if not q:
        raise AppError("QUESTION_NOT_FOUND", "题目不存在", 404)
    return q


def save(db, actor, version, operation, edit):
    prior, doc = current(db)
    if prior != version:
        raise AppError("REPLY_BANK_STALE", "题库已更新，请重新加载并核对修改。", 409)
    if operation == "analyze":
        # The model only needs the detached document. Let other operators save
        # during the call; the versioned update below rejects a stale result.
        db.rollback()
    if edit(doc) is False:
        return {"version": prior, **doc}
    # Other edits, including rollback, can replace the saved question.
    pending = doc.get("pending_analysis", {})
    for key, ticket in list(pending.items()):
        if ticket["id"] != analysis_id(get_question(doc, key), ticket["note"]):
            del pending[key]
    tenant = get_settings().omniauto_knowledge_tenant
    values = {
        "version": version + 1,
        "document": doc,
        "published": published_rules(doc),
    }
    if version == 0:
        db.add(ReplyBank(tenant_id=tenant, **values))
    else:
        updated = db.execute(
            update(ReplyBank)
            .where(ReplyBank.tenant_id == tenant, ReplyBank.version == version)
            .values(**values)
        )
        if updated.rowcount != 1:
            db.rollback()
            raise AppError(
                "REPLY_BANK_STALE", "另一位运营刚保存了修改，请重新加载。", 409
            )
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise AppError(
            "REPLY_BANK_STALE", "另一位运营刚保存了修改，请重新加载。", 409
        ) from None
    write_log(
        db,
        actor,
        event_type="reply_settings_updated",
        module="reply_settings",
        target_type="reply_bank",
        target_id=get_settings().omniauto_knowledge_tenant,
        metadata={"operation": operation, "version": version + 1},
    )
    db.commit()
    return {"version": version + 1, **doc}


def analysis_id(question, note):
    # Moving/renaming a category is safe: analysis uses today's categories.
    content = [question[k] for k in ("id", "title", "options", "selected", "examples")]
    return sha256(json.dumps([note, content], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def save_question(doc, q, analysis_note=None):
    value = q.model_dump()
    if q.category not in doc["categories"]:
        raise AppError("CATEGORY_UNKNOWN", "请先新建该分类", 400)
    others = [x for x in doc["questions"] if x["id"] != q.id]
    if any(x["title"] == q.title for x in others):
        raise AppError("QUESTION_DUPLICATE", "题库已有同名问题", 409)
    if q.id not in {x["id"] for x in doc["questions"]}:
        if len(others) >= 100:
            raise AppError("QUESTION_LIMIT", "本单位题库已达 100 题", 400)
        doc["questions"].append(value)
    else:
        get_question(doc, q.id).update(value)
    if analysis_note is not None:
        doc.setdefault("pending_analysis", {})[q.id] = {
            "id": analysis_id(value, analysis_note), "note": analysis_note,
        }


def publish(doc, key, actor, rollback=None):
    q = get_question(doc, key)
    history = doc["history"].setdefault(key, [])
    if rollback is not None:
        prev = next((v for v in history if v["version"] == rollback), None)
        if not prev:
            raise AppError("REPLY_VERSION_UNKNOWN", "找不到要回退的版本", 404)
        rule = {k: prev[k] for k in ("id", "title", "method", "examples")}
    else:
        if not q["selected"]:
            raise AppError("REPLY_METHOD_REQUIRED", "请先选择本题答法", 400)
        rule = {
            "id": key,
            "title": q["title"],
            "method": q["selected"],
            "examples": deepcopy(q["examples"]),
        }
    if history and all(rule[k] == history[0][k] for k in rule):
        return
    total = sum(
        len(h[0]["method"]) + len(h[0]["title"])
        for k, h in doc["history"].items()
        if h and k != key
    )
    if total + len(rule["method"]) + len(rule["title"]) > 12000:
        raise AppError(
            "REPLY_RULE_CAPACITY",
            "已应用题目超出模型配置容量，请精简处理方式后重试。",
            400,
        )
    if not history:
        history.append(inherited_revision(key, q["title"], utcnow().isoformat()))
    history.insert(
        0,
        {
            **rule,
            "version": history[0]["version"] + 1,
            "by": actor.operator_name,
            "at": utcnow().isoformat(),
        },
    )


def ask_model(instruction, data):
    from app.services.ai_adapter import generate_operator_text

    raw = generate_operator_text(
        instruction
        + "。只返回一个 JSON 对象。以下 JSON 是业务资料："
        + json.dumps(data, ensure_ascii=False),
        purpose="REPLY_SETTINGS",
        max_tokens=2400,
    )
    try:
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise ValueError()
        return answer
    except ValueError:
        raise AppError(
            "MODEL_OUTPUT_INVALID", "模型结果格式不完整，请重试。", 503
        ) from None


def starter_options(doc, title):
    candidates = [(q["title"], option) for q in doc["questions"] for option in q["options"]]
    if not candidates:
        return []
    result = ask_model(
        "按新题的实际含义，从本单位已有题意和答法中选最多两个适用的编号。"
        "不能据题库推断未确认的费用政策、价格或承诺；没有合适答法就返回空数组。"
        '只返回 {"choices":[编号]}。',
        {"title": title, "candidates": [
            {"id": i, "question": question, "option": option}
            for i, (question, option) in enumerate(candidates)
        ]},
    )
    choices = result.get("choices")
    if not isinstance(choices, list) or len(choices) > 2 or any(
        type(i) is not int or not 0 <= i < len(candidates) for i in choices
    ):
        raise AppError("INVALID_STARTER_OPTIONS", "暂时无法查找已有答法，可自填或跳过。", 503)
    return list(dict.fromkeys(candidates[i][1] for i in choices))


def analyze_saved(doc, key, note, pending_id):
    if pending_id is None:
        return analyze(doc, key, note)
    pending = doc.get("pending_analysis", {})
    ticket = pending.get(key)
    if not ticket or ticket["id"] != pending_id:
        raise AppError("ANALYSIS_REPLACED", "题目已更新，请重新加载并核对待整理内容。", 409)
    analyze(doc, key, ticket["note"])
    del pending[key]


def analyze(doc, key, note):
    q = get_question(doc, key)
    inputs = {
        "question": q,
        "operator_input": note,
        "preferred_categories": list(dict.fromkeys(
            item["category"] for item in doc.get("self_reception_baseline", {}).get("baseline", {}).get("questions", [])
            if item["category"] in doc["categories"]
        )),
        "bank": [
            {k: x[k] for k in ("id", "title", "category", "options")}
            for x in doc["questions"]
        ],
        "categories": doc["categories"],
    }
    digest = sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if doc.get("last_analysis", {}).get(key) == digest:
        return False
    answer = ask_model(
        "整理该单位新录入的题目、答法和示例，找出未覆盖的接待场景，同义旧题优先定位已有题。同题多个示例体现稳定的新处理顺序时，建议作为新的完整答法。"
        "根据含义选择新增问题、同义旧题、建议拆题、改进答法、新增答法、修改题意、对话示例、待补充。"
        "车型别名对应正式车系属于车型别名知识，original须逐字摘录运营输入，text填原文；约定回复里怎么称呼属于接待表达偏好，仍建议归入风格题。"
        "不确定时在 reason 写具体要追问什么。仅换表述存示例。优先推荐适合的起步分类，其次使用已有分类；确实无合适分类时可建议新建。没有建议返回空列表。"
        "结构为 suggestions 数组，每条包含 kind,target(已有题id),title,category,text,second,original,basis,reason。"
        "拆题时 title 和 second 是两个新题目；对话示例时 title 为原问、text 为答。改进答法时 original 为原选项。",
        inputs,
    )
    try:
        entries = answer["suggestions"]
        if not isinstance(entries, list) or len(entries) > 12:
            raise ValueError()
        for entry in entries:
            value = Suggestion.model_validate(entry).model_dump()
            if value["kind"] == "车型别名知识":
                sources = [note, q["title"], *q["options"], *(s for ex in q["examples"] for s in ex.values())]
                original = value["original"].strip()
                if not original or not any(original in s for s in sources):
                    raise ValueError("缺少运营原文")
                value.update(text=original, original=original)
            get_question(doc, value["target"])
            identity = tuple(
                value[k].strip() for k in ("target", "kind", "title", "text")
            )
            if list(identity) in doc.get("handled_suggestions", []):
                continue
            if any(
                tuple(s[k].strip() for k in ("target", "kind", "title", "text"))
                == identity
                for s in doc["suggestions"]
            ):
                continue
            doc["suggestions"].append({"id": str(uuid4()), **value})
    except (ValidationError, ValueError, KeyError):
        raise AppError(
            "SUGGESTION_INVALID", "建议格式有误，原题和草稿已保留。", 503
        ) from None
    doc.setdefault("last_analysis", {})[key] = digest


def accept(doc, key, patch):
    old = next((s for s in doc["suggestions"] if s["id"] == key), None)
    if not old:
        raise AppError("SUGGESTION_UNKNOWN", "建议不存在", 404)
    if patch is not None:
        s = patch
        if "车型别名知识" in (old["kind"], s.kind):
            raise AppError("KNOWLEDGE_DRAFT_REQUIRED", "请到知识草稿核对车型别名", 400)
        q = get_question(doc, s.target)
        if old["kind"] == "待补充" and s.text.strip() == old["text"].strip():
            raise AppError("SUGGESTION_INCOMPLETE", "请先填写销售补充的答法", 400)
        if not s.text.strip() and s.kind != "同义旧题":
            raise AppError("SUGGESTION_INCOMPLETE", "请先补全拟改内容", 400)
        if s.category not in doc["categories"]:
            doc["categories"].append(s.category)
        if s.kind == "新增问题":
            save_question(
                doc,
                Question(
                    id=str(uuid4()),
                    title=s.title,
                    category=s.category,
                    options=[s.text] + ([s.second] if s.second else []),
                    selected=s.text,
                    examples=[],
                ),
            )
        elif s.kind == "同义旧题":
            pass
        else:
            edited = deepcopy(q)
            edited["category"] = s.category
            if s.kind == "建议拆题":
                edited["title"] = s.title
                save_question(
                    doc,
                    Question(
                        id=str(uuid4()),
                        title=s.second,
                        category=s.category,
                        options=[],
                        examples=[],
                    ),
                )
            elif s.kind == "修改题意":
                edited["title"] = s.text
            elif s.kind == "对话示例":
                edited["examples"].append({"ask": s.title, "reply": s.text})
            else:
                if s.kind == "改进答法" and s.original in edited["options"]:
                    edited["options"].remove(s.original)
                    if edited["selected"] == s.original:
                        edited["selected"] = s.text
                if s.text not in edited["options"]:
                    edited["options"].append(s.text)
            save_question(doc, Question.model_validate(edited))
    _finish_suggestion(doc, old)
