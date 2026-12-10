"""Native capture/guard/click through real C1/HTTP/SQLite; physical I/O mocked.

Derived from the review's cross-boundary reproductions. No Windows UAT claim.
"""
import copy
from unittest.mock import Mock
import pytest
from PIL import Image, ImageDraw
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_direct_friend_http import sales_notifications
from test_hook_existing_friend_http import saved_task
from test_hook_lookup_chat_http import next_customer
from apps.wechat_ai_customer_service.tests import test_hook_c1_flow as fixture
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import chat_image
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f


def row(text, x, y, width=240):
    return dict(text=text,confidence=.99,left=x,top=y,right=x+width,bottom=y+20)


class NativeResultUI(fixture.ReplayUI):
    def __init__(self, prep, root, *, surface='main_card', history='', notice=False):
        super().__init__()
        self.boundary=fixture.NativeGuardTests();self.boundary.setUp()
        self.native=self.boundary.ui;self.native.evidence=root
        root.mkdir(parents=True,exist_ok=True)
        self.native.guard_failures=[];self.guard_failures=self.native.guard_failures
        query = prep['primary_phone'] or prep['wechat']
        self.native.lookup_click_completed=True;self.native.owned_search_query=query
        self.clipboard_field_events=[];self.surface=surface
        for r in self.frames['lookup'].rows:
            r['text']=r['text'].replace('13800000051',query)
        self.header=copy.deepcopy(self.frames['header'] if surface=='chat' else self.frames['lookup'])
        self.header.rows=[r for r in self.header.rows if r['top']<90]
        self.card=self.frames['card']
        if surface=='chat':
            self.card=f.Frame(Image.new('RGB',(488,405),'white'),
                [row('合成客户',25,25),row(history,25,180)],'card')
        self.chat=f.Frame(chat_image((766,738)),
            [row('合成客户',25,25,120),row('发送(S)',600,700,100)],'lookup_chat')
        ImageDraw.Draw(self.chat.image).line((0,595,765,595),fill='#e7e7e7')
        if history:self.chat.rows.append(row(history,50,520,400))
        if notice:
            draw=ImageDraw.Draw(self.chat.image)
            draw.rectangle((150,220,600,480),fill='white')
            draw.rectangle((300,400,450,440),fill=(0,200,70))
            self.chat.rows.extend([row('操作频繁，请稍后再试',200,270),row('确定',330,410,80)])
        if surface=='popup_card':
            b=self.boundary;b.foreground=b.hit=22
            b.gui.GetWindow=lambda h,k:11 if h==22 else 0
            b.ops.get_window_client_geometry=lambda h:dict(b.client) if h==11 else dict(
                width=self.card.image.width,height=self.card.image.height,screen_left=200,screen_top=100)
        self.boundary.ops.try_image_grab=Mock(side_effect=self.grab)
        self.boundary.ops.run_ocr=Mock(side_effect=lambda _:copy.deepcopy(self.sample.rows))
        self.boundary.ops.recognize_chat_regions = self.recognize_chat_regions

    def recognize_chat_regions(self, image, regions, **kwargs):
        # Desktop OCR substitute: emit only rows visible in the requested crop.
        return [{**row, 'ocr_region_name':name} for name, bounds in regions.items()
                for row in self.sample.rows if f.contains(bounds, row)]


    def grab(self,bounds):
        label=self.native.guard_operation.removeprefix('capture:')
        self.sample={'card':self.card,'header':self.header,'lookup_chat':self.chat}[label]
        im=Image.new('RGB',(bounds[2]-bounds[0],bounds[3]-bounds[1]),'white')
        im.paste(self.sample.image,(0,0));return im

    def capture(self,label):
        if label=='card':
            self.native.guard_phase=self.guard_phase
            return self.native.capture(label)
        return super().capture(label)

    def existing_chat_after_lookup(self,card):
        self.native.guard_phase=self.guard_phase
        return self.native.existing_chat_after_lookup(card)

    def click(self,frame,target,action):
        if action=='open_invite_form':
            self.native.guard_phase=self.guard_phase
            self.native.click(frame,target,action)
        super().click(frame,target,action)

    def replace(self,frame,text):
        super().replace(frame,text)
        if frame.name.startswith('fields'):
            self.clipboard_field_events.append(dict(copy_calls=1,paste_calls=1,
                clipboard_match=True,completion_guard_passed=True))

    def close(self):self.boundary.tearDown()


