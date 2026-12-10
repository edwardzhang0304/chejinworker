"""Synthetic OCR/native boundaries; does not replace Windows acceptance."""
import copy
from unittest.mock import Mock
import pytest
from PIL import Image, ImageDraw
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def row(text, top, left=100, confidence=.99):
    return dict(text=text, top=top, bottom=top+18, left=left, right=left+160, confidence=confidence)


def chat_image(size, divider=65):
    image = Image.new('RGB', size, '#f5f5f5')
    ImageDraw.Draw(image).line((0, divider, size[0]-1, divider), fill='#e7e7e7')
    return image


def observations(name='合成客户', wrapped=False):
    names = [row(name, 28)] if not wrapped else [row(name[:3], 28), row(name[3:], 50)]
    card = f.Frame(Image.new('RGB', (280,188)), names, 'card')
    notice = '你已添加了'+name+'，现在可以开始聊天了。'
    body = [row(notice, 120)] if not wrapped else [row(notice[:-2],120), row(notice[-2:],142)]
    chat = f.Frame(chat_image((760,520)), [row(name, 25), *body], 'direct_friend_chat', search_bounds=[83,31,320,62])
    return card, {'bounds':[85,132,195,164]}, chat


@pytest.mark.parametrize('wrapped', [False, True])
def test_full_title_and_wrapped_notice(wrapped):
    assert f.direct_friend_chat_verified(*observations('合成测试长昵称', wrapped))


@pytest.mark.parametrize('change', ['wrong_title', 'wrong_notice', 'no_notice', 'low_confidence', 'duplicate_title', 'only_sidebar'])
def test_missing_or_conflicting_identity_never_means_direct_friend(change):
    card, button, chat = observations()
    if change == 'wrong_title': chat.rows[0]['text'] = '其他客户'
    if change == 'wrong_notice': chat.rows[1]['text'] = '你已添加了其他客户，现在可以开始聊天了。'
    if change == 'no_notice': chat.rows = chat.rows[:1]
    if change == 'low_confidence': chat.rows[1]['confidence'] = .5
    if change == 'duplicate_title': chat.rows.append(copy.deepcopy(chat.rows[0]))
    if change == 'only_sidebar': chat.rows[0]['top'] = 110
    assert not f.direct_friend_chat_verified(card, button, chat)


def direct_ui():
    ui = ReplayUI()
    card, button, chat = observations()
    # Exercise the real native transition timeout + its read-only confirmation.
    native = object.__new__(f.NativeUI)
    native.main = 11; native.current = 22; native.invite_visible_windows = {11,22}
    native.ops = Mock(); native.ops.win32gui.GetForegroundWindow.return_value = 11
    native._guard_main_window = Mock(); native.guard = Mock(); native.capture = Mock(return_value=chat)
    from unittest.mock import patch
    def transition(*args):
        # Deadline has elapsed: no new dialog has been observed. No real sleeps.
        with patch.object(f.time, 'monotonic', side_effect=[0,6]):
            return native.select_invite_dialog(card, button)
    ui.select_invite_dialog = transition
    return ui, native


@pytest.mark.parametrize('cleanup', [True, False])
def test_direct_friend_never_types_remark_or_confirms(tmp_path, cleanup):
    ui, native = direct_ui(); ui.cleanup = cleanup
    journal = f.SubmitJournal(tmp_path/'submit.json')
    result = f.run_flow(ui, phone='13800000051', verify_message='您好我是测试销售',
        remark_name='CJH5N28', remark_code='CJH5N28', journal=journal)
    assert result['status'] == 'direct_friend'
    assert result['error_code'] == 'FRIEND_ADDED_WITHOUT_VERIFICATION'
    assert not result['submit_attempted'] and not result['ai_admission'] and not result['delivery_confirmed']
    assert not journal.path.exists()
    assert ui.actions == ['focus_main_search', 'network_lookup', 'open_invite_form', 'search_cleanup']
    assert set(ui.texts) == {'query'}
    assert result['cleanup'] == ('search_empty_verified' if cleanup else 'failed_preserve_business_outcome')
    native.capture.assert_called_once_with('direct_friend_chat')
    native.ops.win32api.mouse_event.assert_not_called()


def test_no_form_and_unverified_chat_still_stop(tmp_path):
    ui, native = direct_ui(); native.capture.return_value.rows = []
    result = f.run_flow(ui, phone='13800000051', verify_message='您好我是测试销售',
        remark_name='CJH5N28', remark_code='CJH5N28', journal=f.SubmitJournal(tmp_path/'submit.json'))
    assert result['error_code'] == 'INVITE_FORM_WINDOW_NOT_FOUND'
    assert result['cleanup'] == 'deferred_invite_dialog_unconfirmed'
    assert 'search_cleanup' not in ui.actions


@pytest.mark.parametrize('header_name,expected', [('合成客户', True), ('另一位客户', False)])
def test_chat_body_cannot_supply_or_contradict_a_card_identity(header_name, expected):
    card, button, chat = observations()
    chat.image = chat_image(chat.image.size, divider=61)
    chat.rows[0]['text'] = header_name
    # The top of this box touches the separator. Its text equals the card name.
    chat.rows.append(row('合成客户', 61))
    assert f.direct_friend_chat_verified(card, button, chat) is expected


@pytest.mark.parametrize('label', ['direct_friend_chat', 'lookup_chat'])
def test_chat_observations_isolate_title_history_and_composer(monkeypatch, label):
    from apps.wechat_ai_customer_service.adapters import wechat_win32_ocr_sidecar as sidecar
    image = chat_image((764, 740), divider=61)
    ImageDraw.Draw(image).line((0, 595, 763, 595), fill='#e7e7e7')
    chat = f.Frame(image, [], label, search_bounds=[66, 25, 256, 50])
    card, button, _ = observations('目标客户')
    regions = f.chat_observation_regions(chat)
    seen = []

    def recognize(crop, purpose, **kwargs):
        name = purpose.removeprefix('test_')
        seen.append(name)
        bounds = regions[name]
        assert crop.size == (bounds[2] - bounds[0], bounds[3] - bounds[1])
        if name == 'chat_header_bounds':
            return [row('原聊天', 6, 25)]
        if name == 'input_panel_bounds':
            return [row('发送(S)', 105, 580),
                    row('你已添加了目标客户，现在可以开始聊天了。', 10)]
        # History at the very first pixel of the message viewport.
        return [row('目标客户', 0)]

    monkeypatch.setattr(sidecar, 'run_ocr_traced', recognize)
    chat.rows = sidecar.recognize_chat_regions(image, regions, purpose='test', source='test')
    assert len(seen) == len(set(seen)) == 3
    assert f.lookup_chat_visible(chat)
    assert [r['text'] for r in f.chat_header(chat).rows] == ['原聊天']
    assert not f.direct_friend_chat_verified(card, button, chat)
    f.chat_header(chat).rows[0]['text'] = '目标客户'
    assert not f.direct_friend_chat_verified(card, button, chat)  # notice in draft
    f.chat_header(chat).rows[0]['top'] = regions['chat_header_bounds'][1]
    assert f.chat_header(chat) is None  # cropped nickname cannot prove identity
