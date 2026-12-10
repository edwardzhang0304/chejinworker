"""Ordering and send-proof boundaries for outgoing rows without MsgSequence."""
from copy import deepcopy

import pytest

from chejin_worker_client.shared_rules import hook_contract_rules, hook_history_rules


def row(local_id, time, msg_sequence, *, kind=1, sender=0):
    return {
        'localId': str(local_id), 'CreateTime': str(time), 'Sequence': str(time * 1000),
        'MsgServerSeq': '0', 'MsgSequence': str(msg_sequence), 'MsgSvrID': str(local_id + 100),
        'Type': str(kind), 'IsSender': str(sender), 'StrTalker': 'test_peer',
        'StrContent': 'test message' if kind == 1 else None,
    }


def coverage(rows):
    database = {
        'name': 'MSG0.db', 'generation': 'a' * 64,
        'upper_local_id': rows[-1]['localId'], 'row_count': str(len(rows)),
        'count_after': str(len(rows)), 'pages': [rows],
    }
    scan = {
        'databases': [database], 'observed_at': '2026-12-07T04:00:00+00:00',
        'catalog_fingerprint': hook_contract_rules.digest([[database['name'], database['generation']]]),
    }
    return {'schema_version': 'hook-history-coverage-v2', 'since_create_time': '0',
            'scans': [scan, deepcopy(scan)], 'local_pending_count': 0}


def check(rows):
    return hook_history_rules.validate_coverage(coverage(rows), 'test_peer', 0)


def test_historical_image_keeps_identity_and_does_not_prove_a_send():
    earlier = row(1, 100, 50)
    image = row(2, 110, 0, kind=3, sender=1)
    later = row(3, 120, 51)
    for history in ([image, later], [earlier, image, later]):
        checked = check(history)
        assert checked['ready'], checked['reason_code']
        assert [entry['MsgSvrID'] for entry in checked['semantic_rows']] == [r['MsgSvrID'] for r in history]
        [retained] = checked['media_rows']
        assert all(retained[key] == value for key, value in image.items())

    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(check([earlier]), checked)] == [later['MsgSvrID']]
    assert hook_history_rules.rows_after_baseline(checked, check(history)) == []


def test_late_landing_old_image_allows_send_only_beyond_original_business_order():
    # Last in local pagination, but earlier in the actual conversation.
    message = row(1, 120, 51)
    image = row(2, 110, 0, kind=3, sender=1)
    checked = check([message, image])
    assert checked['ready']
    proof = hook_history_rules.native_send_baseline(checked)
    assert proof['anchor']['MsgSvrID'] == image['MsgSvrID']
    assert (proof['sequence'], proof['msg_sequence']) == (message['Sequence'], message['MsgSequence'])
    delayed = row(3, 115, 50, sender=1)
    sent = row(4, 130, 52, sender=1)
    after = check([message, image, delayed, sent])
    assert after['ready']
    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(proof, after)] == [sent['MsgSvrID']]
    for rows in ([image, sent], [{**message, 'MsgSvrID': '900'}, image, sent],
                 [{**message, 'StrContent': 'changed'}, image, sent],
                 [message, {**image, 'Type': '1', 'StrContent': 'changed'}, sent]):
        assert hook_history_rules.rows_after_baseline(proof, check(rows)) == []


def test_trailing_image_with_a_numbered_predecessor_allows_a_proven_later_send():
    message, image = row(1, 100, 50), row(2, 110, 0, kind=3, sender=1)
    sent = row(3, 120, 51, sender=1)
    before = check([message, image])
    assert before['ready']
    proof = hook_history_rules.native_send_baseline(before)
    assert (proof['anchor']['MsgSequence'], proof['msg_sequence']) == ('0', message['MsgSequence'])
    after = check([message, image, sent])
    assert after['ready']
    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(proof, after)] == [sent['MsgSvrID']]
    assert hook_history_rules.rows_after_baseline(proof, before) == []
    assert hook_history_rules.rows_after_baseline(proof, check([image, sent])) == []
    replacement = {**message, 'MsgSvrID': '999'}
    assert hook_history_rules.rows_after_baseline(proof, check([replacement, image, sent])) == []
    for notice_time, number in ((110, 51), (120, 0), (120, 50)):
        notice = row(3, notice_time, number, kind=10000)
        checked = check([message, image, notice])
        assert checked['ready']
        assert hook_history_rules.rows_after_baseline(proof, checked) == []


def history_with_image():
    return [row(1, 100, 50), row(2, 110, 0, kind=3, sender=1), row(3, 120, 51)]


@pytest.mark.parametrize('msg_id', ['0', '101'], ids=['missing_id', 'duplicate_id'])
def test_historical_image_requires_unique_server_id(msg_id):
    rows = history_with_image()
    rows[1]['MsgSvrID'] = msg_id
    with pytest.raises(hook_history_rules.HistoryIdentityError):
        check(rows)


