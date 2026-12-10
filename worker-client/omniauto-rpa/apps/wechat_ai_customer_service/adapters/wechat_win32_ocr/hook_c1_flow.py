"""Explicit WeChat 3.9 C1 OCR flow; default OCR routes are unchanged.

The controller consumes one current ROI per state. Native and screenshot replay
ports share the controller. An attempted submit is durable before the click;
UI disappearance alone never certifies delivery or admits a contact to AI.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import re
import time
import random
from pathlib import Path
from typing import Any, NamedTuple
from ..add_friend_contract import validate_add_friend_entry_click_contract
from ..add_friend_ocr import normalize_shortcode_caret
from .window_layout import chat_header_separator, cropped_chat_panel_left, chat_input_separator_candidates
from .text_normalization import joined_chat_title_rows
from .search_contact_row import exact_local_wechat_contact
from .c1_layout import (MAIN_REGIONS, main_regions, form_regions, valid_rect, main_key,
                        main_key_changes, layout_comparison)


class FlowStop(RuntimeError):
    pass


class InitializationStop(FlowStop):
    """A native initialization guard stopped before the business flow existed.

    Only NativeUI's initialization boundary creates this result. A generic
    factory exception or an interrupted process is not proof of no action.
    Window activation may have occurred; no lookup, remark or invite has run.
    """
    def __init__(self, code, outcome):
        super().__init__(code)
        # Invalid native geometry/DPI may itself be the reason for stopping.
        # Preserve that diagnostic as unavailable, never a valid numeric fact,
        # so NaN/Infinity cannot prevent the stopped result from being saved.
        self.outcome = json.loads(json.dumps(outcome),
            parse_constant=lambda value: {'unavailable_number': value})


def clean(value: Any) -> str:
    return ''.join(str(value or '').split())


def box(row: dict) -> list[int]:
    return [int(row[k]) for k in ('left', 'top', 'right', 'bottom')]


def contains(rect: list[int], row: dict) -> bool:
    b = box(row)
    return rect[0] <= b[0] < b[2] <= rect[2] and rect[1] <= b[1] < b[3] <= rect[3]


@dataclass
class Frame:
    image: Any
    rows: list[dict]
    name: str
    hwnd: int = 0
    origin: tuple[int, int] = (0, 0)
    geometry: Any = None
    timestamp: float = 0
    text_scope: str = 'system'
    search_bounds: list[int] | None = None


class ChatHeader(NamedTuple):
    bounds: list[int]
    rows: list[dict]
    body_start: int


def chat_header_geometry(frame: Frame) -> tuple[list[int], int] | None:
    """Measure the title on this observation. All chat crops start at client y=0."""
    if not frame.search_bounds or frame.image is None:
        return None
    _, top, _, bottom = frame.search_bounds
    row_height = bottom - top
    width, height = frame.image.size
    if row_height <= 0 or not 0 <= top < bottom < height:
        return None
    # The search control locates the header band on the neighbouring pane.
    limit = min(height, bottom + row_height)
    strip = frame.image.crop((0, 0, width, min(height, limit + row_height)))
    panel_left = cropped_chat_panel_left(strip, int(width * .025))
    if panel_left is None:
        return None
    line = chat_header_separator(strip, left=panel_left, right=width,
                                 anchor_bottom=(top + bottom) // 2, upper_limit=limit,
                                 measured_row_height=row_height)
    if line is None:
        return None
    title_bounds = [panel_left, max(0, top - row_height // 2), width, line.top]
    return title_bounds, line.content_start


def chat_header(frame: Frame) -> ChatHeader | None:
    geometry = chat_header_geometry(frame)
    if geometry is None:
        return None
    title_bounds, body_start = geometry
    panel_left, _, _, title_bottom = title_bounds
    rows = []
    for row in frame.rows:
        region = row.get('ocr_region_name')
        if region is not None:
            if region != 'chat_header_bounds':
                continue
            if (not contains(title_bounds, row) or row['top'] <= title_bounds[1]
                    or row['bottom'] >= title_bottom or row['left'] <= panel_left
                    or row['right'] >= title_bounds[2]):
                return None  # A fragment at the crop edge cannot identify a customer.
        if (row['top'] < title_bottom and row['bottom'] > title_bounds[1]
                and row['right'] > panel_left):
            if not contains(title_bounds, row):
                return None  # A clipped/ambiguous title cannot prove identity.
            rows.append(row)
    return ChatHeader(title_bounds, rows, body_start)


def chat_observation_regions(frame: Frame) -> dict[str, list[int]]:
    geometry = chat_header_geometry(frame)
    if geometry is None:
        return {}
    title, body_start = geometry
    regions = {'chat_header_bounds': title}
    if frame.name == 'chat_header':
        return regions
    left, _, right, _ = title
    bottom = frame.image.height
    candidates = chat_input_separator_candidates(
        frame.image, left=left, right=right, body_start=body_start)
    if not candidates:
        return {}
    input_top = min(y for y, _ in candidates)
    regions['message_viewport_bounds'] = [left, body_start, right, input_top]
    regions['input_panel_bounds'] = [left, input_top, right, bottom]
    return regions


def complete_chat_title(title_rows: list[dict]) -> str | None:
    if not title_rows or not all(r.get('confidence', 0) >= .90 and clean(r.get('text')) for r in title_rows):
        return None
    titles = joined_chat_title_rows(title_rows)
    return titles[0].strip() if len(titles) == 1 else None


def matching_contact_title(card: Frame, button: dict, title_rows: list[dict]) -> str | None:
    """Match the complete first name group against the conversation header.

    Keep uncertain OCR pieces until the whole group is checked. Neither a
    prefix/suffix nor a later card field can become an alternative identity.
    Same-line joining is shared with OCR; wrapped card lines stay one name.
    """
    title = clean(complete_chat_title(title_rows))
    if not title:
        return None
    rows = sorted((r for r in card.rows
                   if 15 <= r['top'] and r['bottom'] < button['bounds'][1]-20),
                  key=lambda r: ((r['top']+r['bottom'])/2, r['left']))
    if not rows:
        return None
    # Locate the first name block before comparing any text, independently of
    # which fragment happens to match the title. Do not restart at later rows.
    lines = []
    for row in rows:
        y = (row['top']+row['bottom'])/2
        if lines and abs(y-(lines[-1][0]['top']+lines[-1][0]['bottom'])/2) <= 12:
            lines[-1].append(row)
        else:
            lines.append([row])
    name_parts = []
    previous_bottom = None
    first_left = min(r['left'] for r in lines[0])
    for line in lines:
        top = min(r['top'] for r in line)
        left = min(r['left'] for r in line)
        if previous_bottom is not None and (top-previous_bottom > 15 or abs(left-first_left) > 20):
            break
        if any(r.get('confidence', 0) < .90 or not clean(r.get('text')) for r in line):
            return None
        pieces = joined_chat_title_rows(line)
        if len(pieces) != 1:
            return None
        name_parts.append(clean(pieces[0]))
        previous_bottom = max(r['bottom'] for r in line)
    name = ''.join(name_parts)
    return title if name and name == title else None


def direct_friend_chat_verified(card: Frame, button: dict, chat: Frame) -> bool:
    """Read-only evidence of the direct-chat branch, never friend-age/admission proof.

    Match a full chat title to contiguous name rows above the original add
    button, then require WeChat's added-contact notice for that same title.
    Wrapped names/notices are supported without guessing shortened names.
    """
    header = chat_header(chat)
    if header is None:
        return False
    matched = matching_contact_title(card, button, header.rows)
    if matched is None:
        return False
    # Ignore only typography/spacing; the customer name and full notice stay exact.
    normalize = lambda text: clean(text).translate(str.maketrans({'，': ',', '。': '.'}))
    expected = normalize('你已添加了' + matched + '，现在可以开始聊天了。')
    body = sorted((r for r in chat.rows if r.get('ocr_region_name', 'message_viewport_bounds') == 'message_viewport_bounds'
                   and r.get('confidence', 0) >= .90 and r['top'] >= header.body_start),
                  key=lambda r: (r['top'], r['left']))
    for start in range(len(body)):
        text = ''
        for row in body[start:start+3]:
            if text and row['top']-previous['bottom'] > 15:
                break
            text += clean(row.get('text')); previous = row
            if normalize(text) == expected:
                return True
    return False


def unique_text(frame: Frame, labels: tuple[str, ...], *, region=None) -> dict:
    matches = [r for r in frame.rows if clean(r.get('text')) in labels
               and float(r.get('confidence', 0)) >= .80 and (region is None or contains(region, r))]
    if len(matches) != 1:
        raise FlowStop('OCR_ANCHOR_MISSING_OR_AMBIGUOUS')
    return matches[0]


def components(image, kind: str) -> list[list[int]]:
    """Actual filled pixel components, never screenshot annotation outlines."""
    import numpy as np
    import cv2
    a = np.array(image.convert('RGB'))
    r, g, b = a[:, :, 0].astype(int), a[:, :, 1].astype(int), a[:, :, 2].astype(int)
    if kind == 'green':
        mask = (g > 125) & (r < 85) & (b < 170) & (g-r > 65) & (g-b > 20)
    elif kind == 'white':
        mask = (r >= 250) & (g >= 250) & (b >= 250)
    elif kind == 'chat_send_button':
        # Neutral fill of the idle 3.9 composer button, distinct from the chat pane.
        mask = (r >= 225) & (r <= 240) & (abs(r-g) <= 2) & (abs(r-b) <= 2)
    elif kind == 'notice_button':
        mask = (r >= 236) & (r <= 248) & (abs(r-g) <= 2) & (abs(r-b) <= 2)
    elif kind == 'search':
        mask = (((r >= 210) & (r <= 229)) | ((r >= 248) & (r <= 249))) & (abs(r-g) <= 2) & (abs(r-b) <= 2)
    else:
        raise ValueError(kind)
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype('uint8'), 8)
    result = []
    for x, y, w, h, area in stats[1:count]:
        if w >= 70 and h >= 22 and area/(w*h) >= .65:
            result.append([int(x), int(y), int(x+w), int(y+h)])
    return result


def target(frame: Frame, row: dict, *, filled: str | None = None) -> dict:
    b = box(row)
    if filled:
        candidates = [c for c in components(frame.image, filled) if contains(c, row)]
        if len(candidates) != 1:
            raise FlowStop('PIXEL_CONTROL_MISSING_OR_AMBIGUOUS')
        b = candidates[0]
    return {'bounds': b, 'point': [(b[0]+b[2])//2, (b[1]+b[3])//2], 'frame': frame.name}


def empty_search(frame: Frame, cached_bounds=None) -> dict:
    w, h = frame.image.size
    if cached_bounds is not None and not valid_rect(cached_bounds, w, h):
        raise FlowStop('SEARCH_STARTUP_LAYOUT_INVALIDATED')
    # The default grey 搜索 placeholder is an empty input, not a query.
    aliases = ('搜索', 'Q搜索', 'O搜索', '0搜索', '搜素', 'Q搜素', 'O搜素', '0搜素')
    if not any(clean(r.get('text')) in aliases for r in frame.rows):
        b = list(cached_bounds) if cached_bounds is not None else search_control_bounds(frame)
        if cached_bounds is None:
            b = focused_empty_bounds(frame, b)
        else:
            focused_search_empty_pixels(frame.image.crop(tuple(b)), rows=frame.rows, origin=b[:2])
        return {'bounds':b,'point':[(b[0]+b[2])//2,(b[1]+b[3])//2],'frame':frame.name,'proof':'focused_empty_pixels'}
    row = unique_text(frame, aliases, region=[0, 0, w, h])
    if cached_bounds is None:
        result = target(frame, row, filled='search')  # Startup / standalone replay only.
    else:
        b = list(cached_bounds)
        if not contains(b,row):raise FlowStop('SEARCH_CONTROL_GEOMETRY_CHANGED')
        result = {'bounds':b,'point':[(b[0]+b[2])//2,(b[1]+b[3])//2],'frame':frame.name}
    # Restrict the control to the left header; Q is an OCR rendering of the
    # magnifier, admitted only inside the actual neutral input pixels.
    b = result['bounds']
    if b[1] < 8 or b[3] > h or b[2]-b[0] > .6*w:
        raise FlowStop('SEARCH_CONTROL_OUT_OF_REGION')
    # A placeholder is insufficient when another OCR row still contains a query.
    aliases = {'搜索', 'Q搜索', 'O搜索', '0搜索', '搜素', 'Q搜素', 'O搜素', '0搜素'}
    for other in frame.rows:
        value = clean(other.get('text'))
        icon = value in {'Q','O','0'} and other['right'] <= b[0]+(b[3]-b[1])*.75
        if contains(b, other) and value and value not in aliases and not icon:
            raise FlowStop('SEARCH_QUERY_REMAINS')
    return result


def search_control_bounds(frame: Frame, *, region=None) -> list[int]:
    if frame.name != 'header':raise FlowStop('SEARCH_FRAME_INVALID')
    w,h = frame.image.size
    choices = [c for c in components(frame.image,'search') + components(frame.image,'white')
               if c[1]>=8 and c[3]<=h and c[2]-c[0]<=.6*w
               and (region is None or (region[0]<=c[0]<c[2]<=region[2]
                                       and region[1]<=c[1]<c[3]<=region[3]))]
    if len(choices)!=1:raise FlowStop('SEARCH_CLEANUP_CONTROL_UNRESOLVED')
    return choices[0]


def focused_search_empty_pixels(image, *, rows=(), origin=(0, 0)) -> None:
    from ..search_control_icons import empty_pixel_error
    left, top = origin
    bounds = [left, top, left+image.width, top+image.height]
    one_boxes = [(r['left']-left, r['top']-top, r['right']-left, r['bottom']-top)
                 for r in rows if clean(r.get('text')) == '1' and contains(bounds, r)]
    error = empty_pixel_error(image, one_boxes=one_boxes)
    if error:
        raise FlowStop(error)


def focused_empty_bounds(frame: Frame, bounds: list[int]) -> list[int]:
    # Antialiased borders may lie outside the neutral-fill component at higher
    # DPI. Only extend symmetrically nearby, and still prove EVERY native pixel
    # including the border. Never erase/rescale observed text to make it match.
    error = None
    radius = max(1, round((bounds[3]-bounds[1])*.15))
    for margin in range(radius+1):
        b = [bounds[0]-margin, bounds[1]-margin, bounds[2]+margin, bounds[3]+margin]
        if b[0] < 0 or b[1] < 8 or b[2] > frame.image.width or b[3] > frame.image.height:
            continue
        try:
            focused_search_empty_pixels(frame.image.crop(tuple(b)), rows=frame.rows, origin=b[:2])
            return b
        except FlowStop as exc:
            if error is None or str(exc) == 'SEARCH_EMPTY_CARET_OR_TEXT_UNRESOLVED':
                error = exc
    raise error or FlowStop('SEARCH_EMPTY_STYLE_UNSUPPORTED')


def search_clear_target(frame: Frame, cached_bounds=None) -> dict:
    """Only a unique circle-X inside the current search input can clear it."""
    from ..search_control_icons import clear_icon_candidates
    if frame.name != 'header':raise FlowStop('SEARCH_FRAME_INVALID')
    b = list(cached_bounds) if cached_bounds is not None else search_control_bounds(frame)
    height = b[3]-b[1]
    candidates = clear_icon_candidates(frame.image,
        search_bounds=[b[2]-height, b[1], b[2], b[3]])
    if len(candidates) != 1:
        raise FlowStop('SEARCH_CLEAR_ICON_MISSING_OR_AMBIGUOUS')
    return {**candidates[0], 'frame': frame.name}


def search_query(frame: Frame, query: str, *, bounds=None) -> dict:
    w, h = frame.image.size
    upper = bounds if bounds is not None else [0, 0, w, min(h, 90)]
    if bounds is None:  # Standalone legacy replay has no startup control map.
        rows = [r for r in frame.rows if contains(upper, r) and r.get('text') == query]
    else:
        rows = [r for r in frame.rows if clean(r.get('text'))
                and r['left'] < upper[2] and r['right'] > upper[0]
                and r['top'] < upper[3] and r['bottom'] > upper[1]]
    # An exact row plus a separate extra character must not pass either.
    if (len(rows) != 1 or not contains(upper, rows[0]) or rows[0].get('text') != query
            or not float(rows[0].get('confidence', 0)) >= .80):
        raise FlowStop('SEARCH_QUERY_UNCONFIRMED')
    row = rows[0]
    return target(frame, row)


def restricted(frame: Frame) -> bool:
    tokens = ('操作频繁', '账号异常', '安全验证', '限制使用', '被限制', '稍后再试', '请重新登录')
    warnings = [r for r in frame.rows if any(token in clean(r.get('text')) for token in tokens)]
    if not warnings:
        return False
    if frame.text_scope != 'main_content':
        return True
    # Main-window OCR includes customer-controlled history, nicknames and input.
    # Those words alone never establish account state. A same-window notice
    # needs a bounded panel and a real confirmation/verification control;
    # native modal windows retain their own guard/system-surface checks.
    width, height = frame.image.size
    controls = [r for r in frame.rows if clean(r.get('text')) in
        {'确定', '确认', '知道了', '我知道了', '去验证', '开始验证', '重新登录'}
        and r.get('confidence', 0) >= .80]
    if not controls:
        return False
    for panel in components(frame.image, 'white'):
        x1,y1,x2,y2=panel
        if not (0 < x1 < x2 < width and 0 < y1 < y2 < height
                and x2-x1 >= width*.3 and y2-y1 >= 100):
            continue
        for control in controls:
            if not contains(panel,control) or control['top'] < y1+(y2-y1)*.55:
                continue
            if not any(contains(panel,r) and r['bottom'] < control['top']
                       and r.get('confidence',0) >= .80 for r in warnings):
                continue
            try:
                target(frame, control, filled='green')
            except FlowStop:
                continue
            return True
    return False


def lookup(frame: Frame, query: str, *, search_bounds=None, copy_query=None, local_wechat=False) -> dict:
    if restricted(frame):
        raise FlowStop('ACCOUNT_RESTRICTED')
    try:
        search_query(frame, query, bounds=search_bounds)
    except FlowStop as exc:
        if str(exc) != 'SEARCH_QUERY_UNCONFIRMED' or copy_query is None or not copy_query(frame, search_bounds, query):
            raise
    if local_wechat and search_bounds is not None:
        contact = exact_local_wechat_contact(frame, query, search_bounds)
        if contact is not None:
            row, name = contact
            return {**target(frame, row), 'contact_name': name}
    return target(frame, unique_text(frame, ('网络查找手机/QQ号', '网络查找手机／QQ号', '网络查找微信号', '网络查找微信号/手机号')))


def not_found_confirmation(frame: Frame) -> dict:
    """Match the entire lookup notice and its single button within the popup."""
    w, h = frame.image.size
    button = unique_text(frame, ('确定',), region=[0, h // 2, w, h])
    body = sorted((r for r in frame.rows if r is not button), key=lambda r: (r['top'], r['left']))
    if (not body or any(r.get('confidence', 0) < .80 or r['bottom'] >= button['top'] for r in body)):
        raise FlowStop('UNCONFIRMED_NOT_FOUND_NOTICE')
    message = re.sub(r'[，,。.]', '', ''.join(clean(r.get('text')) for r in body))
    if message.replace('帐号', '账号') != '无法找到该用户请检查你填写的账号是否正确':
        raise FlowStop('UNCONFIRMED_NOT_FOUND_NOTICE')
    controls = components(frame.image, 'notice_button')
    if len(controls) != 1 or not contains(controls[0], button):
        raise FlowStop('UNCONFIRMED_NOT_FOUND_NOTICE')
    return target(frame, button)


def classify_card(frame: Frame) -> tuple[str, dict | None]:
    if restricted(frame):
        raise FlowStop('ACCOUNT_RESTRICTED')
    texts = [clean(r.get('text')) for r in frame.rows]
    absent = any(any(t in s for t in ('该用户不存在', '用户不存在', '帐号不存在', '账号不存在', '无法找到该用户')) for s in texts)
    add = [r for r in frame.rows if clean(r.get('text')) == '添加到通讯录' and r.get('confidence', 0) >= .80]
    chat = [r for r in frame.rows if clean(r.get('text')) in ('发消息', '发送消息') and r.get('confidence', 0) >= .80]
    if sum((absent, bool(add), bool(chat))) != 1:
        raise FlowStop('CONTACT_RESULT_MISSING_OR_AMBIGUOUS')
    if absent:
        if frame.text_scope != 'contact_profile':
            # Only an independent contact profile can supply a bare result.
            not_found_confirmation(frame)
        return 'not_found', None
    if add:
        return 'new_contact', target(frame, unique_text(frame, ('添加到通讯录',)), filled='green')
    return 'already_friend', target(frame, unique_text(frame, ('发消息', '发送消息')), filled='green')


def graphical_lookup_title(frame: Frame, send: dict, title_bounds: list[int]) -> bool:
    """Observe a drawn nickname and the actual composer control, without reading a name."""
    import numpy as np
    width, height = frame.image.size
    # Within the chat ROI the title starts at the left inset. Exclude the
    # sidebar seam, OS caption buttons, menu, and the history below the header.
    _, top, _, bottom = title_bounds
    left = int(width * .025)
    title = np.asarray(frame.image.crop((left, top, int(width*.33), bottom)).convert('RGB'), dtype=int)
    background = np.median(title, axis=(0, 1))
    ys, xs = np.nonzero(np.max(np.abs(title-background), axis=2) >= 35)
    if len(xs) < 12 or int(xs.max())-int(xs.min()) < 4 or int(ys.max())-int(ys.min()) < 4:
        return False
    # An OCR word alone (e.g. in history) must not substitute for a button.
    buttons = [b for b in components(frame.image, 'chat_send_button')
               if b[0] >= width*.65 and b[1] >= height*.85 and contains(b, send)
               and b[2]-b[0] <= width*.25 and b[3]-b[1] <= height*.10]
    return len(buttons) == 1


def lookup_chat_visible(frame: Frame, *, allow_graphical_title: bool = False) -> bool:
    """Recognize the chat pane, not a contact card or words in a message.

    This is a read-only business observation, never identity/send permission.
    The native caller separately proves the guarded lookup and cleared search.
    """
    width, height = frame.image.size
    send = [r for r in frame.rows if clean(r.get('text')).translate(
        str.maketrans({'（':'(', '）':')'})) in {'发送(S)', '发送'}
        and r.get('confidence', 0) >= .90
        and r['left'] >= width*.65 and r['top'] >= height*.85
        and contains([0, 0, width, height], r)]
    send = [row for row in send if row.get('ocr_region_name', 'input_panel_bounds') == 'input_panel_bounds']
    if len(send) != 1:
        return False
    header = chat_header(frame)
    if header is None:
        return False
    titles = header.rows
    if titles:
        return complete_chat_title(titles) is not None
    return allow_graphical_title and graphical_lookup_title(frame, send[0], header.bounds)


def form_fields(frame: Frame) -> dict:
    unique_text(frame, ('申请添加朋友',))
    result = {}
    whites = components(frame.image, 'white')
    for key, label in [('greeting', '发送添加朋友申请'), ('remark', '备注名')]:
        row = unique_text(frame, (label,))
        below = [c for c in whites if 0 < c[1]-row['bottom'] < frame.image.height*.15
                 and c[0] <= row['left']+8 and c[2] >= row['right']
                 and c[2]-c[0] >= frame.image.width*.55
                 and c[3]-c[1] <= frame.image.height*.30]
        if len(below) != 1:
            raise FlowStop('INVITE_FIELD_MISSING_OR_AMBIGUOUS')
        b = below[0]
        result[key] = {'bounds': b, 'point': [(b[0]+b[2])//2, (b[1]+b[3])//2], 'frame': frame.name}
    if result['greeting']['bounds'][3] >= result['remark']['bounds'][1]:
        raise FlowStop('INVITE_FIELDS_OVERLAP')
    return result


def verify_fields(frame: Frame, greeting: str, remark: str, *, fields=None) -> dict:
    # Locate once before typing; the filled-page check reads only the shortcode
    # within that saved input region. OCR label bounds are not layout evidence.
    fields = form_fields(frame) if fields is None else fields
    rows = [r for r in frame.rows if contains(fields['remark']['bounds'], r)]
    actual = ''.join(clean(r.get('text')) for r in rows)
    expected = clean(remark)
    # Only the known single-row code+caret OCR shape is compatible. Separate
    # bars/other fragments remain ambiguous; exact task-code equality still owns
    # admission. Do not import the legacy any-eight-character candidate rule.
    if len(rows) == 1 and re.fullmatch(r'[A-Z0-9]{7,8}', expected):
        actual = normalize_shortcode_caret(actual, length=len(expected))
    if actual != expected or not rows or any(r.get('confidence', 0) < .90 for r in rows):
        raise FlowStop('INVITE_FIELD_VERIFICATION_FAILED')
    return fields


def invite_confirmation_target(frame: Frame) -> dict:
    # The filled review is one full-dialog capture. Limit system-message and
    # button recognition to the footer; greeting/remark text is user input.
    footer = form_regions(*frame.image.size)['footer']
    left, top = footer[:2]
    rows = [{**row, 'left':row['left']-left, 'right':row['right']-left,
             'top':row['top']-top, 'bottom':row['bottom']-top}
            for row in frame.rows if contains(footer, row)]
    # Crop the saved image in memory, not the screen. This preserves the old
    # footer-only pixel/button scope without another capture or OCR call.
    view = Frame(frame.image.crop(footer), rows, frame.name)
    if restricted(view):raise FlowStop('ACCOUNT_RESTRICTED')
    button = target(view, unique_text(view, ('确定',)), filled='green')
    x1, y1, x2, y2 = button['bounds'];x, y = button['point']
    return {**button, 'bounds':[x1+left,y1+top,x2+left,y2+top], 'point':[x+left,y+top]}


class SubmitJournal:
    """Exclusive, fsynced pre-click record; failed/unknown attempts are retained."""
    def __init__(self, path: Path, *, clock=None):
        self.path = path
        self.clock = clock

    def begin(self, query: str, greeting: str, remark: str):
        import os
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {'submit_attempted': True, 'outcome': 'unknown', 'time_utc': self.clock.now().timestamp() if self.clock else time.time(),
                  'query_sha256': hashlib.sha256(query.encode()).hexdigest(),
                  'greeting_sha256': hashlib.sha256(greeting.encode()).hexdigest(),
                  'remark_sha256': hashlib.sha256(remark.encode()).hexdigest()}
        if self.clock:
            record.update(local_time_utc=time.time(), clock_source='authenticated_backend_heartbeat',
                          clock_evidence=self.clock.evidence())
        with self.path.open('x', encoding='utf-8') as stream:
            json.dump(record, stream);stream.flush();os.fsync(stream.fileno())


def run_flow(ui, *, phone: str, wechat: str = '', verify_message: str, remark_name: str,
             remark_code: str, journal: SubmitJournal) -> dict:
    validated = validate_add_friend_entry_click_contract(phone=phone, wechat=wechat,
        verify_message=verify_message, remark_name=remark_name, remark_code=remark_code)
    report = {'status': 'stopped', 'submit_attempted': False, 'delivery_confirmed': False,
              'ai_admission': False, 'cleanup': 'not_started', 'steps': []}
    query = validated['query']
    if (not validated['ok'] or not re.fullmatch(r'1[0-9]{10}' if phone else r'[a-zA-Z0-9_-]{2,64}', query)
            or not re.fullmatch(r'[A-Z0-9]{7,8}', remark_code)
            or any('\n' in s or '\r' in s or '\t' in s for s in (verify_message, remark_name))
            or len(verify_message) > 40 or len(remark_name) > 20):
        report['error_code'] = 'TASK_PAYLOAD_INVALID';return report
    if journal.path.exists():
        report['error_code'] = 'PREVIOUS_SUBMIT_ATTEMPT_REQUIRES_REVIEW';return report
    search_owned = False
    lookup_attempted = False
    form_open = False
    form_transition = False
    def progress(name,state,note=None):
        try:
            callback=getattr(ui,'on_progress',None)
            if callback is not None:callback(name,state,note)
        except Exception:pass
    def step(name, *, progress_only=False):
        ui.guard_phase = name
        # Added display boundaries do not add synchronous account checks.
        # Lookup capture adopts/checks a possible new contact surface itself;
        # every actual capture/click/input retains its native action guards.
        if not progress_only:ui.guard()
        if report['steps']:progress(report['steps'][-1],'done')
        report['steps'].append(name);progress(name,'current')
    try:
        step('search_empty')
        if hasattr(ui,'verified_empty_search'):
            frame,t = ui.verified_empty_search()
        else:
            frame = ui.capture('header');t = empty_search(frame)
        step('search_input', progress_only=True)
        ui.click(frame, t, 'focus_main_search')
        search_owned = True
        ui.owned_search_query = query
        ui.replace(frame, query)
        step('query_verified_and_network_lookup')
        frame = ui.capture('lookup')
        local_wechat = bool(wechat and not phone)
        t = (ui.lookup_target(frame, query, local_wechat=local_wechat) if hasattr(ui, 'lookup_target')
             else lookup(frame, query, search_bounds=frame.search_bounds, local_wechat=local_wechat))
        contact_name = t.get('contact_name')
        # A click can reach WeChat even if the call raises before returning.
        lookup_attempted = True
        ui.click(frame, t, 'open_local_contact' if contact_name else 'network_lookup')
        step('contact_result', progress_only=True)
        frame = ui.capture('card')
        # Classify the returned surface before interpreting words as card
        # buttons: old chat messages can themselves say "发消息"/"用户不存在".
        # Neither its nickname nor historical acceptance text proves identity.
        observe = getattr(ui, 'existing_chat_after_lookup', None)
        frame, observation = observe(frame) if observe is not None else (frame, None)
        if contact_name:
            # A local contact opens a chat. Never interpret a retained list or
            # text inside a chat as a new-contact card, even on a failed click.
            if observation is None or observation.get('basis') != 'local_contact_opened_chat':
                raise FlowStop('LOOKUP_RESULT_UNCONFIRMED')
            header = chat_header(frame)
            observation['chat_title_matches_contact'] = bool(header and complete_chat_title(header.rows) == contact_name)
            if observation['chat_title_matches_contact']:
                report.update(status='already_friend', existing_friend_observation=observation)
                progress('contact_result', 'done', 'already_friend')
                return report
        if observation is not None:
            report.update(status='existing_friend_unconfirmed',
                error_code='EXISTING_CHAT_NOT_CONFIRMED',
                existing_friend_observation=observation)
            progress('contact_result', 'error', 'failed')
            return report
        kind, t = classify_card(frame)
        if kind == 'not_found':
            report['status'] = 'not_found';progress('contact_result','error','not_found');return report
        if kind == 'already_friend':
            # Keep the observed card even if opening or reading the chat fails.
            report.update(status='existing_friend_unconfirmed',
                          existing_friend_observation={'basis': 'contact_card_chat_button'})
            ui.click(frame, t, 'open_existing_chat')
            ui.existing_chat_verified(frame, t)
            report['status'] = 'already_friend';progress('contact_result','done','already_friend');return report
        # From this point a click may have opened a new surface even if the
        # subsequent observation fails. Never clean up through the old card.
        step('invite_form_open', progress_only=True)
        form_transition = True
        ui.click(frame, t, 'open_invite_form')
        transition = ui.select_invite_dialog(frame, t)
        if transition in {'direct_friend', 'add_returned_to_main'}:
            form_transition = False
            report.update(status='direct_friend', error_code='FRIEND_ADDED_WITHOUT_VERIFICATION',
                          direct_friend_observation=({'basis': 'matching_chat_title_and_added_notice',
                            'query_sha256': hashlib.sha256(query.encode()).hexdigest()}
                            if transition == 'direct_friend' else ui.add_return_observation))
            progress('invite_form_open', 'error', 'failed')
            return report
        form_open = True
        step('invite_form_fields')
        frame = ui.capture('fields')
        fields = form_fields(frame)
        report['form_layout'] = {'source_frame':frame.name, 'hwnd':frame.hwnd,
                                 'origin':frame.origin, 'geometry':frame.geometry,
                                 'field_bounds':{key:list(value['bounds']) for key,value in fields.items()}}
        ui.click(frame, fields['greeting'], 'focus_greeting')
        ui.replace(frame, verify_message)
        # Reuse this form's positions. NativeUI still checks focus, frame
        # identity, window geometry and occlusion before each input operation.
        ui.click(frame, fields['remark'], 'focus_remark')
        ui.replace(frame, remark_name)
        step('verify_remark_shortcode')
        frame = ui.capture('fields_filled')
        layout = report['form_layout']
        verification = {'mode': 'remark_shortcode_only', 'verified': False, 'greeting_readback_calls': 0}
        report['field_verification'] = verification
        try:
            verify_fields(frame, verify_message, remark_name, fields=fields)
        except FlowStop as exc:
            if str(exc) != 'INVITE_FIELD_VERIFICATION_FAILED' or remark_name != remark_code:
                raise
            if (frame.hwnd != layout['hwnd'] or frame.origin != layout['origin']
                    or frame.geometry != layout['geometry']):
                raise FlowStop('STALE_ROI_FRAME') from exc
            verification['method'] = 'clipboard'
            result = ui.copy_remark_once(frame, fields['remark'])
            if result.get('available') and result.get('source_verified') is True:
                verification['copy_result'] = 'match' if result['value'] == remark_code else 'mismatch'
            else:
                verification['copy_result'] = 'unconfirmed'
            verification['verified'] = verification['copy_result'] == 'match'
        else:
            verification['method'] = 'ocr'
            verification['verified'] = True
        button = None
        if verification['verified']:
            try:
                button = invite_confirmation_target(frame)
            except FlowStop as exc:
                if str(exc) not in {'OCR_ANCHOR_MISSING_OR_AMBIGUOUS', 'PIXEL_CONTROL_MISSING_OR_AMBIGUOUS'}:
                    raise
                verification['confirm_target_unconfirmed'] = True
        if button is None:
            report.update(status='remark_unconfirmed', error_code='INVITE_REMARK_UNCONFIRMED')
            ui.cancel_invite(frame, layout['hwnd'])
            form_open = form_transition = False
            report['invite_cancelled'] = True
            report['cancelled_query_sha256'] = hashlib.sha256(query.encode()).hexdigest()
            progress('verify_remark_shortcode', 'error', 'failed')
            return report
        step('confirm_once')
        ui.guard()
        journal.begin(query, verify_message, remark_name)
        report['submit_attempted'] = True
        ui.click(frame, button, 'confirm_invite_once')
        outcome = ui.observe_submit()
        form_open = outcome.get('form_open', True)
        form_transition = not outcome.get('form_closed', False)
        report['submission_observation'] = outcome
        # Even a dismissed form is just local submission evidence. Recipient
        # confirmation or an explicit sent signal is needed for delivery.
        report['status'] = 'submitted_pending_recipient' if outcome.get('form_closed') else 'submission_unknown'
        progress('confirm_once','done' if outcome.get('form_closed') else 'waiting','recipient' if outcome.get('form_closed') else 'failed')
        if outcome.get('restricted'):report['error_code'] = 'ACCOUNT_RESTRICTED'
        return report
    except FileExistsError:
        report['error_code'] = 'PREVIOUS_SUBMIT_ATTEMPT_REQUIRES_REVIEW'
    except Exception as exc:
        code = str(exc)
        failure = code if re.fullmatch('[A-Z_]+', code) else 'C1_ACTION_FAILED'
        if report['status'] == 'remark_unconfirmed':
            report['cleanup_error_code'] = failure
        else:
            report['error_code'] = failure
        details = getattr(ui, 'exception_diagnostic', None)
        if details is not None:report['exception'] = details(exc)
        if report['submit_attempted']:report['status'] = 'submission_unknown'
        if report['steps']:progress(report['steps'][-1],'waiting' if report['submit_attempted'] else 'error','failed')
    finally:
        if getattr(ui, 'window_events', None):
            report['window_events'] = ui.window_events
        if search_owned and not form_open and not form_transition:
            try:
                progress('cleanup','current')
                ui.guard_phase = 'cleanup'
                if report['status'] == 'not_found' and hasattr(ui, 'dismiss_not_found_popup'):
                    ui.dismiss_not_found_popup(frame)
                ui.clear_search()
                progress('cleanup','done')
                report['cleanup'] = 'search_empty_verified'
                if getattr(ui, 'cleanup_action', None):
                    report['cleanup_action'] = ui.cleanup_action
            except Exception as exc:
                progress('cleanup','error','failed')
                report['cleanup'] = 'failed_preserve_business_outcome'
                code = str(exc)
                report['cleanup_error_code'] = code if re.fullmatch('[A-Z_]+', code) else 'SEARCH_CLEANUP_FAILED'
                details = getattr(ui, 'exception_diagnostic', None)
                if details is not None:report['cleanup_exception'] = details(exc)
        elif form_open:
            report['cleanup'] = 'deferred_invite_dialog_still_open'
        elif form_transition:
            report['cleanup'] = 'deferred_invite_dialog_unconfirmed'
        if getattr(ui, 'cleanup_fallback_used', False):
            report['cleanup_fallback_used'] = True
        if getattr(ui, 'cleanup_control_match', None):
            report['cleanup_control_match'] = ui.cleanup_control_match
        if getattr(ui, 'guard_failures', None):
            report['guard_failures'] = list(ui.guard_failures)
        if (report['status'] == 'stopped' and not lookup_attempted
                and report['submit_attempted'] is False and not journal.path.exists()
                and report['cleanup'] == 'search_empty_verified' and not report.get('guard_failures')):
            report['search_stopped_before_lookup'] = True
        if getattr(ui, 'layout_reuse', None):
            report['layout_reuse'] = ui.layout_reuse
        if getattr(ui, 'evidence_state', None) is not None:
            report['evidence'] = ui.evidence_state
        recorder = getattr(ui, 'record_outcome_diagnostic', None)
        if recorder is not None:
            try:
                recorder(report)
            except Exception as exc:
                fallback = getattr(ui, 'record_capture_error', None)
                if fallback is not None:fallback('diagnostics/outcome.json', exc, report)
    return report


class NativeUI:
    """Bounded ROI capture + original humanized input, with per-frame guards."""
    def __init__(self, ops, hwnd: int, pid: int, evidence: Path, identity_guard, *, organized_evidence=False, diagnostics=None, search_control_cache=None, require_startup_search_cache=False, activate_on_init=True):
        self.diagnostics = diagnostics
        self.search_control_cache = search_control_cache if search_control_cache is not None else {}
        self.require_startup_search_cache = require_startup_search_cache
        self.evidence_state = {'frames': [], 'failures': []}
        self.guard_phase = 'initialization'
        self.guard_operation = 'create_ui'
        try:
            self._initialize(ops, hwnd, pid, evidence, identity_guard, organized_evidence=organized_evidence,
                             activate_on_init=activate_on_init)
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.initialization_failure(exc, self)
            if isinstance(exc, FlowStop):
                outcome = {
                    'status': 'stopped', 'submit_attempted': False,
                    'delivery_confirmed': False, 'ai_admission': False,
                    'cleanup': 'not_started', 'steps': [],
                    'error_code': str(exc), 'initialization_stopped': True,
                    'exception': self.exception_diagnostic(exc),
                    'guard_failures': list(getattr(self, 'guard_failures', [])),
                    'evidence': self.evidence_state,
                }
                raise InitializationStop(str(exc), outcome) from exc
            raise

    def _initialize(self, ops, hwnd, pid, evidence, identity_guard, *, organized_evidence, activate_on_init):
        self.ops, self.main, self.pid = ops, hwnd, pid
        self.current = hwnd;self.evidence = evidence;self.identity_guard = identity_guard
        self.organized_evidence = organized_evidence
        if not ops.ensure_dpi_awareness_status().get('per_monitor_aware'):
            raise FlowStop('DPI_AWARENESS_UNVERIFIED')
        self.initial = ops.get_window_geometry(hwnd)
        self.dpi = ops.window_dpi_scale(hwnd)
        self.count = 0;self.ocr_count = 0;self.last_frame = None
        self.greeting_expected = None
        self.clipboard_field_events = []
        self.window_events = []
        self.lookup_visible_windows = None
        evidence.mkdir(parents=True, exist_ok=True)
        self.screenshot_evidence = evidence/'screenshots' if organized_evidence else evidence
        self.ocr_evidence = evidence/'ocr' if organized_evidence else evidence
        self.screenshot_evidence.mkdir(parents=True, exist_ok=True)
        self.ocr_evidence.mkdir(parents=True, exist_ok=True)
        from .hook_c1 import accepted_main_window_plan, classify_visible_other_windows
        accepted = accepted_main_window_plan(self.initial, ops.get_window_client_geometry(hwnd),
                                            self.dpi, ops.screen_work_area(hwnd))
        if not accepted['ok']:
            self._guard_stop('initial_window_size_rejected', code='ACCEPTED_WINDOW_SIZE_CHANGED',
                             observed={'geometry': self.initial, 'accepted_plan': accepted, 'tolerance': 6})
        inventory = classify_visible_other_windows(ops, hwnd, pid)
        blockers = inventory['blocking_window_details']
        if blockers:
            inventory['observed_at_unix'] = time.time()
            # Keep the exact enumeration that triggered the stop. The screen
            # grab is a later observation and never authorizes another action.
            try:
                self._capture_blocking_window(next((w for w in blockers if w['foreground']), blockers[0]))
            finally:
                self._guard_stop('visible_wechat_window_blocked', code='CLOSE_WECHAT_POPUP_FIRST',
                                 observed=inventory)
        if activate_on_init:
            ops.activate_window(hwnd, foreground_only=True)
        self.guard()

    def _capture_blocking_window(self, window):
        """Only accept a render from the observed HWND; desktop pixels have no owner proof."""
        from .capture import render_window_for_evidence
        hwnd = window['hwnd']
        geometry = window['geometry']
        target = 'initial-window-blocker.png'
        frame = {'label': 'initial_window_blocker', 'hwnd': hwnd, 'geometry': geometry,
                 'action_authorized': False, 'ocr': 'not_requested', 'screenshot': 'not_produced',
                 'capture_method': 'print_window', 'capture_started_at_unix': time.time()}
        self.evidence_state['frames'].append(frame)
        gui = self.ops.win32gui

        def same_window():
            return (gui.IsWindow(hwnd) and gui.IsWindowVisible(hwnd)
                    and self.ops.win32process.GetWindowThreadProcessId(hwnd)[1] == self.pid
                    and gui.GetWindow(hwnd, 4) == window['owner_hwnd']
                    and gui.GetClassName(hwnd) == window['class'] and self.ops.get_window_geometry(hwnd) == geometry)

        try:
            width, height = geometry['width'], geometry['height']
            if width * height > 16_777_216:
                frame['reason'] = 'capture_area_too_large'
                return
            if not same_window():
                frame['reason'] = 'window_changed_before_capture'
                return
            image, reason = render_window_for_evidence(hwnd, self.ops.capture_window_image)
            if image is None or image.size != (width, height):
                frame['reason'] = reason or 'window_render_unavailable'
                return
            if not same_window():
                frame['reason'] = 'window_changed_during_capture'
                return
            if all(low == high for low, high in image.getextrema()):
                frame['reason'] = 'empty_window_render'
                return
            image.thumbnail((1600, 1200))
            path = self.screenshot_evidence / target
            temporary = path.with_suffix('.tmp')
            try:
                image.save(temporary, format='PNG')
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            frame.update(screenshot='saved', screenshot_file=target, saved_size=list(image.size))
        except Exception as exc:
            frame['reason'] = type(exc).__name__
            self.record_capture_error('screenshots/' + target, exc,
                                      {'evidence': self.evidence_state, 'error_code': 'CLOSE_WECHAT_POPUP_FIRST'})

    def exception_diagnostic(self, exc):
        diagnostics = getattr(self, 'diagnostics', None)
        details = diagnostics.details(exc, self) if diagnostics is not None else {
            'exception_type': type(exc).__name__, 'phase': getattr(self, 'guard_phase', None),
            'operation': getattr(self, 'guard_operation', None)}
        return details

    def record_capture_error(self, target, exc, report):
        diagnostics = getattr(self, 'diagnostics', None)
        if diagnostics is not None:
            diagnostics.capture_failure(target, exc, report)
        else:
            state = report.setdefault('evidence', {'frames': [], 'failures': []})
            state['failures'].append({'target': target, **self.exception_diagnostic(exc)})

    def record_outcome_diagnostic(self, report):
        diagnostics = getattr(self, 'diagnostics', None)
        if diagnostics is not None:
            diagnostics.write('outcome.json', report)
        elif getattr(self, 'organized_evidence', False):
            folder = self.evidence/'diagnostics'
            folder.mkdir(parents=True, exist_ok=True)
            (folder/'outcome.json').write_text(json.dumps(report,ensure_ascii=False),encoding='utf-8')

    def _save_frame_material(self, target, writer):
        try:
            writer()
        except Exception as exc:
            self.record_capture_error(target, exc, {'evidence': self.evidence_state})
            raise  # Preserve the original write-failure stop, never authorize input.

    def _guard_stop(self, condition, *, code='WINDOW_FOCUS_OR_GEOMETRY_CHANGED', observed=None):
        """Best-effort metadata only; a failed diagnostic must never unblock input.

        observed holds the value used by the failed check. The supplemental
        snapshot is sampled afterwards and may already reflect a changed window.
        No titles, chat text, process paths, screenshots or Hook calls are read.
        """
        cache_key = getattr(self, 'search_control_cache', {}).get('key')
        if (condition in {'main_window_missing','main_geometry_changed','main_process_changed','main_dpi_changed'}
                or (self.current == self.main and condition in {'capture_geometry_changed','frame_geometry_changed'})):
            cache = getattr(self, 'search_control_cache', None)
            if cache is not None:cache.clear()
        try:
            failures = getattr(self, 'guard_failures', None)
            if failures is None:
                failures = self.guard_failures = []
            if len(failures) < 8:
                event = {'condition': condition, 'error_code': code,
                         'phase': getattr(self, 'guard_phase', 'initialization'),
                         'operation': getattr(self, 'guard_operation', 'guard'),
                         'time_utc': time.time(), 'observed': observed or {},
                         'expected': {'main_hwnd': self.main, 'current_hwnd': self.current,
                                      'pid': self.pid, 'main_geometry': dict(self.initial),
                                      'startup_layout_key': cache_key,
                                      'dpi': getattr(self, 'dpi', None)},
                         'snapshot': {}, 'read_errors': []}
                failures.append(event)
                o = self.ops; gui = o.win32gui
                def read(name, callback):
                    try:
                        value = callback()
                        event['snapshot'][name] = value
                        return value
                    except Exception as exc:
                        event['read_errors'].append({'field': name, 'type': type(exc).__name__})
                foreground = read('foreground_hwnd', gui.GetForegroundWindow)
                for name, hwnd in [('main', self.main), ('current', self.current), ('foreground', foreground)]:
                    if hwnd is None or not read(name + '_exists', lambda: bool(gui.IsWindow(hwnd))):
                        continue
                    read(name + '_pid', lambda: o.win32process.GetWindowThreadProcessId(hwnd)[1])
                    read(name + '_class', lambda: gui.GetClassName(hwnd))
                    read(name + '_visible', lambda: bool(gui.IsWindowVisible(hwnd)))
                    read(name + '_minimized', lambda: bool(gui.IsIconic(hwnd)))
                    read(name + '_geometry', lambda: o.get_window_geometry(hwnd))
                if hasattr(self, 'dpi'):
                    read('main_dpi', lambda: o.window_dpi_scale(self.main))
        except Exception:
            pass  # The original stop remains authoritative even if evidence fails.
        raise FlowStop(code)

    def _guard_main_window(self):
        self.identity_guard()
        o = self.ops;gui = o.win32gui
        if not gui.IsWindow(self.main):
            self._guard_stop('main_window_missing')
        if gui.IsIconic(self.main):
            self._guard_stop('main_window_minimized')
        if not gui.IsWindowVisible(self.main):
            self._guard_stop('main_window_hidden')
        geometry = o.get_window_geometry(self.main)
        if geometry != self.initial:
            self._guard_stop('main_geometry_changed', observed={'geometry': geometry})
        pid = o.win32process.GetWindowThreadProcessId(self.main)[1]
        if pid != self.pid:
            self._guard_stop('main_process_changed', observed={'pid': pid})
        if hasattr(self, 'dpi'):
            dpi = o.window_dpi_scale(self.main)
            if abs(dpi-self.dpi)>.01:
                self._guard_stop('main_dpi_changed', code='WINDOW_DPI_CHANGED', observed={'dpi': dpi})

    def guard(self, frame=None):
        self._guard_main_window()
        o = self.ops;gui = o.win32gui
        if not gui.IsWindow(self.current):
            self._guard_stop('current_window_missing')
        foreground = gui.GetForegroundWindow()
        if foreground != self.current:
            self._guard_stop('foreground_changed', observed={'foreground_hwnd': foreground})
        pid = o.win32process.GetWindowThreadProcessId(self.current)[1]
        if pid != self.pid:
            self._guard_stop('current_process_changed', observed={'pid': pid})
        if frame is not None:
            if frame.hwnd != self.current:
                self._guard_stop('frame_window_changed', code='STALE_ROI_FRAME', observed={'frame_hwnd': frame.hwnd})
            geometry = o.get_window_client_geometry(self.current)
            if geometry != frame.geometry:
                self._guard_stop('frame_geometry_changed', code='STALE_ROI_FRAME',
                                 observed={'geometry': geometry, 'frame_geometry': frame.geometry})
            age = time.monotonic()-frame.timestamp
            # The initial form frame supplies positions for two consecutive
            # inputs, not current text. Keep geometry/identity/last-frame guards;
            # the separate filled/confirmation captures still expire normally.
            if frame.name != 'fields' and age > 15:
                self._guard_stop('frame_expired', code='STALE_ROI_FRAME', observed={'age_seconds': age})
            if frame is not self.last_frame:
                self._guard_stop('frame_replaced', code='STALE_ROI_FRAME')

    def _bounds(self, label: str, w: int, h: int):
        if label in MAIN_REGIONS:
            if getattr(self, 'require_startup_search_cache', False):
                cache = self.search_control_cache
                geometry = self.ops.get_window_client_geometry(self.main)
                key = main_key(self.main, self.pid, geometry, self.dpi)
                self._check_search_cache(key, w, h)
                return tuple(cache['regions'][label])
            return main_regions(w, h)[label]  # Startup calibration / standalone replay.
        if label in {'direct_friend_chat', 'lookup_chat'}:
            # Both observations need the actual message/input divider. Their
            # left edge comes from the same calibrated chat region as titles.
            left, top, right, _ = self._bounds('chat_header', w, h)
            return left, top, right, h
        if label == 'search_empty':return tuple(self.search_empty_bounds)
        if label.startswith('fields') or label == 'footer':
            if getattr(self, '_invite_regions', None) is None:
                self._invite_regions = form_regions(w, h)
            key = 'review' if label == 'fields_filled' else ('fields' if label.startswith('fields') else 'footer')
            return self._invite_regions[key]
        raise ValueError(label)

    def _check_search_cache(self, key, width, height, *, check_regions=True):
        cache = self.search_control_cache
        regions = cache.get('regions', {})
        reasons = []
        comparison = layout_comparison(cache.get('key'), key)
        if not comparison['accepted']:
            reasons.append('key_mismatch')
        if not valid_rect(cache.get('bounds'), width, height):
            reasons.append('search_bounds_missing_or_invalid')
        if check_regions and (set(regions) != set(MAIN_REGIONS)
                              or any(not valid_rect(r, width, height) for r in regions.values())):
            reasons.append('regions_missing_or_invalid')
        if not reasons:
            # Retain the original map: successive small changes cannot ratchet
            # the tolerance. Coordinates are projected from the current client.
            self.layout_reuse = {**comparison, 'bounds': cache['bounds'],
                                 'screenshot_calls_added': 0, 'ocr_calls_added': 0}
            return
        # Snapshot before clearing: the same failure evidence is exported with
        # the original task outcome, even when capture has not yet started.
        observed = {**comparison, 'reasons': reasons, 'expected_key': cache.get('key'),
                    'observed_key': key, 'changed_fields': main_key_changes(cache.get('key'), key),
                    'cached_bounds': cache.get('bounds'), 'cached_regions': dict(regions),
                    'client_size': [width, height]}
        cache.clear()
        self._guard_stop('startup_search_layout_invalidated',
                         code='SEARCH_STARTUP_LAYOUT_INVALIDATED', observed=observed)

    def visible_wechat_windows(self):
        gui = self.ops.win32gui
        result = set()
        def collect(hwnd, _):
            if (gui.IsWindowVisible(hwnd)
                    and self.ops.win32process.GetWindowThreadProcessId(hwnd)[1] == self.pid):
                result.add(hwnd)
        gui.EnumWindows(collect, None)
        if len(result) > 32:
            raise FlowStop('WECHAT_WINDOW_INVENTORY_LIMIT')
        return result

    def record_window(self, stage, hwnd):
        # Metadata at the failing instant, no title, screenshot or credentials.
        self.identity_guard()
        event = self._window_metadata(stage, hwnd)
        if not hasattr(self, 'window_events'): self.window_events = []
        self.window_events.append(event)
        return event

    def _window_metadata(self, stage, hwnd):
        # Caller already verified identity; diagnostics need no second Hook call.
        gui = self.ops.win32gui
        event = {'stage': stage, 'hwnd': int(hwnd or 0)}
        chain = []
        if gui.IsWindow(hwnd):
            same = self.ops.win32process.GetWindowThreadProcessId(hwnd)[1] == self.pid
            event['same_process'] = same
            if same:
                event.update(window_class=gui.GetClassName(hwnd), visible=bool(gui.IsWindowVisible(hwnd)),
                             client=self.ops.get_window_client_geometry(hwnd))
                owner = gui.GetWindow(hwnd, 4); seen = {hwnd}
                while owner and owner not in seen and len(chain) < 8:
                    seen.add(owner)
                    same_owner = self.ops.win32process.GetWindowThreadProcessId(owner)[1] == self.pid
                    entry = {'hwnd': int(owner), 'same_process': same_owner, 'is_main': owner == self.main}
                    if same_owner: entry['window_class'] = gui.GetClassName(owner)
                    chain.append(entry)
                    if owner == self.main or not same_owner: break
                    owner = gui.GetWindow(owner, 4)
                event['owner_chain'] = chain
        return event

    def select_contact_surface(self):
        foreground = self.ops.win32gui.GetForegroundWindow()
        event = self.record_window('contact_result_foreground', foreground)
        if foreground == self.main:
            self.current = self.main
            return
        gui = self.ops.win32gui
        c = event.get('client', {})
        chain = event.get('owner_chain', [])
        owned = bool(chain and chain[-1]['is_main'] and all(e['same_process'] for e in chain))
        # WeChat may create an unowned popup on network lookup. It must have
        # become visible during this guarded click, remain inside the main
        # client, and still pass card OCR + actual green-button pixels.
        baseline = getattr(self, 'lookup_visible_windows', None)
        main = self.ops.get_window_client_geometry(self.main)
        newly_visible_unowned = (baseline is not None and foreground not in baseline
            and event.get('same_process') and not gui.GetWindow(foreground, 4)
            and c.get('screen_left', -1) >= main['screen_left']
            and c.get('screen_top', -1) >= main['screen_top']
            and c.get('screen_left', -1)+c.get('width', 0) <= main['screen_left']+main['width']
            and c.get('screen_top', -1)+c.get('height', 0) <= main['screen_top']+main['height'])
        excluded = {'popupshadow', 'Search2Wnd', 'ChatContactMenu', 'TrayNotifyWnd',
                    'tooltips_class32', 'EmotionTipWnd', 'SessionDragWnd'}
        if (not event.get('same_process') or not event.get('visible')
                or event.get('window_class') in excluded
                or not 250 <= c.get('width', 0) <= 650 or not 160 <= c.get('height', 0) <= 600
                or not (owned or newly_visible_unowned)):
            event['accepted'] = False
            raise FlowStop('UNEXPECTED_CONTACT_SURFACE')
        event.update(accepted=True, basis='same_process_owner_chain' if owned else 'newly_visible_unowned_card_candidate')
        self.current = foreground
        self.card_hwnd = foreground

    def capture(self, label: str) -> Frame:
        self.guard_operation = 'capture:' + label
        if not hasattr(self, 'evidence_state'):self.evidence_state = {'frames': [], 'failures': []}
        material = {'label': label, 'screenshot': 'not_produced', 'ocr': 'not_produced', 'action_authorized': False}
        self.evidence_state['frames'].append(material)
        # The one caret observation already waits in verified_empty_search.
        if label != 'search_empty':
            self.ops.humanized_action_sleep(1800, 2400) if label == 'card' else self.ops.humanized_action_sleep(450, 800)
        if label == 'card':
            self.select_contact_surface()
        self.guard()
        o = self.ops;c = o.get_window_client_geometry(self.current)
        bounds = ((0, 0, c['width'], c['height']) if label in {'card', 'not_found_notice'} and self.current != self.main
                  else self._bounds(label, c['width'], c['height']))
        left, top = c['screen_left']+bounds[0], c['screen_top']+bounds[1]
        captured_at=time.monotonic()
        image = o.try_image_grab((left, top, c['screen_left']+bounds[2], c['screen_top']+bounds[3]))
        material['capture_elapsed_ms'] = round((time.monotonic()-captured_at)*1000, 3)
        self.count += 1
        if image is None or image.size != (bounds[2]-bounds[0], bounds[3]-bounds[1]):
            raise FlowStop('ROI_CAPTURE_FAILED')
        # No second screenshot / full-frame fallback when OCR fails.
        screenshot = f'{self.count:02d}-{label}.png'
        material.update(screenshot='produced_not_saved', screenshot_file=screenshot)
        self._save_frame_material('screenshots/'+screenshot, lambda: image.save(
            getattr(self,'screenshot_evidence',self.evidence)/screenshot))
        material['screenshot'] = 'saved'
        geometry = o.get_window_client_geometry(self.current)
        if geometry != c:
            self._guard_stop('capture_geometry_changed', code='CAPTURE_GEOMETRY_CHANGED',
                             observed={'geometry': geometry, 'frame_geometry': c})
        self.guard()
        self.guard_operation = 'ocr:' + label
        ocr_image = image
        cleanup_header = label == 'header' and getattr(self, 'guard_phase', None) == 'cleanup'
        if label == 'lookup' or cleanup_header:
            from ..search_query_ocr import prepare_search_query_ocr
            observation = Frame(image, [], label, self.current, (left, top), c, captured_at)
            ocr_image, excluded = prepare_search_query_ocr(image, self.cached_search_bounds(observation))
            material['ocr_excluded_icon_bounds'] = excluded
            # The saved original + these exact rectangles/fill reconstruct the
            # OCR input without another screenshot, OCR call or required write.
            material['ocr_excluded_icon_fill'] = [255, 255, 255]
        frame = Frame(image, [], label, self.current, (left, top), c, captured_at)
        chat_capture = label in {'chat_header', 'direct_friend_chat', 'lookup_chat'}
        if chat_capture:
            frame.search_bounds = getattr(self, 'search_control_cache', {}).get('bounds')
            regions = chat_observation_regions(frame)
            material['ocr_region_bounds'] = regions
        ocr_started = time.monotonic()
        try:
            if chat_capture and regions:
                rows = o.recognize_chat_regions(image, regions, purpose=label, source='hook_c1')
                self.ocr_count += len(regions)
            else:
                # Keep system-warning diagnostics when geometry is unavailable.
                rows = o.run_ocr(ocr_image)
                self.ocr_count += 1
        except Exception as exc:
            if label != 'fields_filled':
                raise
            material['ocr_error_type'] = type(exc).__name__
            rows = []
        finally:
            material['ocr_elapsed_ms'] = round((time.monotonic()-ocr_started)*1000, 3)
        ocr_file = f'{self.count:02d}-{label}.json'
        material.update(ocr='produced_not_saved', ocr_file=ocr_file)
        self._save_frame_material('ocr/'+ocr_file, lambda: (getattr(self,'ocr_evidence',self.evidence)/ocr_file).write_text(
            json.dumps(rows,ensure_ascii=False),encoding='utf-8'))
        material['ocr'] = 'unavailable' if 'ocr_error_type' in material else 'saved'
        self.guard()
        frame.rows = rows
        frame.text_scope = 'main_content' if self.current == self.main else 'system'
        if label == 'card' and self.current != self.main and o.win32gui.GetClassName(self.current) == 'ContactProfileWnd':
            frame.text_scope = 'contact_profile'
        material['text_scope'] = frame.text_scope
        self.last_frame = frame
        self.guard(frame)
        # Input text is user-controlled, not a WeChat restriction notice.
        # The pre-submit fields page has only the shortcode content gate.
        if label not in {'fields', 'fields_filled'} and restricted(frame):
            raise FlowStop('ACCOUNT_RESTRICTED')
        if chat_capture and not regions:
            frame.rows = []  # An unpartitioned diagnostic never proves a chat or identity.
        material['action_authorized'] = True
        return frame

    def click(self, frame: Frame, t: dict, action: str):
        self.guard_operation = 'click:' + action
        self.guard(frame)
        p = t['point'];b = t['bounds']
        if not (b[0] <= p[0] < b[2] and b[1] <= p[1] < b[3]
                and 0 <= b[0] < b[2] <= frame.image.width and 0 <= b[1] < b[3] <= frame.image.height):
            raise FlowStop('TARGET_OUTSIDE_CURRENT_ROI')
        x, y = frame.origin[0]+p[0], frame.origin[1]+p[1]
        hit = self.ops.win32gui.WindowFromPoint((x,y))
        root = self.ops.win32gui.GetAncestor(hit, 2)
        if root != self.current:raise FlowStop('TARGET_OCCLUDED')
        o = self.ops
        o.require_active_ui_action_budget('hook_c1_'+action,
            metadata={'roi':frame.name,'frame_age_ms':round((time.monotonic()-frame.timestamp)*1000)})
        # Preserve original humanized cursor/button rhythm, with another account,
        # lease, focus, geometry and occlusion check immediately before down.
        o.ensure_left_button_released()
        sx,sy=o.win32api.GetCursorPos();steps=random.randint(6,11)
        for index in range(1,steps+1):
            ratio=index/steps;ease=ratio*ratio*(3-2*ratio)
            o.win32api.SetCursorPos((round(sx+(x-sx)*ease),round(sy+(y-sy)*ease)))
            time.sleep(random.uniform(.016,.052))
        o.humanized_action_sleep(100,240)
        self.guard(frame)
        hit=o.win32gui.WindowFromPoint((x,y))
        if o.win32gui.GetAncestor(hit,2)!=self.current:raise FlowStop('TARGET_OCCLUDED')
        if action == 'open_invite_form':
            self.add_contact_click_completed = False
            self.invite_visible_windows = self.visible_wechat_windows()
        if action in {'network_lookup', 'open_local_contact'}:
            self.lookup_click_completed = False
            self.lookup_action = action
            self.lookup_visible_windows = self.visible_wechat_windows()
            self.record_window(action + '_before_click', self.current)
            self.guard(frame)
        try:
            o.win32api.mouse_event(o.win32con.MOUSEEVENTF_LEFTDOWN,0,0,0,0)
            o.humanized_action_sleep(60,150)
            o.win32api.mouse_event(o.win32con.MOUSEEVENTF_LEFTUP,0,0,0,0)
            o.humanized_action_sleep(180,360)
        finally:o.ensure_left_button_released()
        if action in {'network_lookup', 'open_local_contact'}:
            self.lookup_click_completed = True
        if action == 'open_invite_form':
            self.add_contact_click_completed = True

    def replace(self, frame: Frame, text: str):
        self.guard_operation = 'replace:' + frame.name
        self.guard(frame)
        self.ops.hotkey(self.ops.win32con.VK_CONTROL, ord('A'))
        self.guard(frame)
        self.ops.key_press(self.ops.win32con.VK_BACK)
        if frame.name.startswith('fields'):
            # Restore the existing invite-form workflow: one Unicode clipboard
            # paste per field, with the same input pauses and fresh-frame guard.
            self.ops.add_friend_paced_pause('input', reason='hook_c1_after_field_clear_before_clipboard')
            self.guard(frame)
            # Counts represent native calls in this run, with no field values.
            event={'frame':frame.name,'copy_calls':0,'paste_calls':0,
                   'clipboard_match':False,'completion_guard_passed':False}
            if not hasattr(self,'clipboard_field_events'):self.clipboard_field_events=[]
            self.clipboard_field_events.append(event)
            event['copy_calls']+=1
            self.ops.clipboard_copy(text)
            self.ops.add_friend_paced_pause('input', reason='hook_c1_after_clipboard_copy_before_paste')
            self.guard(frame)
            if self.ops.clipboard_read() != text:
                raise FlowStop('CLIPBOARD_CONTENT_CHANGED')
            event['clipboard_match']=True
            event['paste_calls']+=1
            self.ops.hotkey(self.ops.win32con.VK_CONTROL, ord('V'))
            self.ops.add_friend_paced_pause('input', reason='hook_c1_after_field_paste')
            self.guard(frame)
            event['completion_guard_passed']=True
            return
        if not text:
            return
        settings = self.ops.humanized_input_settings()
        settings.update(typo_probability=0.0,typo_max=0)
        if re.fullmatch(r'1\d{10}', text):
            # One digit per chunk, 4.4-4.95 seconds of pacing for eleven digits.
            # Explicit local profile cannot inherit the fast text chunk scale.
            settings.update(chunk_min_chars=1, chunk_max_chars=1,
                char_delay_min_ms=400, char_delay_max_ms=450,
                micro_pause_every_chars=0, inter_chunk_delay_scale=1.0,
                adaptive_speed_enabled=False)
        def guarded():
            try:self.guard();return {'ok':True}
            except FlowStop:return {'ok':False}
        result = self.ops.type_text_with_sendinput_unicode(text, settings, window_guard_func=guarded)
        if not result.get('ok'):raise FlowStop('TEXT_INPUT_FAILED')

    def select_invite_dialog(self, card=None, button=None):
        self._invite_regions = None
        self.contact_surface = self.current
        baseline = getattr(self, 'invite_visible_windows', None)
        if baseline is None:
            raise FlowStop('INVITE_FORM_WINDOW_NOT_FOUND')
        # Reuse the original post-add-contact verification pacing once. The
        # bounded observation below never re-clicks or repeats this pause.
        self.ops.add_friend_paced_pause('verify', reason='after_add_contact_entry_click_before_capture')
        deadline = time.monotonic()+5
        previous = None
        observed = None
        last_candidate = None
        gui = self.ops.win32gui
        while time.monotonic() < deadline:
            self._guard_main_window()
            foreground = gui.GetForegroundWindow()
            candidate = None
            if foreground not in {self.main, self.contact_surface}:
                event = self._window_metadata('invite_dialog_candidate', foreground)
                # Bound diagnostics to changed observations; no title or content.
                signature = {k:v for k,v in event.items() if k != 'stage'}
                if signature != observed:
                    if not hasattr(self, 'window_events'): self.window_events = []
                    self.window_events.append(event)
                observed = signature
                last_candidate = foreground
                c = event.get('client', {})
                if (event.get('same_process') and event.get('visible')
                        and foreground not in baseline
                        and event.get('window_class') not in {'popupshadow', 'tooltips_class32'}
                        and c.get('width', 0) > 0 and c.get('height', 0) > 0):
                    candidate = signature
                elif event.get('same_process') is False:
                    self._guard_stop('invite_foreground_process_changed', observed={'foreground_hwnd': foreground})
            if candidate is not None and candidate == previous:
                # No fixed-size form template: existing form OCR, pixels,
                # field readback and per-action guards still authorize input.
                self.current = foreground
                self.guard()
                self.window_events[-1].update(accepted=True, basis='new_visible_stable_invite_candidate')
                return
            previous = candidate
            time.sleep(.15)
        if last_candidate is not None:
            self.record_window('invite_dialog_timeout', gui.GetForegroundWindow())
            raise FlowStop('UNEXPECTED_WECHAT_DIALOG')
        if card is not None and button is not None and gui.GetForegroundWindow() == self.main:
            self.current = self.main
            self.guard()
            chat = self.capture('direct_friend_chat')
            if direct_friend_chat_verified(card, button, chat):
                return 'direct_friend'
            observation = self.add_returned_to_main()
            if observation is not None:
                self.add_return_observation = observation
                return 'add_returned_to_main'
        raise FlowStop('INVITE_FORM_WINDOW_NOT_FOUND')

    def add_returned_to_main(self):
        """Prove safe task-local closure, not successful addition or peer identity."""
        if (getattr(self, 'add_contact_click_completed', False) is not True
                or not getattr(self, 'owned_search_query', None)):
            return None
        gui = self.ops.win32gui
        if (self.contact_surface != self.main and gui.IsWindow(self.contact_surface)
                and gui.IsWindowVisible(self.contact_surface)):
            return None
        self.guard()
        header = self.capture('header')
        checked, _ = self.verified_empty_search(header)
        self.guard(checked)
        chat = self.capture('lookup_chat')
        self.guard(chat)
        if not lookup_chat_visible(chat):
            return None
        return {'basis':'add_contact_returned_to_main_without_form',
                'query_sha256':hashlib.sha256(self.owned_search_query.encode()).hexdigest(),
                'add_click_completed':True, 'contact_surface_closed':True,
                'main_window_verified':True, 'search_empty_before_cleanup':True,
                'chat_composer_verified':True,
                'source_frames':[header.name,checked.name,chat.name]}

    def copy_remark_once(self, frame, field):
        from .field_value_readback import _TextClipboard, copy_field_once, focused_edit_in_bounds
        import win32clipboard

        # The full review screenshot and original fields ROI start at (0, 0).
        # Confirm that the saved click point still targets the same input.
        bounds = field['bounds']
        try:
            label = unique_text(frame, ('备注名',))
        except FlowStop:
            return {'available': False, 'reason': 'remark_label_unconfirmed'}
        if (bounds not in components(frame.image, 'white') or not 0 < bounds[1]-label['bottom'] < bounds[3]-bounds[1]
                or not bounds[0]-8 <= label['left'] < label['right'] <= bounds[2]):
            return {'available': False, 'reason': 'remark_bounds_unconfirmed'}

        x, y = frame.origin
        screen = [bounds[0]+x, bounds[1]+y, bounds[2]+x, bounds[3]+y]

        def guard_field(*, focused=False):
            self.guard(frame)
            return not focused or focused_edit_in_bounds(self.ops, self.pid, frame.hwnd, screen)

        result = copy_field_once(_TextClipboard(win32clipboard, self.ops.win32gui),
            self.ops, self.pid, lambda: self.click(frame, field, 'focus_remark_readback'), guard_field)
        self.guard(frame)
        if getattr(self, 'guard_failures', None):
            raise FlowStop('FIELD_READBACK_GUARD_FAILED')
        return result

    def cancel_invite(self, frame, verified_dialog):
        """Dismiss the already identified, unsubmitted form without reading any button text."""
        self.guard(frame)
        if (not verified_dialog or self.current != verified_dialog or frame.hwnd != verified_dialog
                or verified_dialog in {self.main, self.contact_surface}):
            raise FlowStop('INVITE_CANCEL_TARGET_UNCONFIRMED')
        self.ops.require_active_ui_action_budget('hook_c1_close_unsubmitted_invite')
        self.guard(frame)
        self.ops.win32gui.PostMessage(verified_dialog, self.ops.win32con.WM_CLOSE, 0, 0)
        if not self._wait_dialog_closed():
            raise FlowStop('INVITE_CANCEL_CLOSE_UNCONFIRMED')

    def _wait_dialog_closed(self):
        dialog = self.current;deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            self.identity_guard()
            if not self.ops.win32gui.IsWindow(dialog) or not self.ops.win32gui.IsWindowVisible(dialog):
                self.current = self.ops.win32gui.GetForegroundWindow()
                if self.current not in {self.main,getattr(self,'contact_surface',self.main)}:
                    raise FlowStop('UNEXPECTED_POST_SUBMIT_SURFACE')
                self.guard()
                return True
            time.sleep(.15)
        return False

    def observe_submit(self):
        if self._wait_dialog_closed():
            return {'form_open':False,'form_closed':True,'basis':'dialog_dismissed_only'}
        # Reuse a bounded fields region once to record failure; never resubmit.
        frame = self.capture('fields_after_submit')
        return {'form_open':True,'form_closed':False,'restricted':restricted(frame)}

    def existing_chat_after_lookup(self, card: Frame) -> tuple[Frame, dict | None]:
        """Return the current frame with the observation, never a stale input."""
        # No clearing, clicking or refocusing here. Search must have disappeared
        # as a result of this flow's guarded lookup, before normal cleanup runs.
        if (getattr(self, 'lookup_click_completed', False) is not True
                or not getattr(self, 'owned_search_query', None)
                or card.hwnd != self.main or self.current != self.main):
            return card, None
        self.guard(card)
        header = self.capture('header')
        try:
            search_query(header, self.owned_search_query, bounds=self.cached_search_bounds(header))
        except FlowStop:
            pass  # Not a confirmed retained query; still require empty proof.
        else:
            if getattr(self, 'lookup_action', None) == 'open_local_contact':
                raise FlowStop('LOOKUP_RESULT_UNCONFIRMED')
            # Header observation replaced the old card frame. Re-observe and
            # re-locate the actual current result before any subsequent click.
            return self.capture('card'), None
        checked, _ = self.verified_empty_search(header)
        self.guard(checked)
        chat = self.capture('lookup_chat')
        self.guard(chat)
        if not lookup_chat_visible(chat, allow_graphical_title=True):
            # The guarded lookup consumed its query. An unrecognized chat pane
            # provides no independent card to classify or click.
            raise FlowStop('LOOKUP_RESULT_UNCONFIRMED')
        basis = ('local_contact_opened_chat' if getattr(self, 'lookup_action', None) == 'open_local_contact'
                 else 'network_lookup_opened_chat')
        return chat, {'basis': basis,
                'query_sha256': hashlib.sha256(self.owned_search_query.encode()).hexdigest(),
                'main_window_verified': True, 'search_empty_before_cleanup': True,
                'chat_composer_verified': True,
                'source_frames': [card.name, header.name, checked.name, chat.name]}

    def existing_chat_verified(self, card: Frame, button: dict):
        # A selected first sidebar row alone is not identity evidence. Compare
        # the current chat title with the exact name read in the result card.
        if self.ops.win32gui.GetForegroundWindow()==self.main:self.current=self.main
        self.return_to_main()
        frame = self.capture('chat_header')
        header = chat_header(frame)
        if header is None or matching_contact_title(card, button, header.rows) is None:
            raise FlowStop('EXISTING_CHAT_NOT_CONFIRMED')

    def dismiss_not_found_popup(self, frame):
        if frame.hwnd == self.main:
            return  # Inline search results use normal main-window cleanup.
        gui = self.ops.win32gui
        popup = frame.hwnd
        if (gui.GetClassName(popup) == 'ContactProfileWnd'
                and not any(clean(row.get('text')) == '确定' for row in frame.rows)):
            return  # Existing contact-card cleanup owns this surface.
        self.guard(frame)
        if (not self.lookup_click_completed or popup != self.card_hwnd
                or popup in self.lookup_visible_windows):
            raise FlowStop('UNCONFIRMED_NOT_FOUND_NOTICE')
        not_found_confirmation(frame)
        fresh = self.capture('not_found_notice')
        self.click(fresh, not_found_confirmation(fresh), 'dismiss_not_found_notice')
        deadline = time.monotonic() + 2
        while gui.IsWindow(popup) and gui.IsWindowVisible(popup):
            self.identity_guard()
            if time.monotonic() >= deadline:
                raise FlowStop('NOT_FOUND_NOTICE_CLOSE_UNCONFIRMED')
            time.sleep(.1)
        self.current = self.main
        self.guard()

    def return_to_main(self):
        if self.current != self.main:
            # Never send Esc to the main window: WeChat 3.9 can hide it to the
            # tray. Close only the already verified ContactProfileWnd handle.
            self.guard()
            gui = self.ops.win32gui
            if (self.current != getattr(self, 'card_hwnd', None)
                    or gui.GetClassName(self.current) != 'ContactProfileWnd'):
                raise FlowStop('UNEXPECTED_CLEANUP_WINDOW')
            card = self.current
            self.ops.require_active_ui_action_budget('hook_c1_close_verified_contact_card',
                metadata={'window_class':'ContactProfileWnd'})
            gui.PostMessage(card, self.ops.win32con.WM_CLOSE, 0, 0)
            deadline = time.monotonic()+2
            while gui.IsWindow(card) and gui.IsWindowVisible(card):
                self.identity_guard()
                foreground = gui.GetForegroundWindow()
                if foreground != card:
                    self._guard_stop('cleanup_foreground_changed', observed={'foreground_hwnd': foreground})
                if time.monotonic() >= deadline:
                    raise FlowStop('CONTACT_CARD_CLOSE_UNCONFIRMED')
                time.sleep(.1)
            self.current = self.main
        self.guard()

    def cached_search_bounds(self, frame):
        cache = getattr(self, 'search_control_cache', None)
        key = {'hwnd': frame.hwnd, 'pid': getattr(self, 'pid', None), 'origin': frame.origin,
               'geometry': dict(frame.geometry) if frame.geometry is not None else None,
               'dpi': getattr(self, 'dpi', None)}
        if cache is None:
            cache = self.search_control_cache = {}
        if getattr(self, 'require_startup_search_cache', False):
            self._check_search_cache(key, frame.image.width, frame.image.height, check_regions=False)
            return cache.get('bounds')
        if cache.get('key') != key:
            cache.clear()
            cache['key'] = key
        return cache.get('bounds')

    def lookup_target(self, frame, query, *, local_wechat=False):
        return lookup(frame, query, search_bounds=self.cached_search_bounds(frame),
                      copy_query=self.copy_search_query, local_wechat=local_wechat)

    def copy_search_query(self, frame, bounds, expected):
        from .field_value_readback import _TextClipboard, copy_field_once, focused_edit_in_bounds
        import win32clipboard

        if frame.hwnd != self.main or not bounds or not valid_rect(bounds, *frame.image.size):
            return False
        x, y = frame.origin
        screen = [bounds[0]+x, bounds[1]+y, bounds[2]+x, bounds[3]+y]

        def same_field(*, focused=False):
            self.guard(frame)
            return focused_edit_in_bounds(self.ops, self.pid, frame.hwnd, screen)

        copied = copy_field_once(_TextClipboard(win32clipboard, self.ops.win32gui),
                                 self.ops, self.pid, lambda: self.guard(frame), same_field)
        self.guard(frame)
        return copied.get("source_verified") is True and copied.get("value") == expected

    def calibrate_search_control(self):
        """Startup read-only calibration; existing text is never removed."""
        frame = self.capture('header')
        from .window_layout import build_add_friend_entry_layout_regions
        from ..search_control_icons import magnifier_candidates
        # Reuse the OCR entry's measured sidebar boundaries before considering
        # filled controls. A chat bubble is never a search-control candidate.
        aliases = {'搜索', 'Q搜索', 'O搜索', '0搜索', '搜素', 'Q搜素', 'O搜素', '0搜素'}
        anchors = [r for r in frame.rows if clean(r.get('text')) in aliases
                   and float(r.get('confidence', 0)) >= .80]
        layout = build_add_friend_entry_layout_regions(frame.image,
            search_anchor_items=anchors, full_client_width=frame.geometry['width'])
        if layout.get('conflicts') == ['search_anchor_missing']:
            # A populated/focused search has no placeholder. Its existing icon
            # template supplies the operation-row anchor, never a click permit.
            anchors = [dict(text='', confidence=c['confidence'],
                left=c['bounds'][0], top=c['bounds'][1],
                right=c['bounds'][2], bottom=c['bounds'][3])
                for c in magnifier_candidates(frame.image,
                    search_bounds=[0, 0, frame.image.width, frame.image.height])]
            layout = build_add_friend_entry_layout_regions(frame.image,
                search_anchor_items=anchors, full_client_width=frame.geometry['width'])
        if not layout.get('ok'):
            raise FlowStop('SEARCH_STARTUP_REGION_UNRESOLVED')
        region = layout['regions']['sidebar_header_bounds']
        bounds = search_control_bounds(frame, region=region)
        try:
            # Reuse the existing native-pixel border proof. At higher scaling
            # the neutral fill excludes a few antialiased border pixels; the
            # startup cache must contain the whole input, not its inner fill.
            bounds = focused_empty_bounds(frame,bounds)
        except FlowStop:
            height = bounds[3]-bounds[1]
            radius=max(1,round(height*.15))
            candidates = [c for c in magnifier_candidates(frame.image,search_bounds=region)
                if abs(c['bounds'][0]-bounds[0])<=radius
                and abs(c['bounds'][1]-bounds[1])<=radius
                and abs(c['bounds'][3]-bounds[3])<=radius]
            if len(candidates) != 1:
                raise FlowStop('SEARCH_STARTUP_CONTROL_UNRESOLVED')
            icon=candidates[0]['bounds']
            margin=max(0,bounds[0]-icon[0],bounds[1]-icon[1],icon[3]-bounds[3])
            bounds=[bounds[0]-margin,bounds[1]-margin,bounds[2]+margin,bounds[3]+margin]
        if not (region[0]<=bounds[0]<bounds[2]<=region[2]
                and region[1]<=bounds[1]<bounds[3]<=region[3]):
            raise FlowStop('SEARCH_STARTUP_CONTROL_UNRESOLVED')
        self.guard(frame)
        self.cached_search_bounds(frame)
        self.search_control_cache['bounds'] = list(bounds)
        self.search_control_cache['regions'] = main_regions(frame.geometry['width'], frame.geometry['height'])
        def save_layout():
            folder = self.evidence/'diagnostics'
            folder.mkdir(parents=True,exist_ok=True)
            (folder/'search-layout.json').write_text(
                json.dumps({'source':'startup','bounds':bounds,'key':self.search_control_cache['key'],
                            'regions':self.search_control_cache['regions'],
                            'read_only':True,'sidebar_layout':layout},ensure_ascii=False),encoding='utf-8')
        self._save_frame_material('diagnostics/search-layout.json', save_layout)

    def verified_empty_search(self, frame=None):
        frame = frame or self.capture('header')
        bounds = self.cached_search_bounds(frame)
        try:
            target = empty_search(frame, bounds)
        except FlowStop as exc:
            if str(exc)=='SEARCH_CONTROL_GEOMETRY_CHANGED':self.search_control_cache.clear()
            if str(exc)!='SEARCH_EMPTY_CARET_OR_TEXT_UNRESOLVED':raise
        else:
            if bounds is None:self.search_control_cache['bounds'] = list(target['bounds'])
            return frame, target
        # One purposeful input-only observation for a possible blinking caret.
        # Only on this second observation may a lone caret or 1 count as empty.
        self.guard(frame)
        self.search_empty_bounds = list(bounds) if bounds is not None else search_control_bounds(frame)
        self.ops.humanized_action_sleep(450,550)
        narrow=self.capture('search_empty')
        b=[0,0,narrow.image.width,narrow.image.height]
        proof = 'focused_empty_pixels'
        try:
            focused_search_empty_pixels(narrow.image, rows=narrow.rows)
        except FlowStop as exc:
            if str(exc) != 'SEARCH_EMPTY_CARET_OR_TEXT_UNRESOLVED':
                raise
            proof = 'single_caret_or_one_after_recheck'
        if bounds is None:self.search_control_cache['bounds'] = list(self.search_empty_bounds)
        return narrow,{'bounds':b,'point':[b[2]//2,b[3]//2],'frame':narrow.name,'proof':proof}

    def require_owned_search_query(self, frame, bounds):
        # An icon alone is not proof of text, nor permission to erase someone
        # else's input. Only this flow's exact query authorizes deletion.
        # Reuse startup coordinates; current content authorizes cleanup.
        # Pixel-fill edges are not a second layout authority.
        if not valid_rect(bounds, frame.image.width, frame.image.height):
            raise FlowStop('SEARCH_STARTUP_LAYOUT_INVALIDATED')
        expected = getattr(self, 'owned_search_query', None)
        if not expected:
            raise FlowStop('SEARCH_CONTENT_OWNERSHIP_UNRESOLVED')
        from ..search_control_icons import clear_icon_candidates, magnifier_candidates
        height = bounds[3]-bounds[1]
        left_icons = magnifier_candidates(frame.image,
            search_bounds=[bounds[0],bounds[1],bounds[0]+height,bounds[3]])
        right_icons = clear_icon_candidates(frame.image,
            search_bounds=[bounds[2]-height,bounds[1],bounds[2],bounds[3]])
        matches = 0
        for row in frame.rows:
            value = clean(row.get('text'))
            if not value:continue
            r = box(row)
            if r[2] <= bounds[0] or r[0] >= bounds[2] or r[3] <= bounds[1] or r[1] >= bounds[3]:continue
            if not contains(bounds,row):
                raise FlowStop('SEARCH_CONTENT_OWNERSHIP_UNRESOLVED')
            left_proved = len(left_icons)==1
            right_proved = len(right_icons)==1
            merged_icon = (value in ('Q'+expected,'O'+expected) and left_proved
                           and r[0] < bounds[0]+height*.8)
            if (value == expected or merged_icon) and row.get('confidence',0) >= .8:
                matches += 1
                continue
            # Exempt OCR icon tokens only in the pixel-verified icon itself.
            if value in ('Q','O','0') and left_proved and contains(left_icons[0]['bounds'],row):continue
            if value in ('X','x','×') and right_proved and contains(right_icons[0]['bounds'],row):continue
            # Unknown/low-confidence text inside or crossing the input is not
            # discarded; it prevents both icon deletion and keyboard fallback.
            raise FlowStop('SEARCH_CONTENT_OWNERSHIP_UNRESOLVED')
        if matches != 1:
            raise FlowStop('SEARCH_CONTENT_OWNERSHIP_UNRESOLVED')

    def clear_search(self):
        self.guard_operation = 'clear_search'
        self.return_to_main()
        frame = self.capture('header')
        try:
            frame, target = self.verified_empty_search(frame)
        except FlowStop as exc:
            if str(exc) in {'SEARCH_EMPTY_CARET_OR_TEXT_UNRESOLVED',
                            'SEARCH_CONTROL_GEOMETRY_CHANGED', 'SEARCH_STARTUP_LAYOUT_INVALIDATED'}:raise
        else:
            self.cleanup_empty_proof = target.get('proof', 'placeholder_and_ocr')
            self.cleanup_action = 'already_empty_no_input'
            self.guard(frame)
            return
        bounds = self.cached_search_bounds(frame)
        if bounds is None:
            # Compatibility for a standalone cleanup caller. Normal C1 caches
            # this on the initial, verified empty header before typing.
            bounds = search_control_bounds(frame)
            self.search_control_cache['bounds'] = list(bounds)
        self.require_owned_search_query(frame, bounds)
        try:
            target = search_clear_target(frame, bounds)
        except FlowStop as exc:
            if str(exc) != 'SEARCH_CLEAR_ICON_MISSING_OR_AMBIGUOUS':raise
        else:
            self.cleanup_control_match = {k:target[k] for k in ('method','bounds','confidence','template_scale')}
            self.click(frame, target, 'clear_search_icon')
            frame = self.capture('header')
            try:
                checked, target = self.verified_empty_search(frame)
            except FlowStop as exc:
                if str(exc) in {'SEARCH_EMPTY_CARET_OR_TEXT_UNRESOLVED',
                                'SEARCH_CONTROL_GEOMETRY_CHANGED', 'SEARCH_STARTUP_LAYOUT_INVALIDATED'}:raise
            else:
                self.cleanup_empty_proof = target.get('proof','placeholder_and_ocr')
                self.cleanup_action = 'clear_icon_clicked_once'
                self.guard(checked)
                return
        # At most one fallback, at the cached input point. Its fresh screenshot
        # proves retained owned content; it does not relocate the input.
        self.require_owned_search_query(frame, bounds)
        target = {'bounds':list(bounds),'point':[(bounds[0]+bounds[2])//2,(bounds[1]+bounds[3])//2], 'frame':frame.name}
        self.cleanup_fallback_used = True
        self.click(frame, target, 'focus_search_cleanup_fallback')
        self.replace(frame, '')
        checked, target = self.verified_empty_search(self.capture('header'))
        self.cleanup_empty_proof = target.get('proof','placeholder_and_ocr')
        self.cleanup_action = 'clear_fallback_deleted_once'
        self.guard(checked)