@pytest.mark.parametrize('surface',['main_card','popup_card'])
@pytest.mark.parametrize('old_order',[False,True])
def test_card_uses_current_native_frame(identity_client,lab,tmp_path,sales_notifications,surface,old_order):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    def factory(prep,guard):
        ui=NativeResultUI(prep,tmp_path/'native',surface=surface);instances.append(ui)
        if old_order:
            observe=ui.existing_chat_after_lookup
            def restore_stale(card):
                current,observation=observe(card)
                return card,observation  # Review's old ordering, no guard disabled.
            ui.existing_chat_after_lookup=restore_stale
        return ui
    try:
        result=rt.invite(task,factory);state=saved_task(w,task)
        if old_order and surface=='main_card':
            assert result['outcome']['error_code']=='STALE_ROI_FRAME'
            assert state[0]=='failed' and state[3]=='faulted'
        else:
            assert result['settlement']['task']['result_code']=='invite_sent'
            assert state[3:] == ('running',{})
    finally:
        for ui in instances:ui.close()


@pytest.mark.parametrize('history',['我昨天看到操作频繁，后来好了。','账号异常','请重新登录',
    '客户问安全验证怎么操作','这个被限制的提示是什么意思'])
def test_history_never_becomes_account_state(identity_client,lab,tmp_path,sales_notifications,history):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    def factory(prep,guard):
        ui=NativeResultUI(prep,tmp_path/'native',surface='chat',history=history);instances.append(ui);return ui
    try:
        rt.invite(task,factory)
        assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','running',{})
        assert sales_notifications.send_text_message.call_count==1
        next_customer(rt,w,task['id'])
        assert sales_notifications.send_text_message.call_count==1
    finally:
        for ui in instances:ui.close()


@pytest.mark.parametrize('surface',['chat_notice','popup_notice','foreign_window'])
def test_current_restriction_or_foreign_surface_still_blocks(identity_client,lab,tmp_path,sales_notifications,surface):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    def factory(prep,guard):
        ui=NativeResultUI(prep,tmp_path/'native',surface='popup_card' if surface=='popup_notice' else 'chat',
            notice=surface=='chat_notice');instances.append(ui)
        if surface=='popup_notice':ui.card.rows.append(row('安全验证',20,70,200))
        elif surface=='foreign_window':
            ui.boundary.foreground=33
            ui.boundary.ops.win32process.GetWindowThreadProcessId=lambda h:(1,123 if h==33 else 99)
        return ui
    try:
        result=rt.invite(task,factory)
        assert saved_task(w,task)[0]=='failed'
        assert saved_task(w,task)[3] in {'paused','faulted'}
        assert not result['outcome']['submit_attempted']
        if surface!='foreign_window':assert result['outcome']['error_code']=='ACCOUNT_RESTRICTED'
    finally:
        for ui in instances:ui.close()


def test_old_history_scan_reproduces_pause(identity_client,lab,tmp_path,sales_notifications,monkeypatch):
    w,task,rt=runtime_for(identity_client,lab,tmp_path);instances=[]
    original=f.restricted
    def old_scan(frame):
        frame=copy.copy(frame);frame.text_scope='system'
        return original(frame)
    monkeypatch.setattr(f,'restricted',old_scan)
    def factory(prep,guard):
        ui=NativeResultUI(prep,tmp_path/'native',surface='chat',
            history='我昨天看到操作频繁，后来好了。');instances.append(ui);return ui
    try:
        result=rt.invite(task,factory)
        assert result['outcome']['error_code']=='ACCOUNT_RESTRICTED'
        assert saved_task(w,task)[3]=='paused'
    finally:
        for ui in instances:ui.close()


