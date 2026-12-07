"""Programarea publicării: la ce ore și câte produse se publică din coadă.

Proprietara alege din mini-aplicație o listă de ore, fiecare cu numărul de produse
(ex. 10:00 → 3, 13:00 → 10, 18:00 → 5), ora Chișinăului. Setările stau în baza de date:
- mode: „imediat" (se publică imediat după procesare) sau „programat";
- slots: orele zilei și câte produse se publică la fiecare.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Chisinau")
DAY_NAMES = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]
DEFAULT_SLOTS = (("10:00", 3), ("13:00", 5), ("18:00", 5))
MAX_SLOTS = 24
MAX_PER_SLOT = 50


@dataclass(frozen=True)
class Schedule:
    mode: str = "imediat"
    slots: tuple[tuple[str, int], ...] = DEFAULT_SLOTS  # (ora „HH:MM", câte produse), sortate după oră

    @property
    def scheduled(self) -> bool:
        return self.mode == "programat"

    @classmethod
    def make(cls, mode: str, slots) -> "Schedule":
        """Program validat; ValueError dacă orele sau numerele nu sunt bune."""
        clean: dict[str, int] = {}
        for item in slots:
            hour, count = (item["time"], item["count"]) if isinstance(item, dict) else item
            count = int(count)
            if not 1 <= count <= MAX_PER_SLOT:
                raise ValueError("count")
            key = _hhmm(hour)
            clean[key] = clean.get(key, 0) + count  # aceeași oră de două ori: se adună
        if not clean or len(clean) > MAX_SLOTS:
            raise ValueError("slots")
        return cls(mode="programat" if mode == "programat" else "imediat", slots=tuple(sorted(clean.items())))

    @classmethod
    def from_settings(cls, saved: dict[str, str]) -> "Schedule":
        try:
            slots = json.loads(saved["schedule_slots"]) if "schedule_slots" in saved else DEFAULT_SLOTS
            return cls.make(saved.get("schedule_mode", "imediat"), slots)
        except (ValueError, TypeError, KeyError):
            return cls(mode="programat" if saved.get("schedule_mode") == "programat" else "imediat")

    def to_settings(self) -> dict[str, str]:
        return {"schedule_mode": self.mode, "schedule_slots": json.dumps([list(s) for s in self.slots])}

    def as_dict(self) -> dict:
        return {"mode": self.mode, "slots": [{"time": t, "count": c} for t, c in self.slots], "per_day": self.per_day}

    @property
    def per_day(self) -> int:
        return sum(count for _, count in self.slots)

    def day_slots(self, day) -> list[tuple[datetime, int]]:
        """Orele de publicare dintr-o zi (date), cu câte produse la fiecare."""
        return [(datetime.combine(day, _time(t), TZ), count) for t, count in self.slots]

    def slots_after(self, after: datetime, days: int = 400):
        """Orele de publicare strict după `after`, în ordine (generator)."""
        after = after.astimezone(TZ)
        day = after.date()
        for _ in range(days):
            for when, count in self.day_slots(day):
                if when > after:
                    yield when, count
            day += timedelta(days=1)

    def latest_slot(self, now: datetime) -> tuple[datetime, int] | None:
        """Cea mai recentă oră de publicare ≤ now (azi sau ieri), cu numărul ei de produse."""
        now = now.astimezone(TZ)
        for day in (now.date(), now.date() - timedelta(days=1)):
            past = [s for s in self.day_slots(day) if s[0] <= now]
            if past:
                return past[-1]
        return None

    def estimate(self, queue_length: int, now: datetime) -> list[datetime]:
        """Când se publică fiecare produs din coadă (în ordinea cozii)."""
        times: list[datetime] = []
        if not queue_length:
            return times
        for when, count in self.slots_after(now):
            times += [when] * count
            if len(times) >= queue_length:
                break
        return times[:queue_length]


def human_time(when: datetime, now: datetime) -> str:
    """„azi la 14:00", „mâine la 09:00", „joi la 10:30"."""
    when, now = when.astimezone(TZ), now.astimezone(TZ)
    days = (when.date() - now.date()).days
    label = "azi" if days == 0 else "mâine" if days == 1 else DAY_NAMES[when.weekday()] if days < 7 else when.strftime("%d.%m")
    return f"{label} la {when:%H:%M}"


def _hhmm(value: str) -> str:
    return _time(value).strftime("%H:%M")


def _time(value: str) -> time:
    hours, minutes = str(value).strip().split(":")
    hours, minutes = int(hours), int(minutes)
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError("time")
    return time(hours, minutes)
