"""Synthetic card-then-chat compatibility branch, not field lookup evidence.

The recorded existing-friend search opens chat directly; that distinct surface
is covered by test_hook_lookup_chat. These fixtures cannot certify Windows UAT.
"""
import copy
from unittest.mock import Mock
import pytest
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.c1_layout import main_regions
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import chat_image, row


class ExistingFriendUI(ReplayUI):
    """No replacement of identity verification: run NativeUI's real method.

    OCR rows stand in for recognition on Windows, projected through the actual
    production crop. A name at x325 must not lose its beginning at x381.
    """
    def __init__(self, *, name='合成客户', title=None, wrapped=False, confidence=.99,
                 duplicate=False, phone='13800000051'):
        super().__init__()
        self.kind = 'already_friend'
        card = self.frames['card']
        button = next(r for r in card.rows if r['text'] == '添加到通讯录')
        names = [row(name, 28)] if not wrapped else [row(name[:3], 28), row(name[3:], 50)]
        card.rows = [*names, button]
        for item in self.frames['lookup'].rows:
            item['text'] = item['text'].replace('13800000051', phone)
        self.title_rows = [row(name if title is None else title, 25, left=325, confidence=confidence)]
        if duplicate:
            self.title_rows.append(copy.deepcopy(self.title_rows[0]))
        self.native = object.__new__(f.NativeUI)
        self.native.main = self.native.current = 11
        self.native.ops = Mock()
        self.native.ops.win32gui.GetForegroundWindow.return_value = 11
        self.native.guard = self.guard  # Native window/account checks are simulated.
        self.native.capture = self.capture_title
        self.after_capture = lambda: None

    def capture_title(self, label):
        assert label == 'chat_header'
        self.captures.append(label)
        left, top, right, bottom = self.native._bounds(label, 1060, 740)
        rows = [{**r, 'left':r['left']-left, 'right':r['right']-left,
                 'top':r['top']-top, 'bottom':r['bottom']-top}
                for r in self.title_rows if left <= r['left'] < r['right'] <= right
                and top <= r['top'] < r['bottom'] <= bottom]
        self.after_capture()
        return f.Frame(chat_image((right-left, bottom-top)), rows, label, search_bounds=[83,31,320,62])

    def existing_chat_verified(self, card, button):
        return self.native.existing_chat_verified(card, button)


def execute(ui, tmp_path):
    return f.run_flow(ui, phone='13800000051', verify_message='合成申请语',
        remark_name='CJH5N28', remark_code='CJH5N28', journal=f.SubmitJournal(tmp_path/'submit.json'))


@pytest.mark.parametrize('wrapped', [False, True])
def test_existing_friend_real_name_verification_and_cleanup(tmp_path, wrapped):
    ui = ExistingFriendUI(name='合成测试客户', wrapped=wrapped)
    result = execute(ui, tmp_path)
    assert result['status'] == 'already_friend'
    assert result['cleanup'] == 'search_empty_verified'
    assert ui.captures == ['header','lookup','card','chat_header']
    assert ui.actions == ['focus_main_search','network_lookup','open_existing_chat','search_cleanup']
    assert set(ui.texts) == {'query'}
    assert not result['submit_attempted'] and not result['ai_admission']
    assert not (tmp_path/'submit.json').exists()


@pytest.mark.parametrize('case', ['wrong_title','truncated_title','low_confidence','duplicate_title'])
def test_unconfirmed_identity_ends_customer_attempt_without_false_success(tmp_path, case):
    kwargs = {'wrong_title':{'title':'其他客户'}, 'truncated_title':{'title':'客户'},
              'low_confidence':{'confidence':.5}, 'duplicate_title':{'duplicate':True}}[case]
    ui = ExistingFriendUI(**kwargs)
    result = execute(ui, tmp_path)
    assert result['status'] == 'existing_friend_unconfirmed'
    assert result['error_code'] == 'EXISTING_CHAT_NOT_CONFIRMED'
    assert result['cleanup'] == 'search_empty_verified'
    assert result['existing_friend_observation']['basis'] == 'contact_card_chat_button'
    assert not result['submit_attempted'] and not result['ai_admission']
    assert ui.actions.count('open_existing_chat') == 1
    assert ui.captures.count('chat_header') == 1


@pytest.mark.parametrize('phase,code', [('open_existing_chat', 'PHYSICAL_CLICK_FAILED'),
                                        ('chat_header', 'ROI_CAPTURE_FAILED')])
