import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile
import pytest

spec=importlib.util.spec_from_file_location('bundle',Path(__file__).parents[1]/'formal_release/assemble_hook_new_pc_bundle.py')
bundle=importlib.util.module_from_spec(spec);spec.loader.exec_module(bundle)


def inputs(tmp_path):
    worker=tmp_path/'worker.zip'
    with zipfile.ZipFile(worker,'w') as z:
        for n in ('CheJinWorkerClient.exe','CheJinUpdater.exe','start-hook.ps1','Setup-CheJin-Hook.cmd','Prepare-New-WeChat.cmd','Restore-Original-WeChat.cmd'):
            z.writestr('CheJinWorkerClient/'+n,b'synthetic')
        z.writestr('CheJinWorkerClient/update-package-manifest.json',json.dumps({'version':'0.10.35','transport':'hook','files':{}}))
    installer=tmp_path/'wechat.exe';installer.write_bytes(b'synthetic installer')
    dll=tmp_path/'version.dll';dll.write_bytes(b'synthetic component')
    setup=tmp_path/'setup.ps1';setup.write_text('synthetic bootstrap')
    guard=tmp_path/'CheJinSetupGuard.exe';guard.write_bytes(b'synthetic classifier')
    return argparse.Namespace(worker_zip=str(worker),wechat_installer=str(installer),wechat_installer_sha256=bundle.sha256(installer),
        hook_dll=str(dll),hook_dll_sha256=bundle.sha256(dll),wechat_file_version='3.9.10.16',new_pc_setup=str(setup),
        setup_guard=str(guard),wechat_program_dir=None,output_dir=str(tmp_path/'output'))


def test_guard_is_included_and_hash_bound_worker_unchanged(tmp_path):
    args=inputs(tmp_path);original=Path(args.worker_zip).read_bytes()
    result=bundle.assemble(args)
    with zipfile.ZipFile(result) as z:
        manifest=json.loads(z.read('bundle-manifest.json'))
        assert z.read('worker/worker.zip')==original
        assert b'Prepare-New-WeChat.cmd' in z.read('04-Prepare-New-WeChat.cmd')
        assert manifest['files']['CheJinSetupGuard.exe']==hashlib.sha256(z.read('CheJinSetupGuard.exe')).hexdigest()


def test_staged_bundle_cannot_omit_guard(tmp_path):
    args=inputs(tmp_path);args.setup_guard=None
    with pytest.raises(ValueError,match='requires the validated'):
        bundle.assemble(args)

@pytest.mark.parametrize('name',['profile.json','rdv-application.json','rdv-profile.pending.json','worker_client.sqlite3'])
def test_generic_package_rejects_per_device_allocation(tmp_path,name):
    args=inputs(tmp_path)
    with zipfile.ZipFile(args.worker_zip,'a') as z:
        z.writestr('CheJinWorkerClient/'+name,'synthetic private installation')
    with pytest.raises(ValueError,match='per-device'):
        bundle.worker_identity(Path(args.worker_zip))


@pytest.mark.parametrize("portable", [False, True])
def test_original_wechat_root_entry_delegates_and_is_hash_bound(tmp_path, portable):
    args = inputs(tmp_path)
    if portable:
        program = tmp_path / "program"
        (program / "[3.9.10.16]").mkdir(parents=True)
        (program / "WeChat.exe").write_bytes(b"synthetic exe")
        (program / "[3.9.10.16]" / "WeChatWin.dll").write_bytes(b"synthetic program")
        (program / "version.dll").write_bytes(Path(args.hook_dll).read_bytes())
        args.wechat_program_dir = str(program)
    original = Path(args.worker_zip).read_bytes()
    with zipfile.ZipFile(bundle.assemble(args)) as archive:
        entry = ("04" if portable else "05") + "-Restore-Original-WeChat.cmd"
        wrapper = archive.read(entry)
        assert wrapper == (b'@echo off\r\ncall "%~dp0runtime\\CheJinWorkerClient\\Restore-Original-WeChat.cmd"\r\nexit /b %ERRORLEVEL%\r\n')
        manifest = json.loads(archive.read("bundle-manifest.json"))
        assert manifest["files"][entry] == hashlib.sha256(wrapper).hexdigest()
        assert archive.read("worker/worker.zip") == original
        instructions = archive.read("INSTALL-README.txt").decode("utf-8-sig")
        assert entry in instructions
        assert "仅当 Worker 提示「请恢复原微信配置」时" in instructions
        assert "首次安装不执行恢复入口" in instructions
        assert ("03" if portable else "04") + "-Prepare-New-WeChat.cmd" in archive.namelist()
