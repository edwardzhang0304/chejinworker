"""Assemble a private new-PC Hook bundle around an already accepted Worker ZIP.

The WeChat installer and Hook DLL are supplied through a controlled channel.
Neither asset belongs in the public source repository or public CI artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path


SHA256_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verified_file(path: Path, expected: str, label: str) -> tuple[Path, str]:
    if not SHA256_RE.fullmatch(expected):
        raise ValueError(f"{label}: expected SHA-256 must be 64 hex characters")
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"{label}: regular input file required")
    actual = sha256(path)
    if actual != expected.lower():
        raise ValueError(f"{label}: SHA-256 mismatch")
    return path, actual


def worker_identity(path: Path) -> tuple[str, str]:
    if not path.is_file() or path.is_symlink():
        raise ValueError("Worker ZIP: regular input file required")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        private_names = {"profile.json", "rdv-application.json", "rdv-profile.pending.json",
                         "worker_client.sqlite3"}
        if any(name.replace("\\", "/").split("/")[-1].lower() in private_names for name in names):
            raise ValueError("Worker ZIP: per-device installation data must not be bundled")
        manifests = [name for name in names if name == "CheJinWorkerClient/update-package-manifest.json"]
        if len(manifests) != 1:
            raise ValueError("Worker ZIP: missing single official update manifest")
        required = {
            "CheJinWorkerClient/CheJinWorkerClient.exe",
            "CheJinWorkerClient/CheJinUpdater.exe",
            "CheJinWorkerClient/start-hook.ps1",
            "CheJinWorkerClient/Setup-CheJin-Hook.cmd",
            "CheJinWorkerClient/Prepare-New-WeChat.cmd",
            "CheJinWorkerClient/Restore-Original-WeChat.cmd",
        }
        if not required.issubset(names):
            raise ValueError("Worker ZIP: missing Hook launcher or signed executables")
        manifest = json.loads(archive.read(manifests[0]))
        version = manifest.get("version")
        if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
            raise ValueError("Worker ZIP: invalid product version")
        if manifest.get("transport") != "hook":
            raise ValueError("Worker ZIP: transport is not Hook")
        if any(name.lower().endswith(("/wechat.exe", "/version.dll")) for name in names):
            raise ValueError("Worker ZIP: unexpected WeChat or Hook binary already embedded")
        return version, str(manifest.get("git_commit") or "")


def assemble(args: argparse.Namespace) -> Path:
    worker = Path(args.worker_zip)
    installer, installer_hash = verified_file(
        Path(args.wechat_installer), args.wechat_installer_sha256, "WeChat installer"
    )
    dll, dll_hash = verified_file(
        Path(args.hook_dll), args.hook_dll_sha256, "Hook DLL"
    )
    if installer.suffix.lower() not in {".exe", ".msi"}:
        raise ValueError("WeChat installer: expected .exe or .msi")
    if dll.name.lower() != "version.dll":
        raise ValueError("Hook DLL must be named version.dll")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", args.wechat_file_version):
        raise ValueError("Expected installed WeChat file version must have four parts")
    version, commit = worker_identity(worker)
    worker_hash = sha256(worker)
    setup = Path(args.new_pc_setup) if getattr(args, "new_pc_setup", None) else None
    if setup is not None and (not setup.is_file() or setup.is_symlink()):
        raise ValueError("New-PC setup: regular script required")
    program = Path(args.wechat_program_dir) if getattr(args, "wechat_program_dir", None) else None
    program_files = []
    if program:
        if not setup or not program.is_dir() or program.is_symlink():
            raise ValueError("Portable program directory and staged setup script required")
        if not (program / "WeChat.exe").is_file() or not (program / f"[{args.wechat_file_version}]" / "WeChatWin.dll").is_file():
            raise ValueError("Portable program directory must preserve the original root/version layout")
        verified_file(program / "version.dll", dll_hash, "Prepositioned Hook DLL")
        for path in sorted(program.rglob("*")):
            if path.is_symlink():
                raise ValueError("Portable payload must not contain symbolic links")
            if path.is_file():
                program_files.append((path, "WeChat/" + path.relative_to(program).as_posix()))
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / (f"CheJinWorkerClient_V{version}_Portable.zip" if program else
                           f"CheJinWorkerClient_V{version}_Full.zip" if setup else
                           f"CheJinHookFullSetup-v{version}-windows-x64.zip")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite existing bundle: {output}")
    inputs = [worker.resolve(), installer.resolve(), dll.resolve()]
    if len(set(inputs)) != len(inputs):
        raise ValueError("Bundle inputs must be different files")
    manifest = {
        "schema_version": 1,
        "product_version": version,
        "worker_git_commit": commit,
        "transport": "hook",
        "distribution": "private_new_pc_installation",
        "expected_installed_wechat_file_version": args.wechat_file_version,
        "expected_wechat_architecture": "x86",
        "files": {
            f"worker/{worker.name}": worker_hash,
            f"wechat/{installer.name}": installer_hash,
            "hook/version.dll": dll_hash,
        },
        "windows_live_acceptance": "pending",
    }
    with zipfile.ZipFile(worker) as archive:
        manifest["worker_manifest_sha256"] = hashlib.sha256(
            archive.read("CheJinWorkerClient/update-package-manifest.json")).hexdigest()
    if program:
        manifest["files"] = {f"worker/{worker.name}": worker_hash,
                             **{name: sha256(path) for path, name in program_files}}
        manifest.update({"installation_mode": "portable_new_pc_test",
                         "wechat_executable": "WeChat/WeChat.exe",
                         "installer_source_sha256": installer_hash,
                         "layout": "original root plus bracketed version subdirectory; installer plugins excluded"})
    instructions = (
        f"车金 Hook {version} 新电脑完整包\n\n"
        "1. 安装包内的微信，并在实际安装后的 WeChat.exe 核对文件版本 "
        f"{args.wechat_file_version} 与 x86/32 位；不符合即停止。\n"
        "2. 关闭该微信进程。核对 hook/version.dll 的 SHA-256 与 bundle-manifest.json 一致，"
        "然后放在该 WeChat.exe 同目录。\n"
        "3. 解压 worker 子目录内的原始 Worker ZIP。为本机单独准备不含 Token/API Key 的 profile.json；"
        "api_base_url 使用正式 HTTPS，端口取本机部署配置，不照抄其他电脑。\n"
        "4. 运维将本机专用 profile.json 放在 Worker 解压目录。确认微信语音自动转文字已关闭，"
        "再双击 Setup-CheJin-Hook.cmd；销售无需填写命令或端口。\n"
        "5. 在 Windows 实际点击生成的工作微信和 Worker 两个快捷方式；核对 StartPort=<配置端口>、"
        "ConnectType=http、RecvType=0，DLL 已加载、端口归属正确、Worker 环境检查通过。"
        "未完成这些实机验收不得标记交付通过。\n"
        "本完整包只供受控测试机分发；不要上传第三方微信与 Hook 原件到公开仓库。\n"
    )
    extras = {}
    if setup:
        guard = Path(args.setup_guard) if getattr(args, 'setup_guard', None) else None
        if guard is None or not guard.is_file() or guard.is_symlink():
            raise ValueError('Staged setup requires the validated CheJinSetupGuard.exe')
        extras['CheJinSetupGuard.exe'] = guard.read_bytes()
        extras["new-pc-setup.ps1"] = setup.read_bytes()
        switch_step = 3 if program else 4
        extras[f"{switch_step:02d}-Prepare-New-WeChat.cmd"] = (
            '@echo off\r\ncall "%~dp0runtime\\CheJinWorkerClient\\Prepare-New-WeChat.cmd"\r\nexit /b %ERRORLEVEL%\r\n'
        ).encode("ascii")
        restore_entry = f"{switch_step + 1:02d}-Restore-Original-WeChat.cmd"
        extras[restore_entry] = (
            '@echo off\r\ncall "%~dp0runtime\\CheJinWorkerClient\\Restore-Original-WeChat.cmd"\r\nexit /b %ERRORLEVEL%\r\n'
        ).encode("ascii")
        stages = ((1, "Prepare-WorkWeChat", "Prepare"), (2, "Open-Worker", "OpenWorker")) if program else (
            (1, "Install-WeChat", "Install"), (2, "Prepare-WorkWeChat", "Prepare"), (3, "Open-Worker", "OpenWorker"))
        for index, name, stage in stages:
            extras[f"{index:02d}-{name}.cmd"] = (
                '@echo off\r\nsetlocal\r\n'
                'set "SETUP_SCRIPT=%~dp0new-pc-setup.ps1"\r\n'
                'if not defined TEMP exit /b 3\r\ncd /d "%TEMP%" || exit /b 3\r\n'
                'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SETUP_SCRIPT%" '
                f'-Stage {stage}\r\nset "RESULT=%ERRORLEVEL%"\r\n'
                'pause\r\nexit /b %RESULT%\r\n'
            ).encode("ascii")
        instructions = (
            f"车金 {version} 新机完整测试包（仅供受控测试，不公开分发）\n\n"
            "完整解压到新文件夹，不在 ZIP 内直接运行。使用日常 Windows 用户普通双击，不要右键以管理员运行。"
            "若系统默认以管理员权限运行，引导核对当前桌面与安装账号一致后继续，不修改 UAC；不要换账号安装。\n"
            "01：双击 01-Install-WeChat.cmd，安装指定微信。安装器若自动打开微信，请从托盘正常退出。不要使用普通微信图标。\n"
            "02：双击 02-Prepare-WorkWeChat.cmd，在文件选择框选刚装好的 WeChat.exe。工具检查版本/32位、放入匹配 DLL、"
            "解压原 Worker 包，并根据本机路径及空闲端口生成配置和桌面 Work WeChat。受保护目录复制 DLL 时可能单独请求 UAC，"
            "Worker 本身不提权。不覆盖不同的同名 DLL，不清空原数据；检测到已有 Hook Worker 数据则停止，由运维处理。\n"
            "然后双击桌面 Work WeChat，按提供方提示输入你自己的 Hook 激活码，再扫码登录微信。激活码不写入配置或聊天。"
            "实际关闭微信的语音自动转文字。已激活过的同设备不保证再次提示激活码，不删除激活记录。\n"
            "03：保持工作微信打开，双击 03-Open-Worker.cmd；无需输入 Y。"
            "完成配置后工具打开 Worker；首次显示绑定页是正常结果。\n"
            "到打开 Worker 为止。不要点击开始接单；本工具不创建销售/Worker、不提供或复制绑定凭据。\n\n"
            "日常继续使用桌面 Work WeChat 和 CheJin Worker；不用输入命令、端口或路径。"
            "本机 profile.json 在 runtime/CheJinWorkerClient 内，不包含激活码、Token 或 API Key。\n"
            "如果失败：停在报错步骤，把完整提示交给运维；不要关防护、强杀进程、重置/删除微信聊天或 Worker 数据。"
            "本工具不卸载原微信，不覆盖已有不同 DLL；需要撤回新 DLL 时，先正常退出工作微信，保留本次文件并由运维指导移出。\n"
            "安装器及 DLL 是此前实机使用的固定原件，SHA-256 与私有发布记录一致；这不替代厂商来源或签名证明。\n"
            "Windows 首次激活、实际快捷方式参数/DLL加载/端口归属与 Worker 环境检查仍需本机逐步验收，不能把 Mac 封装当作实机通过。\n"
        )
        for name, data in extras.items():
            manifest["files"][name] = hashlib.sha256(data).hexdigest()
        if program:
            instructions = (
                f"车金 {version} 工作微信免安装新机试装包（受控测试，不公开上传）\n\n"
                "这是从已核验微信安装器提取的完整程序目录，保留根目录和 [3.9.10.16] 子目录结构，根目录已放好匹配 version.dll。"
                "未复制任何旧机器账号、聊天、绑定、激活状态。本引导不执行微信安装器、不主动写注册表；微信自身运行行为仍须实机确认。\n"
                "首次免安装新机实测仍待完成，不承诺仅凭文件齐全就已通过新机验收。\n\n"
                "1. 完整解压到短路径，例如 C:\\CheJinPortable；不要从ZIP内运行，配置完成后不要移动该文件夹。\n"
                "2. 普通双击 01-Prepare-WorkWeChat.cmd，不要主动以管理员运行或换账号安装。系统默认以管理员权限运行时，引导核对当前桌面与安装账号一致后继续，不修改UAC。工具核对程序文件、解压原Worker、选本机空闲端口并生成配置及桌面 Work WeChat。无需选择路径、复制DLL或输入命令。\n"
                "3. 双击桌面 Work WeChat（不要直接双击WeChat.exe或普通微信图标）。首次按提供方提示输入你自己的Hook激活码，再扫码登录微信。已激活设备可能不再提示；不要删除旧激活记录。\n"
                "4. 实际关闭微信的语音自动转文字，保持工作微信打开。\n"
                "5. 双击 02-Open-Worker.cmd，无需输入Y；出现按任意键继续则按一下。完成配置后打开Worker。\n"
                "6. 停在绑定页或工作台，不开始接单；账号和Worker由你自己创建。日常使用两个桌面快捷方式。\n\n"
                "发现已有Hook Worker数据会停止并保留；部分解压或文件不匹配也会停止。不要清空旧数据来过检查。"
                "遇到缺少运行库、启动失败、激活未出现等问题，保留完整报错交运维，不盲目安装其他版本，不关闭防护。\n"
                "需要撤回时先正常退出微信和Worker，保留本试装目录及新生成的本机配置供核对；不卸载其他微信、不删除个人聊天或许可证。\n"
                "微信参数来自同一份本机profile：StartPort=<配置端口>、ConnectType=http、RecvType=0。Windows实际快捷方式、组件加载、端口归属及Worker环境检查仍须逐项确认。\n"
            )
    preparation_entry = f"{switch_step:02d}-Prepare-New-WeChat.cmd" if setup else "Worker 目录内的 Prepare-New-WeChat.cmd"
    restore_entry = f"根目录 {restore_entry}" if setup else "Worker 目录内的 Restore-Original-WeChat.cmd"
    instructions += (
        "\n新安装 RDV：首次准备自动向后台申请；工具先保存本机申请编号及自动生成的申请凭证，"
        "再领取 RDV，保存成功才生成工作微信快捷方式。无需管理员发码或销售输入 RDV。"
        "申请凭证只用于恢复同一次分配，不是 Worker Token，不授予业务权限。\n"
        "断网或保存失败请保留原安装目录后重试，不复制其他电脑的 profile。"
        "日常启动和普通升级复用原配置，不自动补号或换号。"
        "新机验收额外核对配置、两个快捷方式生成入口和实际微信进程 RDV 一致。\n"
        f"重装继续用原微信：后台选择「延用微信」，绑定后登录原微信。仅当 Worker 提示「请恢复原微信配置」时，正常退出微信和 Worker，双击 {restore_entry}，再从桌面配套快捷方式登录原账号。首次安装不执行恢复入口。\n"
        f"\n更换为新微信号：先由后台在重置绑定时选择「换绑微信」，正常退出工作微信和 Worker，双击 {preparation_entry}。"
        "准备完成后打开桌面 Work WeChat 登录新账号，再打开 Worker 完成原绑定流程。RDV 自动准备，无需填写。"
        "原任务未安全收尾时会等待处理；不清数据、不强杀微信、不自动接单。失败时保留原目录，重新执行同一步骤。\n"
    )
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            archive.write(worker, f"worker/{worker.name}")
            if program:
                for path, name in program_files:
                    archive.write(path, name, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            else:
                archive.write(installer, f"wechat/{installer.name}")
                archive.write(dll, "hook/version.dll")
            for name, data in extras.items():
                archive.writestr(name, data)
            archive.writestr("bundle-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            archive.writestr("INSTALL-README.txt", instructions.encode("utf-8-sig"))
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-zip", required=True)
    parser.add_argument("--wechat-installer", required=True)
    parser.add_argument("--wechat-installer-sha256", required=True)
    parser.add_argument("--hook-dll", required=True)
    parser.add_argument("--hook-dll-sha256", required=True)
    parser.add_argument("--wechat-file-version", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--setup-guard", help="Validated read-only new-PC state classifier EXE")
    parser.add_argument("--new-pc-setup", help="Reviewed staged setup script; keeps the original Worker ZIP unchanged")
    parser.add_argument("--wechat-program-dir", help="Private extracted root/version program tree with pinned version.dll already present; Windows portability remains pending")
    args = parser.parse_args()
    output = assemble(args)
    print(json.dumps({"bundle": str(output), "sha256": sha256(output)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
