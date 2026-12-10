"""Wire the verified 3.9 controller to server-owned task values and durable proof.

The caller owns the original UI lease and active task/account guards. Recovery
only delivers saved HTTP receipts; an attempted invitation is never clicked twice.
"""
import hashlib
from datetime import datetime, timezone
import json
import os
from threading import RLock
from pathlib import Path
from .atomic_json import atomic_json
from . import storage
from .models import Binding, Task, RpaResult
from .c1_receipts import AddFriendResultReceipts, confirmed_add_friend_result, settled_contact_not_found
from .transaction_outcomes import c1_stop_status
from .shared_rules import hook_contract_rules as rules
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.hook_c1_flow import InitializationStop, SubmitJournal, run_flow


def _save(path, value):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(path.parent,0o700)
    with path.open('x',encoding='utf-8') as stream:
        os.chmod(path,0o600)
        stream.write(rules.canonical(value));stream.flush();os.fsync(stream.fileno())


def invitation_proof(preparation, outcome, ui, journal):
    if (outcome.get('status')!='submitted_pending_recipient' or outcome.get('submit_attempted') is not True
            or outcome.get('submission_observation',{}).get('form_closed') is not True
            or outcome.get('field_verification',{}).get('mode') != 'remark_shortcode_only'
            or outcome.get('field_verification',{}).get('verified') is not True
            or not all(step in outcome.get('steps',[]) for step in ('verify_remark_shortcode','confirm_once'))):
        raise ValueError('HOOK_INVITE_SUBMISSION_UNCONFIRMED')
    events=getattr(ui,'clipboard_field_events',[])
    if len(events)!=2:
        raise ValueError('HOOK_FORMAL_CLIPBOARD_PROOF_MISSING')
    for event in events:
        if (type(event.get('copy_calls')) is not int or event['copy_calls']!=1
                or type(event.get('paste_calls')) is not int or event['paste_calls']!=1
                or event.get('clipboard_match') is not True
                or event.get('completion_guard_passed') is not True):
            raise ValueError('HOOK_FORMAL_CLIPBOARD_PROOF_MISSING')
    expected={name:hashlib.sha256(preparation[field].encode()).hexdigest()
        for name,field in [('greeting_sha256','verify_message'),('remark_sha256','remark_name')]}
    saved=json.loads(journal.path.read_text(encoding='utf-8'))
    if (saved.get('submit_attempted') is not True
            or any(saved.get(name)!=value for name,value in expected.items())):
        raise ValueError('HOOK_FORMAL_JOURNAL_MISMATCH')
    return {key:preparation[key] for key in ('self_wxid','account_epoch','process_generation','preparation_id')} | {
        **expected,'attempted_at':datetime.fromtimestamp(saved['time_utc'],timezone.utc).isoformat(),
        **({'local_attempted_at':datetime.fromtimestamp(saved['local_time_utc'],timezone.utc).isoformat()}
           if saved.get('clock_source')=='authenticated_backend_heartbeat' and 'local_time_utc' in saved else {}),
        'form_verified':True,'form_closed':True,
        'greeting_copy_calls':1,'greeting_paste_calls':1,'remark_copy_calls':1,'remark_paste_calls':1,
        'confirm_click_calls':1,'submit_journal_sha256':hashlib.sha256(journal.path.read_bytes()).hexdigest()}


