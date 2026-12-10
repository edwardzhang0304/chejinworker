from sqlalchemy import select
from app.errors import AppError
from app.models.task import TaskEvidence


NOT_FOUND_BY_PLAN = {
    ("phone",): "PHONE_NOT_FOUND",
    ("wechat",): "WECHAT_NOT_FOUND",
    ("phone", "wechat"): "CONTACTS_NOT_FOUND",
}


def _steps_match_plan(preparation, steps):
    if not preparation or not steps:
        return False
    plan = tuple(p.get("type") for p in (preparation.extra_metadata.get("search_plan") or []))
    return (
        plan in NOT_FOUND_BY_PLAN
        and tuple(s.get("type") for s in steps) == plan[: len(steps)]
        and all(
            s.get("result") == "not_found" and s.get("cleanup") == "search_empty_verified"
            for s in steps[:-1]
        )
    )


def unsubmitted_search_reason(preparation, steps, code, failure_remark):
    if not _steps_match_plan(preparation, steps) or steps[-1].get("cleanup") != "search_empty_verified":
        return None
    result = steps[-1].get("result")
    if (result, code) in {
        ("stopped_before_lookup", "SEARCH_QUERY_UNCONFIRMED"),
        ("stopped_before_lookup", "WECHAT_UI_LAYOUT_UNRESOLVED"),
        ("stopped", "SEARCH_QUERY_UNCONFIRMED"),
    }:
        return "已核实在联网查找前停止，未提交好友申请"
    # A generic search stop does not identify the UI stage. The legacy Worker
    # emitted these error/remark pairs only after ruling out a submit attempt.
    if result == "stopped" and (code, failure_remark) in {
        ("WECHAT_UI_LAYOUT_UNRESOLVED", "加好友未提交；原始结果已保留"),
        ("LOOKUP_RESULT_UNCONFIRMED", "搜索结果待核对，本次未提交好友申请。"),
    }:
        return "原任务已结案，已核实未提交好友申请"
    return None


def not_found_matches_plan(preparation, steps, code):
    if not preparation or code not in NOT_FOUND_BY_PLAN.values():
        return False
    raw = preparation.extra_metadata or {}
    if "search_plan" not in raw:
        # Original formal preparations predate WeChat ID search and are phone-only.
        return code == "PHONE_NOT_FOUND" and not steps
    kinds = tuple(p["type"] for p in raw["search_plan"])
    if NOT_FOUND_BY_PLAN.get(kinds) != code:
        return False
    if not steps:
        # A phone-only old client can receive a new server preparation.
        return kinds == ("phone",)
    return tuple(s["type"] for s in steps) == kinds and all(
        s["result"] == "not_found" for s in steps
    )


def retain_steps(db, task, steps, *, failure_code=None, observation=None):
    if observation and not steps:
        raise AppError("CONTACT_SEARCH_INCOMPLETE", "缺少本次客户搜索记录", 409)
    if not steps and failure_code not in NOT_FOUND_BY_PLAN.values():
        return
    prep = db.scalar(
        select(TaskEvidence).where(
            TaskEvidence.task_id == task.id,
            TaskEvidence.evidence_type == "hook_invite_preparation",
        )
    )
    values = [s.model_dump() for s in steps]
    if (
        failure_code in NOT_FOUND_BY_PLAN.values()
        and prep
        and not not_found_matches_plan(prep, values, failure_code)
    ):
        raise AppError("CONTACT_SEARCH_INCOMPLETE", "原任务的联系方式尚未全部核对", 409)
    if not values:
        return
    if (
        not prep
        or prep.worker_id != task.worker_id
        or not _steps_match_plan(prep, values)
    ):
        raise AppError("CONTACT_SEARCH_PLAN_MISMATCH", "搜索记录与原任务不符", 409)
    metadata = {"steps": values, "preparation_id": prep.id}
    if observation:
        expected = {
            "matching_chat_title_and_added_notice": ("FRIEND_ADDED_WITHOUT_VERIFICATION", "direct_friend"),
            "add_contact_returned_to_main_without_form": ("FRIEND_ADDED_WITHOUT_VERIFICATION", "direct_friend"),
            "cancelled_before_submit": ("INVITE_REMARK_UNCONFIRMED", "remark_unconfirmed"),
        }[observation.basis]
        target = prep.extra_metadata["search_plan"][len(values) - 1]
        if (observation.query_sha256 != target["digest"]
                or expected != (failure_code, values[-1]["result"])
                or (observation.basis == "cancelled_before_submit" and values[-1]["cleanup"] != "search_empty_verified")):
            raise AppError("CONTACT_SEARCH_PLAN_MISMATCH", "现场证据与本次客户搜索不符", 409)
        metadata["observation"] = observation.model_dump()
    row = db.scalar(
        select(TaskEvidence).where(
            TaskEvidence.task_id == task.id,
            TaskEvidence.evidence_type == "hook_contact_search",
        )
    )
    if row:
        stored = row.extra_metadata
        if (row.worker_id != task.worker_id or stored.get("preparation_id") != prep.id
                or stored.get("steps") != values
                or (observation and stored.get("observation") not in (None, metadata["observation"]))):
            raise AppError("CONTACT_SEARCH_CONFLICT", "原搜索结果已登记", 409)
        if observation and not stored.get("observation"):
            row.extra_metadata = metadata
        return
    db.add(
        TaskEvidence(
            task_id=task.id,
            worker_id=task.worker_id,
            evidence_type="hook_contact_search",
            extra_metadata=metadata,
        )
    )
