"""
UTC calendar "today" for schedules, imports, and tests.

`VT_FAKE_TODAY` (YYYY-MM-DD) is honored only when `DEBUG_AUTH_ENABLED=true`,
so production clocks cannot be moved by an environment variable.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone

from app.config import settings


def today() -> date:
    if settings.debug_auth_enabled:
        raw = (os.environ.get("VT_FAKE_TODAY") or settings.vt_fake_today or "").strip()
        if raw:
            return date.fromisoformat(raw)
    return datetime.now(timezone.utc).date()