class HookFormalC1:
    def __init__(self, client, credentials, private_root: Path, *, clock=None):
        self.client,self.credentials,self.private_root=client,credentials,private_root
        self.clock=clock

    def namespace(self, task_id):
        if not rules.identifier(task_id):raise ValueError('HOOK_TASK_ID_INVALID')
        return self.private_root/self.credentials.worker_id/task_id

    def prepare(self, task_id, token, account):
        path=self.namespace(task_id)/'preparation.json'
        if path.exists():raise ValueError('HOOK_FORMAL_RUN_ALREADY_PREPARED')
        # Durable proof precedes the first preparation request. Missing legacy
        # files are not proof that an interrupted UI never ran.
        _save(self.namespace(task_id)/'pre-ui.json', {
            'task_id':task_id, 'flow_id':task_id, 'lease_fencing_token':token,
            'worker_id':self.credentials.worker_id, 'client_instance_id':self.credentials.client_instance_id,
            **account, 'phase':'before_ui',
        })
        prep=self.client.prepare(self.credentials,task_id,token,account)
        if (prep.get('task_id')!=task_id or prep.get('lease_fencing_token')!=token
                or any(prep.get(key)!=value for key,value in account.items())
                or not rules.identifier(prep.get('preparation_id'))
                or not isinstance(prep.get('verify_message'),str)
                or prep.get('remark_name')!=prep.get('remark_code')
                or not (prep.get('primary_phone') or prep.get('wechat'))):
            raise ValueError('HOOK_FORMAL_PREPARATION_INVALID')
        _save(path,prep)
        return prep

    def execute_prepared(self, task_id, token, preparation, create_ui, *, resume=False):
        root=self.namespace(task_id)
        if preparation.get('task_id')!=task_id or preparation.get('lease_fencing_token')!=token:
            raise ValueError('HOOK_FORMAL_PREPARATION_IDENTITY_MISMATCH')
        if json.loads((root/'preparation.json').read_text(encoding='utf-8'))!=preparation:
            raise ValueError('HOOK_FORMAL_PREPARATION_CHANGED')
        checkpoint=root/'search-phone-not-found.json'
        resumed_steps=[]
        if resume:
            if not (checkpoint.exists() and preparation.get('primary_phone') and preparation.get('wechat')
                    and (root/'ui-started.json').is_file() and not (root/'wechat-search-started.json').exists()):
                raise ValueError('HOOK_FORMAL_PREVIOUS_ATTEMPT_REQUIRES_SETTLEMENT')
            step=rules.loads(checkpoint.read_bytes())
            if step!={"type":"phone","result":"not_found","cleanup":"search_empty_verified"}:
                raise ValueError('HOOK_CONTACT_SEARCH_CHECKPOINT_INVALID')
            resumed_steps=[step]
        if (any((root/name).exists() for name in ('outcome.json','submit-attempt.json','submission-proof.json'))
                or (not resume and (root/'ui-started.json').exists())):
            raise ValueError('HOOK_FORMAL_PREVIOUS_ATTEMPT_REQUIRES_SETTLEMENT')
        # Persist before constructing the UI too: a constructor failure must
        # not be mistaken for a definitely untouched WeChat session.
        if not resume:
            _save(root/'ui-started.json', {'task_id':task_id, 'lease_fencing_token':token})
        try:
            ui=create_ui()
        except InitializationStop as exc:
            # Native initialization guards precede all business input. Persist
            # their result through the same receipt/recovery path as run_flow;
            # never infer this from a missing journal or a diagnostic file.
            if any((root/name).exists() for name in ('submit-attempt.json', 'submission-proof.json')):
                raise ValueError('HOOK_INVITATION_OUTCOME_UNKNOWN_REQUIRES_SETTLEMENT') from exc
            _save(root/'outcome.json', exc.outcome)
            return exc.outcome
        journal=SubmitJournal(root/'submit-attempt.json', clock=self.clock)
        searches = [(kind, preparation.get(key)) for kind, key in (("phone", "primary_phone"), ("wechat", "wechat"))
                    if preparation.get(key)]
        steps = list(resumed_steps)
        for kind, query in searches[len(steps):]:
            if kind == "wechat" and steps:
                _save(root/'wechat-search-started.json', {"preparation_id":preparation["preparation_id"]})
            outcome = run_flow(ui, phone=query if kind == "phone" else "", wechat=query if kind == "wechat" else "",
                               verify_message=preparation["verify_message"], remark_name=preparation["remark_name"],
                               remark_code=preparation["remark_code"], journal=journal)
            result = "stopped_before_lookup" if outcome.get("search_stopped_before_lookup") is True else outcome["status"]
            steps.append({"type": kind, "result": result, "cleanup": outcome.get("cleanup")})
            if (outcome["status"] != "not_found" or outcome.get("cleanup") != "search_empty_verified"
                    or outcome.get("submit_attempted") is not False or outcome.get("guard_failures")
                    or journal.path.exists()):
                break
            _save(root/f"search-{kind}-not-found.json", steps[-1])
        outcome["search_steps"] = steps
        _save(root/'outcome.json',outcome)
        if outcome.get('status')!='submitted_pending_recipient':return outcome
        proof=invitation_proof(preparation,outcome,ui,journal)
        if preparation.get("search_protocol"):
            proof["search_steps"] = steps
        boundary_path = root/'native-invite-boundary.json'
        if boundary_path.exists():
            from .shared_rules import hook_history_rules
            boundary = rules.loads(boundary_path.read_bytes())
            hook_history_rules.invitation_boundary(boundary)
            if any(boundary[k] != preparation[k] for k in ('self_wxid','account_epoch','process_generation')):
                raise ValueError('HOOK_INVITE_NATIVE_BOUNDARY_INVALID')
            proof['native_invite_boundary'] = boundary
        # Reporting precision is optional; a stale clock must not lose the
        # original successful UI proof or introduce a second invitation.
        try:
            proof['submitted_at'] = (self.clock.now() if self.clock else datetime.now(timezone.utc)).isoformat()
        except Exception:
            pass  # Legacy bounded attempt-to-receipt interval remains available.
        _save(root/'submission-proof.json',proof)
        return {**outcome,'formal_submission_proof_saved':True}

    def settle(self, task_id, token):
        root=self.namespace(task_id)
        proof=json.loads((root/'submission-proof.json').read_text(encoding='utf-8'))
        prep=json.loads((root/'preparation.json').read_text(encoding='utf-8'))
        if prep.get('task_id')!=task_id or prep.get('lease_fencing_token')!=token:
            raise ValueError('HOOK_FORMAL_SETTLEMENT_IDENTITY_MISMATCH')
        saved=root/'backend-submission-receipt.json'
        if saved.exists():return json.loads(saved.read_text(encoding='utf-8'))
        response=self.client.submitted(self.credentials,task_id,token,proof)
        task=response.get('task',{})
        if task.get('id')!=task_id or task.get('status')!='completed' or task.get('result_code')!='invite_sent':
            raise ValueError('HOOK_FORMAL_SETTLEMENT_UNCONFIRMED')
        _save(saved,response)
        return response


