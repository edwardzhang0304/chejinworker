"""Real fixed SQL/HTTP and shared validators, synthetic WeChat database only."""
from dataclasses import replace
from datetime import datetime, timezone
import pytest
from test_hook_history import history_lab
from test_hook_gateway import lab
from chejin_worker_client.hook_history_sync import HookHistorySynchronizer, capture_invitation_boundary
from chejin_worker_client.shared_rules import hook_history_rules as rules
import json


@pytest.mark.parametrize('offset', [-3600, -5, 0, 5, 3600])
def test_invite_cursor_keeps_first_message_despite_clock_skew(history_lab, offset):
    server, gateway, process, scope, delivery, _, db = history_lab
    saved = []
    boundary = capture_invitation_boundary(gateway, process, scope, saved.append)
    assert boundary['databases'][0]['anchor']['localId'] == '4'
    created = int(datetime.now(timezone.utc).timestamp()) + offset
    # Equal native seconds are valid; earlier customer history stays excluded.
    db.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',
        (5,'9905',1,0,created,created*1000,1,14,delivery.peer_wxid,'刚通过好友，预算十万'))
    sync = HookHistorySynchronizer(gateway,saved.append,lambda:(0,0),media_enabled=True)
    _, proof = sync.capture(process,scope,delivery,'0',native_boundary=boundary,
        callback_ids=['18446744073709551614','9905'])
    checked = rules.validate_coverage(proof,delivery.peer_wxid,0)
    assert checked['ready']
    assert [r['MsgSvrID'] for r in checked['text_rows']] == ['9905']
    assert checked['excluded_native_ids'] == ['18446744073709551614']
    # The same durable cursor works after handles change at restart, with the
    # original database anchor checked rather than converting any timestamps.
    server.catalog_entries[0]['dbhandle'] = '4567'
    _, restarted = sync.capture(process,scope,delivery,'0',native_boundary=boundary)
    assert rules.validate_coverage(restarted,delivery.peer_wxid,0)['text_rows'] == [
        {**checked['text_rows'][0], 'database_generation':restarted['scans'][0]['databases'][0]['generation']}]
    assert all('StrContent' not in c.query.payload()['sql'] for c in saved if c.query.kind=='fence')


def test_replaced_invitation_anchor_is_not_silently_rebased(history_lab):
    _, gateway, process, scope, delivery, _, db = history_lab
    fence = capture_invitation_boundary(gateway,process,scope,lambda _:None)
    db.execute("UPDATE MSG SET MsgSvrID='9999' WHERE localId=4")
    sync = HookHistorySynchronizer(gateway,lambda _:None,lambda:(0,0))
    with pytest.raises(ValueError,match='HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH'):
        sync.capture(process,scope,delivery,'0',native_boundary=fence)


def test_empty_database_fence_does_not_discard_early_message(history_lab):
    _, gateway, process, scope, delivery, _, db = history_lab
    db.execute('DELETE FROM MSG')
    fence = capture_invitation_boundary(gateway,process,scope,lambda _:None)
    assert fence['databases'][0]['anchor'] is None
    sync = HookHistorySynchronizer(gateway,lambda _:None,lambda:(0,0))
    _, proof = sync.capture(process,scope,delivery,'0',native_boundary=fence)
    assert rules.validate_coverage(proof,delivery.peer_wxid,0)['ready']
    db.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(1,'88001',1,0,100,100000,1,1,delivery.peer_wxid,'你好'))
    _, proof = sync.capture(process,scope,delivery,'0',native_boundary=fence)
    assert [r['StrContent'] for r in rules.validate_coverage(proof,delivery.peer_wxid,0)['text_rows']] == ['你好']


@pytest.mark.parametrize('change',['pending_id','stable_id','wrong_direction','wrong_type','wrong_sequence','wrong_account','legacy_stable','legacy_pending','old_rule'])
def test_other_customer_id_settlement_preserves_original_cursor(history_lab,monkeypatch,change):
    server,gateway,process,scope,delivery,_,db=history_lab
    pending=change not in {'stable_id','legacy_stable'}
    db.execute("UPDATE MSG SET Type=1,IsSender=1,StrTalker='wxid_other_customer',MsgSvrID=? WHERE localId=4",('0' if pending else '88004',))
    fence=capture_invitation_boundary(gateway,process,scope,lambda _:None)
    if change.startswith('legacy_'):
        for field in ('Type','IsSender'):fence['databases'][0]['anchor'].pop(field)
    original=json.dumps(fence,sort_keys=True)
    db.execute("UPDATE MSG SET MsgSvrID=? WHERE localId=4",('88005' if change=='stable_id' else '88004',))
    if change=='wrong_direction':db.execute('UPDATE MSG SET IsSender=0 WHERE localId=4')
    if change=='wrong_type':db.execute('UPDATE MSG SET Type=3 WHERE localId=4')
    if change=='wrong_sequence':db.execute('UPDATE MSG SET Sequence=Sequence+1 WHERE localId=4')
    if change=='wrong_account':fence['self_wxid']='wxid_wrong_account'
    if change=='old_rule':monkeypatch.setattr(rules,'invitation_anchor_matches',lambda a,b:a==b)
    db.execute('INSERT INTO MSG VALUES(?,?,?,?,?,?,?,?,?,?)',(5,'9905',1,0,1791543700,1791543700000,1,14,delivery.peer_wxid,'预算十万'))
    if change not in {'pending_id','legacy_stable'}:
        with pytest.raises(ValueError,match='HOOK_HISTORY_NATIVE_BOUNDARY_MISMATCH'):
            HookHistorySynchronizer(gateway,lambda _:None,lambda:(0,0)).capture(process,scope,delivery,'0',native_boundary=fence)
        return
    for i in range(2):
        # Reload exactly the saved proof; a restart may produce a new DB handle.
        server.catalog_entries[0]['dbhandle']=str(4567+i)
        loaded=json.loads(original)
        sync=HookHistorySynchronizer(gateway,lambda _:None,lambda:(0,0),media_enabled=True)
        _,proof=sync.capture(process,scope,delivery,'0',native_boundary=loaded)
        assert json.dumps(loaded,sort_keys=True)==original
        assert [r['MsgSvrID'] for r in rules.validate_coverage(proof,delivery.peer_wxid,0)['text_rows']]==['9905']
