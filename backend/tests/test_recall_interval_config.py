"""Minute-level configuration through real timer production and due gating."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.models.c3 import Conversation
from app.services import c3_service, reply_ownership, wechat_service


@pytest.mark.parametrize("value,seconds", [("72", 259200), ("2", 7200), ("0.03333333333333333", 120)])
def test_hours_environment_supports_existing_and_minute_intervals(monkeypatch, value, seconds):
    monkeypatch.setenv("C3_RECALL_AFTER_HOURS", value)
    settings = Settings(_env_file=None)
    assert timedelta(hours=settings.c3_recall_after_hours).total_seconds() == seconds


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "invalid"])
def test_invalid_intervals_rejected(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, c3_recall_after_hours=value)


@pytest.mark.parametrize("gate", ["due", "not_due", "quiet", "daily_limit", "cycle_limit", "disabled"])
def test_sales_reply_timer_reaches_existing_recall_gate(monkeypatch, gate):
    from app.core import config
    monkeypatch.setenv("C3_RECALL_AFTER_HOURS", "0.03333333333333333")
    settings = Settings(_env_file=None)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(wechat_service, "get_settings", lambda: settings)
    # DB persistence/cancellation is outside this config change; no live services.
    db = SimpleNamespace(scalar=lambda _: None, flush=lambda: None)
    monkeypatch.setattr(c3_service, "cancel_active_batches_for_conversation_change", lambda *a, **k: None)
    start = datetime(2026, 12, 4, 4, 0, tzinfo=timezone.utc)  # noon Shanghai
    conv = Conversation(conversation_id="synthetic-recall", status="ai_active", ai_enabled=True,
        reply_ownership={"owner": "ai", "revision": 0, "recall_streak": 0}, recall_daily_count=0)
    message = SimpleNamespace(id="synthetic-sales-reply", sender_role="sales", occurred_at=start,
        raw_payload={"sender_source": "human"})
    assert reply_ownership.apply_message(db, conv, message)
    assert conv.next_recall_at == start + timedelta(seconds=120)
    now = start + timedelta(seconds=119 if gate == "not_due" else 120)
    if gate == "quiet":
        now = start.replace(hour=14)  # 22:00 Shanghai
    if gate == "daily_limit":
        conv.recall_daily_date = now.date()
        conv.recall_daily_count = settings.c3_recall_daily_limit
    if gate == "cycle_limit":
        conv.reply_ownership = {**conv.reply_ownership, "recall_streak": settings.c3_recall_max_cycles}
    if gate == "disabled":
        conv.ai_enabled = False
    monkeypatch.setattr(wechat_service, "utcnow", lambda: now)
    wechat_service._prepare_due_recall(conv)
    assert (conv.status == "recall_precheck") is (gate == "due")


@pytest.mark.parametrize("start,end,hour,quiet", [
    (21, 9, 20, False), (21, 9, 21, True), (21, 9, 8, True), (21, 9, 9, False),
    (10, 14, 10, True), (10, 14, 14, False), (0, 0, 12, False),
    (0, 24, 12, True), (24, 0, 12, False), (24, 9, 8, True),
])
def test_quiet_period_uses_shanghai_boundaries(start, end, hour, quiet):
    from app.services.recall_schedule import SHANGHAI, quiet_period
    settings = Settings(_env_file=None, c3_recall_quiet_start_hour=start, c3_recall_quiet_end_hour=end)
    now = datetime(2026, 12, 8, hour, tzinfo=SHANGHAI).astimezone(timezone.utc)
    period = quiet_period(now, settings)
    assert bool(period and period[0] <= now < period[1]) is quiet
    if period:
        assert period[1] > now and period[1].astimezone(SHANGHAI).hour == end % 24
