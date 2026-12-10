from PIL import Image, ImageDraw
import pytest

from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.hook_c1_flow import Frame
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.search_contact_row import exact_local_wechat_contact


QUERY = 'Lab_account'
SEARCH_BOUNDS = [66, 25, 256, 50]


def row(text, left, top, right, bottom):
    return dict(text=text, left=left, top=top, right=right, bottom=bottom, confidence=.99)


def search_frame():
    # Measured layout of a 1060 x 740 window; all customer contents are synthetic.
    image = Image.new('RGB', (402, 318), '#ededed')
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 53, 317), fill='#202020')
    draw.line((303, 0, 303, 317), fill='#bdbdbd')
    return Frame(image, [
        row(QUERY, 89, 31, 175, 46), row('联系人', 62, 69, 102, 86),
        row('测试顾问', 110, 101, 171, 119), row('微信号：' + QUERY, 111, 124, 235, 138),
        row('群聊', 62, 159, 90, 175), row('测试群', 112, 193, 177, 207),
        row('包含：测试顾问（微信号：' + QUERY + '）', 112, 213, 288, 228),
    ], 'lookup', geometry={'width': 1060, 'height': 740})


def match(frame):
    return exact_local_wechat_contact(frame, QUERY, SEARCH_BOUNDS)


def test_only_exact_contact_in_measured_sidebar_is_a_target():
    frame = search_frame()
    frame.rows.append(row('微信号：' + QUERY, 306, 120, 390, 137))
    assert match(frame) == (frame.rows[3], '测试顾问')
    frame.rows.reverse()
    assert match(frame)[0]['left'] == 111


@pytest.mark.parametrize('index,changes', [
    (1, {'text': '聊天记录'}), (1, {'confidence': .65}),
    (2, {'right': 303}), (2, {'text': '名字…'}), (2, {'confidence': .70}),
    (2, {'text': '包含：其他联系人'}), (2, {'left': 138}),
    (3, {'right': 304}), (3, {'top': 146}), (3, {'confidence': .80}),
    (3, {'text': '微信号：Lab_accoun'}), (3, {'text': '微信号：Lab_accountX'}),
    (3, {'text': '微信号：lab_account'}), (3, {'text': QUERY}),
    (3, {'text': '包含：微信号：' + QUERY}),
])
def test_incomplete_or_unrelated_rows_never_identify_customer(index, changes):
    frame = search_frame()
    frame.rows[index].update(changes)
    assert match(frame) is None


def test_matching_id_in_group_section_only_is_ignored():
    frame = search_frame()
    frame.rows[3]['text'] = '微信号：another_account'
    frame.rows[6]['text'] = '微信号：' + QUERY
    assert match(frame) is None


def test_earlier_search_sections_do_not_supply_a_nickname_or_duplicate_id():
    frame = search_frame()
    for item in frame.rows[1:]:
        item['top'] += 50
        item['bottom'] += 50
    frame.rows += [row('最近使用', 62, 69, 120, 86),
                   row('微信号：' + QUERY, 112, 92, 242, 107)]
    assert match(frame) == (frame.rows[3], '测试顾问')


def test_matching_id_with_multiple_hits_is_ambiguous_even_for_low_confidence_second_hit():
    frame = search_frame()
    frame.rows[4:] = [row('另一位顾问', 110, 160, 185, 178),
                      {**row('微信号：' + QUERY, 111, 182, 235, 196), 'confidence': .6}]
    assert match(frame) is None


@pytest.mark.parametrize('other', [
    row('另一段名字', 178, 101, 235, 118),
    row('X', 236, 124, 247, 138),
    row('聊天记录', 62, 88, 118, 99),
])
def test_other_section_and_separate_ocr_fragments_are_not_combined(other):
    frame = search_frame()
    frame.rows.append(other)
    assert match(frame) is None


def test_no_sidebar_separators_or_no_search_anchor():
    frame = search_frame()
    assert exact_local_wechat_contact(frame, QUERY, None) is None
    frame.image = Image.new('RGB', frame.image.size, 'white')
    assert match(frame) is None