@pytest.mark.parametrize('kind', [1, 3], ids=['text', 'image'])
def test_single_unnumbered_outgoing_row_can_precede_a_proven_new_send(kind):
    original = row(1, 110, 0, kind=kind, sender=1)
    before = check([original])
    assert before['ready']
    assert [r['MsgSvrID'] for r in before['semantic_rows']] == [original['MsgSvrID']]
    proof = hook_history_rules.native_send_baseline(before)
    assert proof['msg_sequence'] == proof['anchor']['MsgSequence'] == '0'
    assert hook_history_rules.rows_after_baseline(proof, before) == []
    sent = row(2, 120, 51, sender=1)
    after = check([original, sent])
    assert after['ready']
    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(proof, after)] == [sent['MsgSvrID']]
    for changed in ([sent], [{**original, 'StrContent': 'different'}, sent]):
        assert hook_history_rules.rows_after_baseline(proof, check(changed)) == []


def test_distinct_unnumbered_sales_replies_stay_ordered_when_customer_replies():
    first = row(1, 110, 0, sender=1)
    second = row(2, 120, 0, sender=1)
    question = row(3, 130, 51)
    for rows in ([first], [first, second], [first, second, question]):
        checked = check(rows)
        assert checked['ready']
        assert [r['MsgSvrID'] for r in checked['semantic_rows']] == [r['MsgSvrID'] for r in rows]
    assert hook_history_rules.rows_after_baseline(check([first]), check([first, second])) == []


def test_empty_send_baseline_does_not_turn_an_unnumbered_chat_row_into_a_send_receipt():
    checked = check([row(1, 110, 0, sender=1)])
    empty = hook_history_rules.native_send_baseline({**checked, 'rows': [], 'semantic_rows': []})
    assert hook_history_rules.rows_after_baseline(empty, checked) == []


def test_system_pagination_anchor_does_not_hide_a_single_unnumbered_chat_boundary():
    text = row(1, 110, 0, sender=1)
    system = row(2, 115, 0, kind=10000)
    sent = row(3, 120, 51, sender=1)
    proof = hook_history_rules.native_send_baseline(check([text, system]))
    after = check([text, system, sent])
    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(proof, after)] == [sent['MsgSvrID']]
    assert hook_history_rules.rows_after_baseline(proof, check([system, sent])) == []


def test_zero_server_id_does_not_admit_an_unnumbered_text():
    pending = {**row(1, 110, 0, sender=1), 'MsgSvrID': '0'}
    checked = check([pending])
    assert not checked['ready'] and checked['reason_code'] == hook_history_rules.OUTGOING_ID_PENDING
    assert not checked['semantic_rows']


def test_previous_image_witness_still_verifies_a_numbered_send():
    message, image = row(1, 100, 50), row(2, 110, 0, kind=3, sender=1)
    fields = ('database','localId','MsgSvrID','Sequence','MsgSequence','CreateTime','StrTalker','IsSender')
    before = check([message, image])
    original_rows = [{**r, 'database': 'MSG0.db'} for r in (image, message)]
    proof = {
        'version': 1, 'catalog_fingerprint': before['catalog_fingerprint'],
        'sequence': image['Sequence'], 'msg_sequence': message['MsgSequence'],
        'anchor': {k: original_rows[0][k] for k in fields},
        'order_witness': hook_contract_rules.digest(original_rows),
    }
    sent = row(3, 120, 51, sender=1)
    assert [r['MsgSvrID'] for r in hook_history_rules.rows_after_baseline(
        proof, check([message, image, sent]))] == [sent['MsgSvrID']]


def test_historical_image_must_be_stable_across_scans():
    value = coverage(history_with_image())
    value['scans'][1]['databases'][0]['pages'][0][1]['MsgSequence'] = '52'
    with pytest.raises(ValueError, match='HOOK_HISTORY_CHANGED_DURING_READ'):
        hook_history_rules.validate_coverage(value, 'test_peer', 0)


@pytest.mark.parametrize(('index', 'change'), [
    pytest.param(1, {'IsSender': '0'}, id='incoming_image'),
    pytest.param(1, {'Type': '1', 'IsSender': '0', 'StrContent': 'customer'}, id='incoming_text'),
    pytest.param(0, {'CreateTime': '110'}, id='same_time_before'),
    pytest.param(2, {'CreateTime': '110'}, id='same_time_after'),
    pytest.param(1, {'Sequence': '120000'}, id='duplicate_sequence'),
    pytest.param(2, {'MsgSequence': '49'}, id='reversed_positive_msg_sequence'),
])
def test_image_exception_cannot_resolve_other_ambiguities(index, change):
    rows = history_with_image()
    rows[index].update(change)
    checked = check(rows)
    assert not checked['ready'] and checked['reason_code'] == 'HOOK_HISTORY_ORDER_UNRESOLVED'
