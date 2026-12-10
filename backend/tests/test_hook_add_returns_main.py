"""Post-add file-helper return: real controller/guards/HTTP/recovery, synthetic desktop."""
import copy
import itertools
import time
import threading
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_direct_friend_http import sales_notifications, assert_terminal, events
from test_hook_lookup_chat_http import next_customer
from test_hook_lookup_native_http import NativeResultUI, row
from test_hook_existing_friend_http import saved_task
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
from chejin_worker_client.api import ApiError
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.models import Binding
from app.services import friend_task_notification as notice


class AddReturnsMainUI(NativeResultUI):
    def __init__(self, prep, root, *, problem=None, old=False):
        super().__init__(prep, root, surface='popup_card')
        self.problem, self.old = problem, old
        self.chat.rows[0]['text'] = '文件传输助手'

    def grab(self, bounds):
        label = self.native.guard_operation.removeprefix('capture:')
        if label == 'direct_friend_chat':
            from PIL import Image
            self.sample = copy.deepcopy(self.chat)
            self.sample.rows = self.sample.rows[:1]
            return Image.new('RGB',(bounds[2]-bounds[0],bounds[3]-bounds[1]),'white')
        return super().grab(bounds)

    def click(self, frame, target, action):
        super().click(frame,target,action)
        if action != 'open_invite_form':return
        # The real NativeUI click above sets add_contact_click_completed.
        b = self.boundary
        b.foreground = b.hit = 11
        b.gui.IsWindowVisible = lambda h: h == 11 or self.problem == 'card_visible'
        self.header = copy.deepcopy(self.frames['header'])
        if self.problem == 'query_retained':
            self.header = copy.deepcopy(self.frames['lookup'])
            self.header.rows = [r for r in self.header.rows if r['top'] < 90]
        if self.problem == 'no_composer':self.chat.rows = self.chat.rows[:1]
        if self.problem == 'foreign_window':
            b.foreground = b.hit = 33
            b.ops.win32process.GetWindowThreadProcessId = lambda h:(1,123 if h==33 else 99)
        if self.problem == 'account_warning':
            self.chat.rows = [row('安全验证',25,25)]
        if self.problem == 'no_click':self.native.add_contact_click_completed = False

    def select_invite_dialog(self, card, button):
        # Accelerate only the bounded transition observation. All native guards,
        # screenshots, OCR classification and input guards remain real code.
        tick = itertools.count(time.monotonic(),.2)
        with patch.object(f.time,'monotonic',side_effect=lambda:next(tick)), patch.object(f.time,'sleep'):
            if self.old:
                with patch.object(self.native,'add_returned_to_main',return_value=None):
                    return self.native.select_invite_dialog(card,button)
            result = self.native.select_invite_dialog(card,button)
        if result == 'add_returned_to_main':
            self.add_return_observation = self.native.add_return_observation
        return result

    def clear_search(self):
        self.actions.append('search_cleanup')
        self.native.guard_phase = 'cleanup'
        if self.problem == 'cleanup_focus':self.boundary.foreground = 33
        self.native.clear_search()


@pytest.mark.parametrize('old',[False,True])
def test_post_add_file_helper_return_and_next_customer(identity_client,lab,tmp_path,sales_notifications,old):
    w,task,rt = runtime_for(identity_client,lab,tmp_path); instances=[]
    def factory(prep,guard):
        ui=AddReturnsMainUI(prep,tmp_path/'native',old=old);instances.append(ui);return ui
    try:
        result=rt.invite(task,factory);ui=instances[0]
        if old:
            assert result['outcome']['error_code']=='INVITE_FORM_WINDOW_NOT_FOUND'
            assert saved_task(w,task)[3]=='faulted'
            assert sales_notifications.send_text_message.call_count==0
            return
        assert result['outcome']['direct_friend_observation']['basis']=='add_contact_returned_to_main_without_form'
        assert result['outcome']['cleanup']=='search_empty_verified'
        assert_terminal(w,task)
        assert set(ui.texts)=={'query'}
        assert ui.actions==['focus_main_search','network_lookup','open_invite_form','search_cleanup']
        assert not (rt.c1.namespace(task['id'])/'submit-attempt.json').exists()
        assert sales_notifications.send_text_message.call_count==1
        assert '人工核对添加结果' in sales_notifications.send_text_message.call_args.args[1]
        next_customer(rt,w,task['id'])
        notice.recover_once(adapter=sales_notifications)
        assert sales_notifications.send_text_message.call_count==1
    finally:
        for ui in instances:ui.close()


@pytest.mark.parametrize('problem',['card_visible','query_retained','no_composer','foreign_window','no_click','account_warning','cleanup_focus'])
def test_uncontrolled_surface_still_stops(identity_client,lab,tmp_path,sales_notifications,problem):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    def factory(prep,guard):
        ui=AddReturnsMainUI(prep,tmp_path/'native',problem=problem);instances.append(ui);return ui
    try:
        result=rt.invite(task,factory)
        assert saved_task(w,task)[3] in {'faulted','paused'}
        assert not result['outcome']['submit_attempted']
        assert 'remark' not in instances[0].texts
        assert sales_notifications.send_text_message.call_count==(1 if problem=='cleanup_focus' else 0)
    finally:
        for ui in instances:ui.close()


@pytest.mark.parametrize('endpoint',['/fail','/inflight-flow/finish'])
def test_post_add_receipt_loss_recovers_without_ui_or_duplicate_notice(identity_client,lab,tmp_path,sales_notifications,monkeypatch,endpoint):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    original=HookFormalClient.call
    def lost(self,*args,**kwargs):
        result=original(self,*args,**kwargs)
        if args[2].endswith(endpoint):raise ApiError('HOOK_BACKEND_NETWORK_FAILED','synthetic lost response',0)
        return result
    def factory(prep,guard):
        ui=AddReturnsMainUI(prep,tmp_path/'native');instances.append(ui);return ui
    try:
        with monkeypatch.context() as m:
            m.setattr(HookFormalClient,'call',lost)
            with pytest.raises(ApiError):rt.invite(task,factory)
        before=list(instances[0].actions)
        fresh=HookFormalRuntime(rt.client,rt.credentials,rt.gateway,rt.prepared,rt.private_root)
        fresh.prepared.account=fresh.heartbeat(passive=True)
        runner=SimpleNamespace(binding=Binding(w['id'],w['worker_token'],w['instance'],'running'),
            stop_event=threading.Event(),api=SimpleNamespace(),current_task=None)
        services=SimpleNamespace(connection=SimpleNamespace(prepared=fresh.prepared,gateway=fresh.gateway),
            _credentials=fresh.credentials,startup_window_ready_for=lambda _:False)
        dispatcher=HookBusinessDispatcher(rt.client,rt.private_root,None,None,automatic_transcription_disabled=lambda:True)
        dispatcher.runtime=fresh
        dispatcher.tick(runner,services)
        assert_terminal(w,task)
        assert before==instances[0].actions
        assert sales_notifications.send_text_message.call_count==1
        assert len(events(task['id']))==1
        del fresh.lifecycle_runner
        next_customer(fresh,w,task['id'])
    finally:
        for ui in instances:ui.close()
