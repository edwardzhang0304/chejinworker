"""Identify an exact WeChat ID in the local Contacts section of a lookup frame."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .c1_layout import valid_rect
from .window_layout import build_add_friend_entry_layout_regions

if TYPE_CHECKING:
    from .hook_c1_flow import Frame


def exact_local_wechat_contact(frame: Frame, query: str, search_bounds) -> tuple[dict, str] | None:
    """Return the ID line to click and its name for the subsequent chat-title check."""
    full_width = (frame.geometry or {}).get('width')
    if not query or not full_width or not valid_rect(search_bounds, *frame.image.size):
        return None
    if not any(row['text'].strip() == '联系人' for row in frame.rows):
        return None

    left, top, right, bottom = search_bounds
    unit = bottom - top
    layout = build_add_friend_entry_layout_regions(
        frame.image, full_client_width=full_width,
        search_anchor_items=[dict(left=left, top=top, right=right, bottom=bottom, confidence=1.0)],
    )
    if not layout['ok']:
        return None
    panel_left, _, panel_right, panel_bottom = layout['regions']['sidebar_bounds']
    if not panel_left < left < right < panel_right:
        return None
    # Include rows crossing a pane/crop edge here; a partial name or ID must
    # block a match, not disappear and expose a different line underneath.
    rows = sorted((r for r in frame.rows if r['top'] >= bottom
                   and r['left'] < panel_right and r['right'] > panel_left),
                  key=lambda r: (r['top'], r['left']))
    headings = [r for r in rows if r['text'].strip() == '联系人'
                and panel_left < r['left'] <= left + unit / 2 and r['right'] < panel_right]
    if len(headings) != 1 or headings[0].get('confidence', 0) < .9:
        return None
    heading = headings[0]

    # Section headings sit at the left margin; contact text is indented
    # beyond the avatar. Stop even on an unreadable next section heading.
    section = []
    for row in rows[rows.index(heading) + 1:]:
        if row['left'] <= heading['left'] + unit:
            break
        section.append(row)
    id_line = re.compile(r'微信号\s*[:：]\s*' + re.escape(query))
    id_rows = [row for row in section if id_line.fullmatch(row['text'].strip())]
    if len(id_rows) != 1:
        return None
    account = id_rows[0]
    index = section.index(account)
    if not index:
        return None
    name = section[index - 1]
    if (name['top'] <= heading['bottom'] or not 0 <= account['top'] - name['bottom'] <= unit / 2
            or abs(name['left'] - account['left']) > unit / 3):
        return None
    for line in (name, account):
        if (line.get('confidence', 0) < .9 or line['right'] >= panel_right - 1
                or line['bottom'] >= panel_bottom - 1):
            return None
        # Reject cropped or split fields. Never treat a fragment of a name or
        # an ID recognized separately from its suffix as a complete value.
        if any(other is not line and other['top'] < line['bottom']
               and other['bottom'] > line['top'] for other in rows):
            return None
    nickname = name['text'].strip()
    if not nickname or nickname.endswith(('…', '...')) or re.match(r'(微信号|包含)\s*[:：]', nickname):
        return None
    return account, nickname