class HookC1ResultReceipts(AddFriendResultReceipts):
    """Hook evidence adapter to the original C1 result/stop/settlement contract."""
    def __init__(self, runtime):
        self.runtime = runtime
        self._restart_recovery_lock = RLock()
        self._run_status_persistence_pending = True  # Confirm the server stop before replay.
        self.api = self

    _receipt_load = staticmethod(storage.load_c2_state)
    _receipt_save = staticmethod(storage.save_c2_state)

    def binding(self):
        runner = getattr(self.runtime, 'lifecycle_runner', None)
        if runner is not None:
            return runner.binding
        c = self.runtime.credentials
        saved = storage.load_binding()
        if saved and (saved.worker_id != c.worker_id or saved.client_instance_id != c.client_instance_id):
            raise ValueError('HOOK_C1_RECEIPT_IDENTITY_MISMATCH')
        return saved or Binding(c.worker_id, c.worker_token, c.client_instance_id, 'running')

    def set_run_status(self, status):
        runner = getattr(self.runtime, 'lifecycle_runner', None)
        if runner is not None:
            if not runner.set_run_status(status):
                raise ValueError('HOOK_C1_STOP_UNCONFIRMED')
            return
        # Headless formal runtime uses the same durable state and authenticated API.
        binding = self.binding()
        binding.run_status = 'faulted' if binding.run_status == 'faulted' else status
        storage.save_binding(binding)
        storage.request_runtime_pause()
        data = self.runtime.client.call(self.runtime.credentials, 'POST',
            f'/workers/{binding.worker_id}/run-status',
            {'client_instance_id': binding.client_instance_id, 'run_status': binding.run_status})
        if data.get('run_status') != binding.run_status:
            raise ValueError('HOOK_C1_STOP_UNCONFIRMED')

    def settle_task_failure(self, binding, receipt):
        return self._settle(receipt, 'fail', {k: receipt[k] for k in ('error_code', 'failure_step', 'failure_remark')})

    def settle_task_success(self, binding, receipt):
        return self._settle(receipt, receipt['result_code'].replace('_', '-'), {'remark': receipt['remark']})

    def _settle(self, receipt, endpoint, fields):
        root = self.runtime.c1.namespace(receipt['task_id'])
        if (root/'preparation.json').exists() and (root/'outcome.json').exists():
            prep = rules.loads((root/'preparation.json').read_bytes())
            outcome = rules.loads((root/'outcome.json').read_bytes())
            if prep.get("search_protocol") and outcome.get("search_steps"):
                fields["search_steps"] = outcome["search_steps"]
                # Replay the observation from the original UI attempt, including
                # after a lost settlement response. Never infer it from the code alone.
                if endpoint == "fail" and outcome.get("submit_attempted") is False and not (root/"submit-attempt.json").exists():
                    observation = outcome.get("direct_friend_observation", {})
                    if fields["error_code"] == "FRIEND_ADDED_WITHOUT_VERIFICATION" and observation.get("query_sha256"):
                        fields["contact_observation"] = {k: observation[k] for k in ("basis", "query_sha256")}
                    elif (fields["error_code"] == "INVITE_REMARK_UNCONFIRMED"
                          and outcome.get("invite_cancelled") is True
                          and outcome.get("cleanup") == "search_empty_verified"
                          and outcome.get("cancelled_query_sha256")):
                        fields["contact_observation"] = {"basis": "cancelled_before_submit",
                                                         "query_sha256": outcome["cancelled_query_sha256"]}
        value = self.runtime.client.call(self.runtime.credentials, 'POST',
            f"/tasks/{receipt['task_id']}/{endpoint}", {**fields, 'settlement_only': True},
            task_id=receipt['task_id'], flow_id=receipt['flow_id'], token=receipt['lease_fencing_token'])
        return Task.from_api(value)

    def stop_for_cleanup(self, outcome):
        if outcome.get('cleanup') == 'failed_preserve_business_outcome':
            self.set_run_status('faulted')

    def settle_saved(self, task):
        rt = self.runtime
        root = rt.c1.namespace(task['id'])
        prep = rules.loads((root/'preparation.json').read_bytes())
        outcome = rules.loads((root/'outcome.json').read_bytes())
        if (prep.get('task_id') != task['id'] or prep.get('lease_fencing_token') != task['lease_fencing_token']
                or any(prep.get(k) != rt.account[k] for k in ('self_wxid', 'account_epoch'))
                or outcome.get('submit_attempted') is not False or (root/'submit-attempt.json').exists()):
            raise ValueError('HOOK_C1_RECEIPT_IDENTITY_MISMATCH')
        success = outcome.get('status') == 'already_friend'
        raw_code = outcome.get('error_code')
        # These read-only failures can finish one task after verified cleanup.
        # Window, account, submit and recovery gates remain independent.
        task_local_steps = {'SEARCH_QUERY_UNCONFIRMED': 'query_verified_and_network_lookup',
                            'LOOKUP_RESULT_UNCONFIRMED': 'contact_result'}
        task_local_lookup = (raw_code in task_local_steps
            and outcome.get('status') == 'stopped'
            and outcome.get('steps', [])[-1:] == [task_local_steps[raw_code]]
            and outcome.get('cleanup') == 'search_empty_verified'
            and not outcome.get('guard_failures'))
        searches = outcome.get("search_steps") or [{"type": "phone"}]
        last_kind = searches[-1]["type"]
        query = prep.get("wechat" if last_kind == "wechat" else "primary_phone")
        not_found_code = ("CONTACTS_NOT_FOUND" if len(searches) == 2 else
                          "WECHAT_NOT_FOUND" if last_kind == "wechat" else "PHONE_NOT_FOUND")
        if (outcome.get("status") == "not_found" and last_kind == "phone" and prep.get("wechat")):
            # The phone result is known, but the second contact was never checked.
            not_found_code = "CONTACT_SEARCH_INTERRUPTED"
        direct_observation = outcome.get('direct_friend_observation', {})
        returned_to_main = (direct_observation.get('basis') == 'add_contact_returned_to_main_without_form'
            and bool(query)
            and direct_observation.get('query_sha256') == hashlib.sha256(query.encode()).hexdigest()
            and all(direct_observation.get(key) is True for key in
                    ('add_click_completed','contact_surface_closed','main_window_verified',
                     'search_empty_before_cleanup','chat_composer_verified'))
            and direct_observation.get('source_frames') in
                    (['header','header','lookup_chat'], ['header','search_empty','lookup_chat']))
        direct_friend = (outcome.get('status') == 'direct_friend'
            and raw_code == 'FRIEND_ADDED_WITHOUT_VERIFICATION'
            and (direct_observation.get('basis') == 'matching_chat_title_and_added_notice' or returned_to_main)
            and outcome.get('steps', [])[-1:] == ['invite_form_open']
            and outcome.get('cleanup') in {'search_empty_verified', 'failed_preserve_business_outcome'}
            # A later cleanup guard failure stops the device separately, but
            # must not erase the already observed business result/notification.
            and all(failure.get('phase') == 'cleanup' for failure in outcome.get('guard_failures', [])))
        observation = outcome.get('existing_friend_observation', {})
        local_contact = observation.get('basis') == 'local_contact_opened_chat'
        lookup_chat = ((observation.get('basis') == 'network_lookup_opened_chat'
                        or (local_contact and last_kind == 'wechat'))
            and bool(query)
            and observation.get('query_sha256') == hashlib.sha256(query.encode()).hexdigest()
            and all(observation.get(key) is True for key in
                    ('main_window_verified', 'search_empty_before_cleanup', 'chat_composer_verified'))
            and observation.get('source_frames', []) in
                    (['card', 'header', 'header', 'lookup_chat'],
                     ['card', 'header', 'search_empty', 'lookup_chat']))
        identity_read_failed = raw_code in {'EXISTING_CONTACT_NAME_UNRESOLVED', 'EXISTING_CHAT_NOT_CONFIRMED'}
        verified_friend_card = observation.get('basis') == 'contact_card_chat_button'
        guards_passed_before_cleanup = all(f.get('phase') == 'cleanup' for f in outcome.get('guard_failures', []))
        if success and local_contact:
            success = (lookup_chat and observation.get('chat_title_matches_contact') is True
                       and outcome.get('steps', [])[-1:] == ['contact_result'] and guards_passed_before_cleanup)
        existing_friend = (outcome.get('status') == 'existing_friend_unconfirmed'
            and (verified_friend_card or (lookup_chat and identity_read_failed and guards_passed_before_cleanup))
            and outcome.get('steps', [])[-1:] == ['contact_result']
            and outcome.get('cleanup') in {'search_empty_verified', 'failed_preserve_business_outcome'})
        verification = outcome.get('field_verification', {})
        remark_failure = (outcome.get('status') == 'remark_unconfirmed' and raw_code == 'INVITE_REMARK_UNCONFIRMED'
            and outcome.get('steps', [])[-1:] == ['verify_remark_shortcode']
            and (verification.get('copy_result') in {'mismatch', 'unconfirmed'}
                 or (verification.get('verified') is True and verification.get('confirm_target_unconfirmed') is True)))
        remark_cleanup_ok = (outcome.get('invite_cancelled') is True and outcome.get('cleanup') == 'search_empty_verified'
            and not outcome.get('guard_failures') and not outcome.get('cleanup_error_code'))
        code = ('INVITE_REMARK_UNCONFIRMED' if remark_failure and remark_cleanup_ok else
                'INVITE_REMARK_CLEANUP_FAILED' if remark_failure else
                not_found_code if outcome.get('status') == 'not_found' else
                'EXISTING_FRIEND_IDENTITY_UNCONFIRMED' if existing_friend else
                raw_code if task_local_lookup or direct_friend or c1_stop_status(raw_code) else 'WECHAT_UI_LAYOUT_UNRESOLVED')
        initialization_stopped = outcome.get('initialization_stopped') is True
        result = RpaResult(ok=success, result_code='already_friend' if success else None,
            error_code=None if success else code,
            failure_step='hook_c1_initialize' if initialization_stopped else 'hook_c1',
            message='客户已是好友' if success else
                '备注串码或提交按钮未核对通过，加好友申请未提交，请销售核对并跟进。' if remark_failure else
                '加好友尚未开始，窗口初始化检查未通过；原任务已记录失败，请恢复工作微信窗口并通过检查后再接单。' if initialization_stopped else
                '搜索号码未核对通过，本次未提交好友申请；搜索内容已清空，请核对后重新安排。' if code == 'SEARCH_QUERY_UNCONFIRMED' else
                '搜索结果待核对，本次未提交好友申请。' if code == 'LOOKUP_RESULT_UNCONFIRMED' else
                '点击添加后未出现验证页面；无法确认之前的好友关系，未备注短码、未启用自动回复，请销售人工核对。' if direct_friend else
                '已是好友，但客户身份未核对通过；本次任务已结束，未改备注、未新增自动回复托管，请销售人工核对。' if existing_friend else
                '手机号查无，未能安全切换到微信号；请核对原任务。' if code == 'CONTACT_SEARCH_INTERRUPTED' else
                '手机号和微信号均查无此人，未发送好友申请，请核对联系方式。' if code == 'CONTACTS_NOT_FOUND' else
                '微信号查无此人，未发送好友申请。' if code == 'WECHAT_NOT_FOUND' else
                '手机号查无此人，未发送好友申请。' if code == 'PHONE_NOT_FOUND' else
                '加好友未提交；原始结果已保留')
        if (existing_friend and verified_friend_card and outcome.get('cleanup') == 'search_empty_verified'
                and (not identity_read_failed or not guards_passed_before_cleanup)):
            # Preserve the device stop for the original technical error while
            # settling this customer as requiring friend identity verification.
            self.set_run_status(c1_stop_status(raw_code) or 'faulted')
        self.stop_for_cleanup(outcome)
        return self._settle_result(task, result, kind='success' if success else 'failure')

    def settle_before_ui(self, task):
        rt=self.runtime
        root=rt.c1.namespace(task['id'])
        intent=root/'pre-ui.json'
        if (not intent.exists() or any((root/name).exists() for name in
                ('ui-started.json','submit-attempt.json','submission-proof.json','outcome.json'))):
            raise ValueError('HOOK_INVITATION_RECOVERY_REQUIRES_ORIGINAL_EVIDENCE')
        saved=rules.loads(intent.read_bytes())
        expected={'task_id':task['id'],'flow_id':rt.active_flow_id,
            'lease_fencing_token':task['lease_fencing_token'],
            'worker_id':rt.credentials.worker_id,'client_instance_id':rt.credentials.client_instance_id,
            **{k:rt.account[k] for k in ('self_wxid','account_epoch')},'phase':'before_ui'}
        if any(saved.get(k)!=v for k,v in expected.items()):
            raise ValueError('HOOK_C1_RECEIPT_IDENTITY_MISMATCH')
        return self._settle_result(task, RpaResult(ok=False,error_code='WORKER_INTERRUPTED',
            failure_step='hook_c1_prepare',message='加好友准备已中断；确认尚未操作微信，按原任务结算'),kind='failure')

    def _settle_result(self, task, result, *, kind):
        binding = self.binding()
        self._save_add_friend_result(binding, Task.from_api(task), result, kind=kind)
        settled = self._deliver_add_friend_result(binding, task['id'])
        if settled is None:
            receipt=self._receipt_load(self._inflight_finish_receipt_key(task['id']))[f'task_{kind}']
            # native-work is an inventory summary, not a full result receipt.
            # After a crash between result confirmation and finish, re-read the
            # same idempotent settlement instead of rejecting its missing fields.
            settled = (self.settle_task_success(binding, receipt) if kind == 'success'
                       else self.settle_task_failure(binding, receipt))
            if not confirmed_add_friend_result(settled,receipt,kind):
                raise ValueError('HOOK_C1_TERMINAL_TASK_CONFIRMATION_REQUIRED')
        # The transient finish journal is consumed after the backend confirms
        # finish. Keep the verified result fields needed to age the task visuals.
        if ((settled.status, settled.result_code) == ('completed', 'already_friend') or
                settled_contact_not_found(settled.status, settled.error_code)):
            key = f'{kind}_receipt'
            proof = {name: settled.raw.get(name) for name in ('id', 'status', 'result_code', 'error_code', key)}
            path = self.runtime.c1.namespace(task['id'])/'backend-result-receipt.json'
            if path.exists():
                if rules.loads(path.read_bytes()) != proof:
                    raise ValueError('HOOK_C1_RECEIPT_IDENTITY_MISMATCH')
            else:
                atomic_json(path, proof)
        return settled.raw
