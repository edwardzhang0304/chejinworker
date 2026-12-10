"""Video-shaped lookup -> chat flow; synthetic pixels/OCR/native boundaries.

No contact card is invented by replacing its button label. Private incident
screenshots remain outside the repository. Windows/OCR still need field UAT.
"""
import copy
from unittest.mock import Mock
from PIL import Image, ImageDraw
import pytest
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import chat_image, row
from apps.wechat_ai_customer_service.tests.test_hook_existing_friend import execute


class LookupChatUI(ReplayUI):
    def __init__(self, *, phone='13800000051', history=True):
        super().__init__()
        self.frames['card'] = f.Frame(Image.new('RGB', (488,407)),
            [row('合成客户',25), row('我通过了你的朋友验证请求，现在我们可以开始聊天了',154)], 'card', hwnd=11)
        self.chat = f.Frame(chat_image((764,740)),
            [row('合成客户',25,25), row('发送(S)',700,600)], 'lookup_chat', hwnd=11, search_bounds=[83,31,320,62])
        if history:
            self.chat.rows.insert(1,row('我通过了你的朋友验证请求，现在我们可以开始聊天了',154))
        self.frames['header'].hwnd = 11
        self.frames['lookup'].hwnd = 11
        for item in self.frames['lookup'].rows:
            item['text'] = item['text'].replace('13800000051', phone)
        self.native = object.__new__(f.NativeUI)
        self.native.main = self.native.current = 11
        self.native.ops = Mock()
        self.native.ops.win32gui.GetForegroundWindow.return_value = 11
        self.native.guard = self.guard  # Windows/account boundary only.
        self.native.capture = self.capture_after_lookup
        self.native.search_control_cache = {}
        self.retained_query = False

    def click(self, frame, target, action):
        super().click(frame,target,action)
        if action == 'network_lookup':
            self.native.lookup_click_completed = True
            self.native.owned_search_query = self.owned_search_query

    def capture_after_lookup(self, label):
        self.guard()
        self.captures.append(label)
        if label == 'header':
            frame=copy.deepcopy(self.frames['lookup' if self.retained_query else 'header'])
            frame.name='header'
            return frame
        if label == 'card':return copy.deepcopy(self.frames['card'])
        assert label == 'lookup_chat'
        return copy.deepcopy(self.chat)

    def existing_chat_after_lookup(self, card):
        return self.native.existing_chat_after_lookup(card)


def icon_chat_frame(*, icon=True, button=True):
    image = chat_image((764,740))
    draw = ImageDraw.Draw(image)
    if icon:
        draw.ellipse((33, 27, 52, 45), fill='#555555')
    if button:
        draw.rounded_rectangle((634, 696, 734, 728), radius=4, fill='#e9e9e9')
    label = dict(text='发送(S)', confidence=.99, left=659, right=709, top=704, bottom=725)
    return f.Frame(image, [label], 'lookup_chat', hwnd=11, search_bounds=[83,31,320,62])


@pytest.mark.parametrize('icon,button', [(True, False), (False, True), (False, False)])
def test_incomplete_graphical_chat_evidence_cannot_end_task_locally(tmp_path, icon, button):
    ui = LookupChatUI()
    ui.chat = icon_chat_frame(icon=icon, button=button)
    result = execute(ui, tmp_path)
    assert result['status'] == 'stopped'
    assert 'existing_friend_observation' not in result


def test_icon_lookup_is_not_identity_or_post_add_evidence():
    frame = icon_chat_frame()
    assert f.lookup_chat_visible(frame, allow_graphical_title=True)
    assert not f.lookup_chat_visible(frame)
    frame.rows.append(dict(text='?', confidence=.55, left=32, right=52, top=26, bottom=46))
    assert not f.lookup_chat_visible(frame, allow_graphical_title=True)


