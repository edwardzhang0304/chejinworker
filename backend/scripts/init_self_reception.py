"""Generate a read-only review file, or apply that exact file to the self-use bank."""
import argparse
import json
from pathlib import Path
from uuid import UUID

from app.core.database import SessionLocal
from app.core.request_context import ActorContext
from app.core.request_id import new_request_id
from app.services import self_reception_init as init
from app.services.auth_service import get_account_by_username


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old-runtime", required=True, type=Path, help="自用欢迎语版的 omniauto-rpa 备份目录")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--capture", type=Path, help="从升级前自用配置导出留档，不连接数据库")
    parser.add_argument("--archive", type=Path, help="升级前导出的自用留档")
    modes.add_argument("--plan", type=Path, help="导出核对清单")
    modes.add_argument("--apply", type=Path, help="应用已核对的清单")
    parser.add_argument("--operator", help="执行初始化的自用管理员账号")
    args = parser.parse_args()
    evidence = init.baseline(args.old_runtime)
    if args.capture:
        from app.core.config import get_settings
        if Path(get_settings().c3_omniauto_root).resolve() != args.old_runtime.resolve():
            parser.error("留档时模型运行目录须指向该旧版自用目录")
        with args.capture.open("x", encoding="utf-8") as f:
            json.dump(evidence, f, ensure_ascii=False, indent=2)
        print("自用升级前配置和提示词来源已留档。")
        return
    if not args.archive or json.loads(args.archive.read_text(encoding="utf-8")) != evidence:
        parser.error("当前配置与自用升级前留档不符，请核对运行目录、单位和模型设置")
    # Keep the complete old prompt file in the archive, outside the operator UI.
    evidence.pop("prompt_sources")
    snapshot = {**evidence, "questions": init.initial_questions()}
    with SessionLocal() as db:
        if args.plan:
            review = init.plan(db, snapshot)
            with args.plan.open("x", encoding="utf-8") as f:
                json.dump(review, f, ensure_ascii=False, indent=2)
            print(f"已生成核对清单，拟新增 {len(review['added'])} 题，保留 {len(review['preserved'])} 道已有题，其中 {len(review['moved'])} 题调整分类。")
        else:
            if not args.operator:
                parser.error("应用时须指定 --operator")
            account = get_account_by_username(db, args.operator)
            if not account.enabled:
                parser.error("操作账号已停用")
            actor = ActorContext(UUID(account.id), account.display_name, "admin", None, None, new_request_id())
            reviewed = json.loads(args.apply.read_text(encoding="utf-8"))
            print(init.apply_reviewed(db, actor, reviewed, snapshot))


if __name__ == "__main__":
    main()
