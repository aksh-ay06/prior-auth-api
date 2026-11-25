from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo


class Clock:
    """Single source of "now". Injected so tests can pin time."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def today_in(self, timezone: str) -> date:
        return self.now().astimezone(ZoneInfo(timezone)).date()


class FixedClock(Clock):
    def __init__(self, at: datetime):
        self._at = at

    def now(self) -> datetime:
        return self._at

    def advance(self, delta: timedelta) -> None:
        self._at += delta


def get_clock() -> Clock:
    return Clock()