@pytest.mark.parametrize('history', [True, False])
def test_lookup_opens_chat_without_card_and_without_invite_or_send(tmp_path, history):
    ui=LookupChatUI(history=history)
    result=execute(ui,tmp_path)
    assert result['status']=='existing_friend_unconfirmed'
    assert result['error_code']=='EXISTING_CHAT_NOT_CONFIRMED'
    assert result['existing_friend_observation']['basis']=='network_lookup_opened_chat'
    assert result['existing_friend_observation']['search_empty_before_cleanup'] is True
    assert result['cleanup']=='search_empty_verified'
    assert ui.actions==['focus_main_search','network_lookup','search_cleanup']
    assert ui.captures==['header','lookup','card','header','lookup_chat']
    assert set(ui.texts)=={'query'}
    assert not any(result[k] for k in ('submit_attempted','delivery_confirmed','ai_admission'))
    assert not (tmp_path/'submit.json').exists()


@pytest.mark.parametrize('case', ['query_retained','no_click','other_window','no_title',
    'uncertain_title','no_composer','composer_in_bubble','capture_failure','guard_failure'])
def test_unconfirmed_surface_still_uses_original_failure(tmp_path,case):
    ui=LookupChatUI()
    if case=='query_retained':ui.retained_query=True
    elif case=='no_click':
        ui.click=ReplayUI.click.__get__(ui)
    elif case=='other_window':ui.frames['card'].hwnd=22
    elif case=='no_title':ui.chat.rows=[r for r in ui.chat.rows if r['top']>65]
    elif case=='uncertain_title':ui.chat.rows[0]['confidence']=.5
    elif case=='no_composer':ui.chat.rows=[r for r in ui.chat.rows if r['top']<600]
    elif case=='composer_in_bubble':ui.chat.rows[-1]['top']=200
    elif case=='capture_failure':ui.native.capture=Mock(side_effect=f.FlowStop('ROI_CAPTURE_FAILED'))
    elif case=='guard_failure':ui.native.guard=Mock(side_effect=f.FlowStop('WINDOW_FOCUS_OR_GEOMETRY_CHANGED'))
    result=execute(ui,tmp_path)
    assert result['status']=='stopped'
    assert 'existing_friend_observation' not in result
    assert not result['submit_attempted'] and not result['ai_admission']
    assert 'open_invite_form' not in ui.actions


def test_same_chat_already_open_does_not_require_a_new_title(tmp_path):
    # Clicking this task's number consumes the search, even if its chat was
    # already selected. A changed nickname would wrongly exclude this case.
    ui=LookupChatUI()
    ui.frames['header'].rows.append(row('合成客户',25,400))
    assert execute(ui,tmp_path)['status']=='existing_friend_unconfirmed'


@pytest.mark.parametrize('text',['发消息','添加到通讯录','该用户不存在'])
def test_chat_body_cannot_be_interpreted_as_contact_card(tmp_path,text):
    ui=LookupChatUI()
    ui.frames['card'].rows.append(row(text,230))
    ui.chat.rows.append(row(text,230))
    assert execute(ui,tmp_path)['status']=='existing_friend_unconfirmed'
    assert ui.actions==['focus_main_search','network_lookup','search_cleanup']


def test_old_classifier_reproduces_incident(tmp_path,monkeypatch):
    ui=LookupChatUI()
    monkeypatch.setattr(ui,'existing_chat_after_lookup',lambda card:(card,None))
    result=execute(ui,tmp_path)
    assert result['status']=='stopped'
    assert result['error_code']=='CONTACT_RESULT_MISSING_OR_AMBIGUOUS'


def test_lookup_chat_crop_includes_title_and_composer():
    native=object.__new__(f.NativeUI)
    for scale in (1,1.25,1.5):
        w,h=int(1060*scale),int(740*scale)
        left,top,right,bottom=native._bounds('lookup_chat',w,h)
        assert left<=int(325*scale) and top==0 and right==w and bottom==h