@pytest.mark.parametrize('divider, cleanup_ok', [(None, True), (310, True), (None, False)])
def test_unidentified_main_chat_cannot_settle_as_missing_contact(
        identity_client, lab, tmp_path, sales_notifications, divider, cleanup_ok):
    worker, task, runtime = runtime_for(identity_client, lab, tmp_path)
    question = '微信提示该用户不存在怎么办'
    ui = None

    def factory(preparation, guard):
        nonlocal ui
        ui = NativeResultUI(preparation, tmp_path/'native', surface='chat', history=question)
        ui.cleanup = cleanup_ok
        draw = ImageDraw.Draw(ui.chat.image)
        draw.line((0,595,765,595), fill='#f5f5f5')
        if divider is not None:
            draw.line((0,divider,765,divider), fill='#e7e7e7')
        return ui

    try:
        result = runtime.invite(task, factory)
        assert result['outcome']['error_code'] == 'LOOKUP_RESULT_UNCONFIRMED'
        expected = ('LOOKUP_RESULT_UNCONFIRMED', 'running') if cleanup_ok else ('WECHAT_UI_LAYOUT_UNRESOLVED', 'faulted')
        assert saved_task(worker, task)[:4] == ('failed', None, *expected)
        assert ui.actions == ['focus_main_search', 'network_lookup', 'search_cleanup']
        if cleanup_ok:
            next_customer(runtime, worker, task['id'])
        assert not result['outcome']['submit_attempted']
    finally:
        if ui is not None:
            ui.close()


@pytest.mark.parametrize('window_class, expected', [
    ('ContactProfileWnd', 'PHONE_NOT_FOUND'),
    ('WeUIDialog', 'WECHAT_UI_LAYOUT_UNRESOLVED'),
])
def test_bare_not_found_requires_contact_profile_window(
        identity_client, lab, tmp_path, sales_notifications, window_class, expected):
    worker, task, runtime = runtime_for(identity_client, lab, tmp_path)
    ui = None

    def factory(preparation, guard):
        nonlocal ui
        ui = NativeResultUI(preparation, tmp_path/'native', surface='popup_card')
        get_class = ui.boundary.gui.GetClassName
        ui.boundary.gui.GetClassName = lambda hwnd: window_class if hwnd == 22 else get_class(hwnd)
        ui.card.rows = [row('该用户不存在', 20, 70)]
        return ui

    try:
        result = runtime.invite(task, factory)
        assert saved_task(worker, task)[2] == expected
        assert not result['outcome']['submit_attempted']
    finally:
        if ui is not None:
            ui.close()


class LocalContactUI(NativeResultUI):
    """Real lookup/click/chat/cleanup on a synthetic Contacts result in the sidebar."""

    def __init__(self, preparation, root, *, name, lookup, title, composer, problem=None):
        super().__init__(preparation, root, surface='chat', history=name)
        self.boundary.client.update(width=1060, height=740)
        self.native.lookup_click_completed = False
        self.native.owned_search_query = None
        self.native.search_control_cache = {
            'key': f.main_key(11, 99, self.boundary.client, None), 'bounds': [66, 25, 256, 50],
        }
        self.lookup = lookup
        self.problem = problem
        if problem in ('添加到通讯录', '该用户不存在'):
            self.card.rows = [row(problem, 25, 165, 130)]
        self.header.rows = [row('搜索', 85, 29, 30)]
        self.header.rows[0]['bottom'] = 45
        self.chat.rows[0]['text'] = title
        if not composer:
            self.chat.rows = [r for r in self.chat.rows if r['text'] != '发送(S)']
        self.native.guard_phase = 'search_empty'
        self.verified_empty_search = self.native.verified_empty_search
        self.lookup_target = self.native.lookup_target

    def grab(self, bounds):
        if (self.problem in ('添加到通讯录', '该用户不存在') and self.native.guard_phase == 'contact_result'
                and self.native.guard_operation == 'capture:header'):
            # WeChat still shows the original query while the card crop has customer text.
            self.sample = self.lookup
            return self.sample.image.crop((0, 0, bounds[2] - bounds[0], bounds[3] - bounds[1]))
        if self.native.guard_operation == 'capture:lookup':
            self.sample = self.lookup
            assert self.sample.image.size == (bounds[2] - bounds[0], bounds[3] - bounds[1])
            return self.sample.image
        return super().grab(bounds)

    def capture(self, label):
        self.native.guard_phase = self.guard_phase
        return self.native.capture(label)

    def replace(self, frame, text):
        super().replace(frame, text)
        self.native.owned_search_query = text

    def click(self, frame, target, action):
        self.native.guard_phase = self.guard_phase
        self.native.click(frame, target, action)
        self.clicked_point = target['point']
        fixture.ReplayUI.click(self, frame, target, action)

    def clear_search(self):
        self.native.guard_phase = self.guard_phase
        if self.problem == 'cleanup_lost_focus':
            self.boundary.foreground = 22
        self.native.clear_search()


