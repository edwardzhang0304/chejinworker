"""The same Shanghai quiet period governs recall planning and sending."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import Settings

SHANGHAI = ZoneInfo("Asia/Shanghai")
WINDOW_CLOSED = "RECALL_WINDOW_CLOSED"


def quiet_period(at: datetime, settings: Settings) -> tuple[datetime, datetime] | None:
    """Current or next [start, end), including schedules that cross midnight."""
    start_hour = settings.c3_recall_quiet_start_hour
    end_hour = settings.c3_recall_quiet_end_hour
    # Preserve the existing wall-hour comparisons, including 00–24 (all day)
    # and 24–00 (empty). Configuration historically accepted integer endpoints.
    start_index = min(24, max(0, start_hour))
    end_index = min(24, max(0, end_hour))
    hours = end_index - start_index + (24 if start_hour > end_hour else 0)
    if not hours:
        return None
    local = at.astimezone(SHANGHAI)
    start = local.replace(hour=start_index % 24, minute=0, second=0, microsecond=0)
    if start > local:
        start -= timedelta(days=1)
    end = start + timedelta(hours=hours)
    if end <= local:
        start += timedelta(days=1)
        end += timedelta(days=1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def send_window(batch, now, settings):
    """Return the cutoff and, if this recall is stale, the earliest fresh precheck."""
    if batch.trigger_type != "recall":
        return None, None
    queued = batch.created_at
    if queued.tzinfo is None:
        queued = queued.replace(tzinfo=timezone.utc)
    original = quiet_period(queued, settings)
    if original is None:
        return None, None
    current = quiet_period(now, settings)
    if now >= current[0]:
        return original[0], current[1]
    if now >= original[0]:
        return original[0], now
    return original[0], None
