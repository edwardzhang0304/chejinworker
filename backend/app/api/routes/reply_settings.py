from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session
from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.database import get_db
from app.core.request_context import ActorContext, get_actor_context
from app.errors import AppError
from app.services import reply_bank as bank

router = APIRouter(
    prefix="/reply-settings",
    tags=["reply-settings"],
    dependencies=[Depends(require_admin_auth)],
)


class Version(BaseModel):
    version: int = Field(ge=0)


class Category(Version):
    name: bank.Short
    previous: bank.Short | None = None


class Draft(Version):
    question: bank.Question
    analysis_note: str | None = Field(default=None, min_length=1, max_length=2400)


class Apply(Version):
    rollback: int | None = Field(default=None, ge=0)


class StarterQuery(BaseModel):
    title: bank.Short


class Analyze(Version):
    pending_id: str | None = Field(default=None, min_length=64, max_length=64)
    note: str = Field(default="", max_length=2400)


class Decision(Version):
    suggestion: bank.Suggestion | None = None


class Preview(BaseModel):
    question: bank.Question
    customer: bank.Text


@router.get("")
def read(db: Session = Depends(get_db)):
    return ok(bank.view(db))


@router.post("/starter-options")
def starter_options(payload: StarterQuery, db: Session = Depends(get_db)):
    _, doc = bank.current(db)
    return ok({"options": bank.starter_options(doc, payload.title)})


@router.put("/category")
def category(
    payload: Category,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    def edit(doc):
        if payload.name in doc["categories"]:
            raise AppError("CATEGORY_DUPLICATE", "分类已存在", 409)
        if payload.previous:
            if (
                payload.previous not in doc["categories"]
                or payload.previous == "待分类"
            ):
                raise AppError("CATEGORY_UNKNOWN", "该分类无法改名", 409)
            doc["categories"][doc["categories"].index(payload.previous)] = payload.name
            if doc.get("persona_section", {}).get("category") == payload.previous:
                doc["persona_section"]["category"] = payload.name
            for item in [*doc["questions"], *doc["suggestions"]]:
                if item["category"] == payload.previous:
                    item["category"] = payload.name
        else:
            doc["categories"].append(payload.name)

    return ok(bank.save(db, actor, payload.version, "category", edit))


@router.put("/question")
def question(
    payload: Draft,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    return ok(
        bank.save(
            db,
            actor,
            payload.version,
            "draft",
            lambda doc: bank.save_question(doc, payload.question, payload.analysis_note),
        )
    )


@router.post("/questions/{key}/apply")
def apply(
    key: str,
    payload: Apply,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    return ok(
        bank.save(
            db,
            actor,
            payload.version,
            "rollback" if payload.rollback is not None else "publish",
            lambda doc: bank.publish(doc, key, actor, payload.rollback),
        )
    )


@router.post("/questions/{key}/analyze")
def analyze(
    key: str,
    payload: Analyze,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    return ok(
        bank.save(
            db,
            actor,
            payload.version,
            "analyze",
            lambda doc: bank.analyze_saved(doc, key, payload.note, payload.pending_id),
        )
    )


@router.post("/suggestions/{key}")
def decide(
    key: str,
    payload: Decision,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    try:
        return ok(
            bank.save(
                db,
                actor,
                payload.version,
                "accept" if payload.suggestion else "ignore",
                lambda doc: bank.accept(doc, key, payload.suggestion),
            )
        )
    except ValidationError as exc:
        raise AppError(
            "SUGGESTION_INCOMPLETE", "请检查题目、答法和拆题内容。", 400
        ) from exc


@router.post("/suggestions/{key}/knowledge-draft")
def knowledge_draft(key: str, payload: Version, db: Session = Depends(get_db),
                    actor: ActorContext = Depends(get_actor_context)):
    from app.services import knowledge_management_service as knowledge

    def edit(doc):
        item = next((s for s in doc["suggestions"] if s["id"] == key), None)
        if not item or item["kind"] != "车型别名知识":
            raise AppError("KNOWLEDGE_SUGGESTION_UNKNOWN", "找不到车型别名建议", 404)
        if item.get("knowledge_item_id"):
            return False
        draft = knowledge.draft_for_reply_suggestion(
            db, title=item["title"], original=item["original"], actor=actor)
        item["knowledge_item_id"] = draft["id"]
        item["knowledge_draft_revision_id"] = draft["draft_revision_id"]

    return ok(bank.save(db, actor, payload.version, "knowledge_draft", edit))


@router.post("/preview")
def preview(payload: Preview, db: Session = Depends(get_db)):
    _, doc = bank.current(db)
    q = payload.question
    history = doc["history"].get(q.id) or []
    response = bank.ask_model(
        "模拟同一条客户消息的两种回复。current 依据当前已应用答法，无配置时使用默认专业接待；"
        "trial 依据拟改答法。示例仅供表达参考，缺少正式车辆或政策资料时先核实，不虚构数字和承诺。"
        "仅返回包含 current 和 trial 两个非空字符串的对象",
        {
            "customer": payload.customer,
            "title": q.title,
            "shared_settings": [
                r for r in bank.published_rules(doc) if r["id"] != q.id
            ],
            "current": history[0] if history else None,
            "trial": {
                "method": q.selected,
                "examples": [e.model_dump() for e in q.examples],
            },
        },
    )
    if any(
        not isinstance(response.get(k), str)
        or not response[k].strip()
        or len(response[k]) > 3000
        for k in ("current", "trial")
    ):
        raise AppError("PREVIEW_INVALID", "模型未给出完整对比，请重试。", 503)
    return ok({k: response[k] for k in ("current", "trial")})