def local_contact_lookup(query, name):
    im = Image.new('RGB', (402, 318), '#f5f5f5')
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, 53, 317), fill='#303030')
    draw.line((303, 0, 303, 317), fill='#d5d5d5')
    draw.rectangle((54, 93, 302, 151), fill='#d2d2d2')
    query_row = row(query, 90, 31, 88)
    query_row['bottom'] = 46
    return f.Frame(im, [query_row, row('联系人', 62, 68, 40),
        row(name, 110, 101, 55), row('微信号：' + query, 111, 124, 132),
        row('群聊', 62, 159, 32), row('测试群', 110, 191, 55),
        row('包含：' + name + '（微信号：' + query + '）', 111, 213, 178)], 'lookup')


@pytest.mark.parametrize('title, composer, problem, expected', [
    ('合成客户', True, None, 'already_friend'),
    ('其他客户', True, None, 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED'),
    ('合成客户', False, None, 'LOOKUP_RESULT_UNCONFIRMED'),
    ('合成客户', True, '添加到通讯录', 'LOOKUP_RESULT_UNCONFIRMED'),
    ('合成客户', True, '该用户不存在', 'LOOKUP_RESULT_UNCONFIRMED'),
    ('合成客户', False, 'cleanup_lost_focus', 'WECHAT_UI_LAYOUT_UNRESOLVED'),
])
def test_local_contact_search_settles_without_submission(
        identity_client, lab, tmp_path, sales_notifications, title, composer, problem, expected):
    from sqlalchemy import select
    from app.core.database import SessionLocal
    from app.models.task import TaskEvidence
    from app.models.wechat import WechatSessionBinding
    from test_phase3_operations import data
    w, first, rt = runtime_for(identity_client, lab, tmp_path)
    lead_id = first['business_object']['lead']['id']
    name, query = '合成客户', 'Synthetic_97'
    data('PUT', '/leads/' + lead_id, json={'phones': [], 'wechats': [query]})
    task = rt.client.call(rt.credentials, 'GET', f"/workers/{w['id']}/tasks/pull")['task']
    ui = None
    try:
        def factory(prep, guard):
            nonlocal ui
            assert not prep['primary_phone'] and prep['wechat'] == query
            ui = LocalContactUI(prep, tmp_path/'native', name=name, lookup=local_contact_lookup(query, name),
                                title=title, composer=composer, problem=problem)
            ui.native.identity_guard = guard
            return ui
        outcome = rt.invite(task, factory)['outcome']
        expected_state = ('completed', expected, None) if expected == 'already_friend' else ('failed', None, expected)
        lost_focus = problem == 'cleanup_lost_focus'
        assert saved_task(w, task) == (*expected_state, 'faulted' if lost_focus else 'running', {}), outcome
        assert ui.actions == ['focus_main_search', 'open_local_contact']
        assert 93 < ui.clicked_point[1] < 152
        assert outcome['cleanup'] == ('failed_preserve_business_outcome' if lost_focus else 'search_empty_verified')
        assert not any(outcome[key] for key in ('submit_attempted', 'delivery_confirmed', 'ai_admission'))
        assert not (rt.c1.namespace(task['id'])/'submit-attempt.json').exists()
        assert sales_notifications.send_text_message.call_count == int(expected == 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED')
        with SessionLocal() as db:
            assert not db.scalars(select(WechatSessionBinding)).first()
            assert not db.scalars(select(TaskEvidence).where(
                TaskEvidence.task_id == task['id'], TaskEvidence.evidence_type == 'hook_invite_submission')).first()
        if lost_focus:
            from chejin_worker_client.api import ApiError
            assert outcome['cleanup_error_code'] == 'WINDOW_FOCUS_OR_GEOMETRY_CHANGED'
            with pytest.raises(ApiError) as blocked:
                rt.client.call(rt.credentials, 'GET', f"/workers/{w['id']}/tasks/pull")
            assert blocked.value.code == 'WORKER_NEW_FLOW_NOT_ALLOWED'
        else:
            next_customer(rt, w, task['id'])
    finally:
        if ui is not None:
            ui.close()