def test_native_capture_and_original_zip_keep_lookup_observation(tmp_path,monkeypatch):
    import json,zipfile
    from chejin_worker_client.diagnostic_bundle import export_bundle
    from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import NativeGuardTests
    boundary=NativeGuardTests();boundary.setUp()
    try:
        native=boundary.ui
        boundary.client.update(width=1060,height=740)
        native.organized_evidence=True
        native.evidence=tmp_path/'artifacts/tasks/synthetic-task'
        native.screenshot_evidence=native.evidence/'screenshots'
        native.ocr_evidence=native.evidence/'ocr'
        native.screenshot_evidence.mkdir(parents=True);native.ocr_evidence.mkdir()
        native.lookup_click_completed=True;native.owned_search_query='13800000051'
        native.guard_phase='contact_result'
        ui=LookupChatUI()
        ui.frames['header'].image=ui.frames['header'].image.crop((0,0,657,90))
        ImageDraw.Draw(ui.chat.image).line((0,595,763,595),fill='#e7e7e7')
        samples=[ui.frames['card'],ui.frames['header'],ui.chat]
        boundary.ops.try_image_grab=Mock(side_effect=[s.image for s in samples])
        boundary.ops.run_ocr=Mock(side_effect=[s.rows for s in samples])
        boundary.ops.recognize_chat_regions = lambda image, regions, **kw: [
            {**r,'ocr_region_name':name} for name,b in regions.items() for r in ui.chat.rows
            if f.contains(b,r)]
        card=native.capture('card')
        current,observation=native.existing_chat_after_lookup(card)
        assert observation and observation['basis']=='network_lookup_opened_chat'
        native.record_outcome_diagnostic({'existing_friend_observation':observation})
        monkeypatch.setenv('CHEJIN_UPDATE_STAGING_ROOT',str(tmp_path/'empty-updates'))
        exported=export_bundle(tmp_path,tmp_path/'artifacts/exports/evidence.zip')
        with zipfile.ZipFile(exported) as z:
            saved=json.loads(z.read('tasks/synthetic-task/diagnostics/outcome.json'))
            assert saved['existing_friend_observation']==observation
            assert 'tasks/synthetic-task/screenshots/03-lookup_chat.png' in z.namelist()
            rows = json.loads(z.read('tasks/synthetic-task/ocr/03-lookup_chat.json'))
            assert [r.pop('ocr_region_name') for r in rows] == [
                'chat_header_bounds', 'message_viewport_bounds', 'input_panel_bounds']
            assert rows == ui.chat.rows
        boundary.ops.win32api.mouse_event.assert_not_called()
    finally:boundary.tearDown()


@pytest.mark.parametrize('scale', [1, 1.25, 1.5])
@pytest.mark.parametrize('bubble_x', [28, 574])
def test_real_divider_excludes_clipped_body_on_either_side(scale, bubble_x):
    frame = LookupChatUI().chat
    draw = ImageDraw.Draw(frame.image)
    draw.rectangle((0, 60, 763, 66), fill='#f5f5f5')
    draw.line((0, 61, 763, 61), fill='#e7e7e7')
    draw.rectangle((bubble_x, 62, bubble_x+88, 79), fill='#95ec69')
    frame.rows.append(dict(text='半行', left=bubble_x, top=61, right=bubble_x+44,
                           bottom=73, confidence=.55))
    frame.image = frame.image.resize(tuple(round(v*scale) for v in frame.image.size),
                                     Image.Resampling.NEAREST)
    for r in frame.rows:
        for key in ('top', 'bottom', 'left', 'right'):
            r[key] = round(r[key]*scale)
    frame.search_bounds = [round(v*scale) for v in (72, 25, 261, 50)]
    assert f.lookup_chat_visible(frame)
    assert [r['text'] for r in f.chat_header(frame).rows] == ['合成客户']


@pytest.mark.parametrize('problem', ['no_line', 'bubble_edge', 'line_in_history',
                                     'crossing_title', 'no_search_geometry'])
def test_unproven_title_boundary_does_not_authorize_graphical_fallback(tmp_path, problem):
    ui = LookupChatUI()
    chat = icon_chat_frame()
    ui.chat = chat
    draw = ImageDraw.Draw(chat.image)
    if problem in {'no_line', 'bubble_edge', 'line_in_history'}:
        draw.line((0, 65, 763, 65), fill='#f5f5f5')
    if problem == 'bubble_edge':
        draw.rectangle((36, 61, 710, 84), fill='#95ec69')
    if problem == 'line_in_history':
        draw.line((0, 150, 763, 150), fill='#e7e7e7')
    if problem == 'crossing_title':
        chat.rows.append(row('跨线', 54, 32))
    if problem == 'no_search_geometry':
        chat.search_bounds = None
    result = execute(ui, tmp_path)
    assert result['status'] == 'stopped'
    assert 'existing_friend_observation' not in result
    assert not result['submit_attempted'] and not result['ai_admission']
