"""Real C1 flow, copy verification, server settlement, sales notification and next task."""
import ctypes
import sys
from types import SimpleNamespace

import pytest

from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as flow
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import field_value_readback as readback
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI
from apps.wechat_ai_customer_service.tests.test_invite_field_readback import Clipboard
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_direct_friend_http import events, sales_notifications
from test_hook_existing_friend_http import assert_next_customer, saved_task


class RemarkUI(ReplayUI):
    copy_remark_once = flow.NativeUI.copy_remark_once
    cancel_invite = flow.NativeUI.cancel_invite

    def __init__(self, clipboard, case, monkeypatch):
        super().__init__()
        self.case = case
        self.clipboard = clipboard
        self.clipboard_field_events = []
        self.copies = 0
        self.pid = 47
        self.main, self.contact_surface, self.current = 11, 33, 22
        self.ops = SimpleNamespace(win32gui=SimpleNamespace(GetAncestor=lambda handle, kind: self.dialog,
            ClientToScreen=lambda handle, pt: pt, PostMessage=self.close_window),
            win32con=SimpleNamespace(VK_CONTROL=17, WM_CLOSE=16), require_active_ui_action_budget=lambda name: None,
            win32process=SimpleNamespace(GetWindowThreadProcessId=lambda owner: (1, self.pid)),
            hotkey=self.hotkey)
        monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(user32=SimpleNamespace(
            GetGUIThreadInfo=self.gui_thread_info)), raising=False)

    def click(self, frame, field, action):
        super().click(frame, field, action)
        if action == 'focus_remark_readback':
            self.dialog = frame.hwnd
            self.caret = [value+offset for value, offset in zip(field['point'], frame.origin)]

    def gui_thread_info(self, thread, pointer):
        info = pointer._obj
        info.caret = info.focus = 22
        info.rect.left, info.rect.top = self.caret
        if self.case == 'focus_changed':
            info.rect.top = 0
        info.rect.bottom = info.rect.top + 8
        return True

    def hotkey(self, modifier, key):
        assert self.last == 'focus_remark_readback'
        if key == ord('C'):
            self.copies += 1
            if self.case != 'stale':
                self.clipboard.sequence += 1
                self.clipboard.text = self.texts['remark']

    def replace(self, frame, text):
        super().replace(frame, text)
        if frame.name == 'fields':
            # The original write clipboard still holds the expected value, even
            # when the actual edit control contains something different.
            self.clipboard.text = text
            self.clipboard_field_events.append(dict(copy_calls=1, paste_calls=1,
                clipboard_match=True, completion_guard_passed=True))
            if self.last == 'focus_remark' and self.case not in {'misread', 'no_confirm_text'}:
                self.texts['remark'] = text.replace('CJ', 'CI', 1)

    def capture(self, name):
        frame = super().capture(name)
        if name in ('fields', 'fields_filled'):
            frame.hwnd = self.current
        if name == 'fields_filled':
            row = next(r for r in frame.rows if 192 < r['top'] < 235)
            row.update(text=row['text'].replace('CJ', 'CI', 1), confidence=.947991)
            if self.case == 'field_unconfirmed':
                next(r for r in frame.rows if r['text'] == '备注名')['confidence'] = 0
            if self.case == 'no_form_text':
                frame.rows = []
            if self.case == 'no_confirm_text':
                frame.rows = [r for r in frame.rows if r['text'] != '确定']
        return frame

    def close_window(self, handle, message, wparam, lparam):
        assert (handle, message, wparam, lparam) == (22, 16, 0, 0)
        self.last = 'cancel_unsubmitted_invite'
        self.actions.append(self.last)

    def _wait_dialog_closed(self):
        assert self.last == 'cancel_unsubmitted_invite'
        return self.case != 'cancel_failed'


@pytest.mark.parametrize('case', ['misread', 'wrong', 'stale', 'focus_changed', 'field_unconfirmed',
                                  'no_form_text', 'no_confirm_text', 'cancel_failed', 'cleanup_failed'])
def test_clipboard_fallback_to_task_completion(identity_client, lab, tmp_path, sales_notifications, monkeypatch, case):
    clipboard = Clipboard()
    monkeypatch.setitem(sys.modules, 'win32clipboard', SimpleNamespace())
    monkeypatch.setattr(readback, '_TextClipboard', lambda cb, gui: clipboard)
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    ui = RemarkUI(clipboard, case, monkeypatch)
    ui.cleanup = case != 'cleanup_failed'
    result = rt.invite(task, lambda prep, guard: ui)
    report = result['outcome']
    root = rt.c1.namespace(task['id'])
    field_unavailable = case in {'focus_changed', 'field_unconfirmed', 'no_form_text'}
    assert ui.copies == (0 if field_unavailable else 1) and not report['delivery_confirmed']
    if case == 'misread':
        assert report['field_verification']['copy_result'] == 'match'
        assert ui.actions.count('confirm_invite_once') == 1
        assert 'cancel_unsubmitted_invite' not in ui.actions
        assert report['formal_submission_proof_saved'] and (root/'submit-attempt.json').exists()
        assert (root/'backend-submission-receipt.json').exists()
        assert not sales_notifications.send_text_message.called
    else:
        if case == 'no_confirm_text':
            assert report['field_verification']['copy_result'] == 'match'
            assert report['field_verification']['confirm_target_unconfirmed']
        else:
            assert report['field_verification']['copy_result'] == ('unconfirmed' if case == 'stale' or field_unavailable else 'mismatch')
        assert not report['submit_attempted'] and not (root/'submit-attempt.json').exists()
        assert 'confirm_invite_once' not in ui.actions and ui.actions.count('cancel_unsubmitted_invite') == 1
        safe = case in {'wrong', 'stale', 'no_confirm_text'} or field_unavailable
        code = 'INVITE_REMARK_UNCONFIRMED' if safe else 'INVITE_REMARK_CLEANUP_FAILED'
        assert saved_task(w, task) == ('failed', None, code, 'running' if safe else 'faulted', {})
        sale_event, = events(task['id'])
        assert sale_event.extra_metadata['notify_status'] == 'succeeded'
        sales_notifications.send_text_message.assert_called_once()
        assert '好友申请未提交' in sales_notifications.send_text_message.call_args.args[1]
        if not safe:
            return
    assert report['cleanup'] == 'search_empty_verified'
    assert_next_customer(rt, w, task['id'])