def test_friend_card_survives_technical_failure_during_verification(tmp_path, phase, code):
    ui = ExistingFriendUI()
    if phase == 'chat_header':
        ui.native.capture = Mock(side_effect=f.FlowStop(code))
    else:
        ui.fail = phase
    result = execute(ui, tmp_path)
    assert result['status'] == 'existing_friend_unconfirmed'
    assert result['error_code'] == code
    assert result['existing_friend_observation']['basis'] == 'contact_card_chat_button'
    assert not result['submit_attempted'] and not result.get('search_stopped_before_lookup')
    assert 'confirm_invite_once' not in ui.actions


@pytest.mark.parametrize('fault,clean,proven', [('lookup', True, True), ('lookup', False, False),
                                               ('network_lookup', True, False), ('card', True, False)])
def test_clean_stop_before_lookup_is_recorded_only_before_the_click(tmp_path, fault, clean, proven):
    ui = ReplayUI()
    ui.fail = fault
    ui.cleanup = clean
    result = execute(ui, tmp_path)
    assert result['status'] == 'stopped'
    assert bool(result.get('search_stopped_before_lookup')) is proven
    assert not result['submit_attempted']


def test_cached_title_roi_includes_leading_name_at_supported_scales():
    for scale in (1,1.25,1.5):
        width,height = int(1060*scale),int(740*scale)
        left,_,right,_ = main_regions(width,height)['chat_header']
        assert left <= int(325*scale) < int(485*scale) <= right


def test_full_chat_header_name_with_truncated_sidebar_and_split_ocr(tmp_path):
    name = '合成联系人很长的完整姓名'
    ui = ExistingFriendUI(name=name)
    first = row(name[:5], 25, left=325)
    second = row(name[5:], 25, left=first['right']+8)
    ui.title_rows = [first, second, row(name[:3]+'…', 25, left=80)]
    result = execute(ui, tmp_path)
    assert result['status'] == 'already_friend'
    assert result['cleanup'] == 'search_empty_verified'
    assert ui.captures == ['header','lookup','card','chat_header']


def test_header_fragments_cannot_match_only_a_prefix(tmp_path):
    ui = ExistingFriendUI(name='合成客户')
    first = row('合成客户', 25, left=325)
    ui.title_rows = [first, row('另一个人',25,left=first['right']+8)]
    result = execute(ui,tmp_path)
    assert result['status'] == 'existing_friend_unconfirmed'
    assert result['cleanup'] == 'search_empty_verified'


def test_matching_sidebar_name_cannot_replace_wrong_conversation_title(tmp_path):
    ui = ExistingFriendUI(title='其他客户')
    ui.title_rows.append(row('合成客户',25,left=80))
    result = execute(ui,tmp_path)
    assert result['status'] == 'existing_friend_unconfirmed'
    assert result['cleanup'] == 'search_empty_verified'


@pytest.mark.parametrize('case', ['wrapped_prefix', 'wrapped_suffix', 'low_card_suffix',
                                 'low_title_suffix', 'later_card_field', 'split_card_full'])
@pytest.mark.parametrize('branch', ['existing', 'direct'])
def test_complete_name_group_in_both_branches(tmp_path, case, branch):
    name = '合成测试客户'
    ui = ExistingFriendUI(name=name, wrapped=True)
    card = ui.frames['card']
    if case == 'wrapped_prefix': ui.title_rows[0]['text'] = name[:3]
    elif case == 'wrapped_suffix': ui.title_rows[0]['text'] = name[3:]
    elif case == 'low_card_suffix':
        card.rows[1]['confidence'] = .5
        ui.title_rows[0]['text'] = name[:3]
    elif case == 'low_title_suffix':
        first = ui.title_rows[0]
        ui.title_rows.append(row('另一个人',25,left=first['right']+8,confidence=.5))
    elif case == 'later_card_field':
        card.rows.insert(2,row('其他资料',90))
        ui.title_rows[0]['text'] = '其他资料'
    elif case == 'split_card_full':
        first = row(name[:3],28)
        card.rows[:2] = [first,row(name[3:],28,left=first['right']+8)]
    expected = case == 'split_card_full'
    if branch == 'existing':
        result = execute(ui,tmp_path)
        assert result['status'] == ('already_friend' if expected else 'existing_friend_unconfirmed')
        assert result['cleanup'] == 'search_empty_verified'
        assert ui.captures == ['header','lookup','card','chat_header']
    else:
        # Direct-add shares this exact verifier, plus its existing added notice.
        title = ui.title_rows[0]['text']
        chat = f.Frame(chat_image((764,520)),[*ui.title_rows,row('你已添加了'+title+'，现在可以开始聊天了。',120)],'direct_friend_chat', search_bounds=[83,31,320,62])
        assert f.direct_friend_chat_verified(card,{'bounds':[85,132,195,164]},chat) is expected
