"""Clock helper: UTC today, with VT_FAKE_TODAY only under debug auth."""

from datetime import date, datetime, timezone

from app.clock import today
from app.config import settings


def test_today_is_utc_calendar_date():
    assert today() == datetime.now(timezone.utc).date()


def test_fake_today_used_only_when_debug_auth_enabled(monkeypatch):
    monkeypatch.setenv("VT_FAKE_TODAY", "2027-01-04")
    monkeypatch.setattr(settings, "debug_auth_enabled", True)
    assert today() == date(2027, 1, 4)

    monkeypatch.setattr(settings, "debug_auth_enabled", False)
    assert today() == datetime.now(timezone.utc).date()
