from pathlib import Path
root = Path.cwd()
client = root / 'worker-client'
a = Analysis([str(root/'ops/hook_component_maintenance/maintenance.py')],
    pathex=[str(client), str(client/'omniauto-rpa')],
    binaries=[], datas=[(str(root/'contracts/c2_contract_v3.json'),'contracts'),
                        (str(root/'contracts/hook_contract_v1.json'),'contracts')],
    hiddenimports=['apps.wechat_ai_customer_service.adapters.'+n for n in (
        'contract_rules','message_contract','read_settlement','send_interruption',
        'client_release_rules','hook_contract_rules')],
    excludes=['PySide6','chejin_worker_client.main','numpy','cv2','torch','paddle'],
    noarchive=False)
pyz=PYZ(a.pure)
exe=EXE(pyz,a.scripts,a.binaries,a.datas,[],name='CheJinHookMaintenance',
        console=True,upx=False,debug=False)
