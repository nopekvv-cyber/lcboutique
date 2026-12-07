"""Programarea publicării: în ce ore și câte produse se publică din coadă.

Setările se schimbă din mini-aplicație și se țin în baza de date:
- mode: „imediat" (se publică imediat după procesare) sau „programat";
- start / end: ora primei și a ultimei publicări din zi (ex. 09:00 – 21:00), ora Chișinăului;
- interval: minute între publicări (ex. 60);
- per_slot: câte produse se publică odată (ex. 1).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Chisinau")
DAY_NAMES = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]


@dataclass(frozen=True)
class Schedule:
    mode: str = "imediat"
    start: str = "09:00"
    end: str = "21:00"
    interval: int = 60
    per_slot: int = 1

    @property
    def scheduled(self) -> bool:
        return self.mode == "programat"

    @classmethod
    def from_settings(cls, saved: dict[str, str]) -> "Schedule":
        default = cls()
        try:
            schedule = cls(
                mode="programat" if saved.get("schedule_mode") == "programat" else "imediat",
                start=_hhmm(saved.get("schedule_start", default.start)),
                end=_hhmm(saved.get("schedule_end", default.end)),
                interval=max(5, min(24 * 60, int(saved.get("schedule_interval", default.interval)))),
                per_slot=max(1, min(10, int(saved.get("schedule_per_slot", default.per_slot)))),
            )
        except ValueError:
            return default
        return schedule

    def to_settings(self) -> dict[str, str]:
        return {
            "schedule_mode": self.mode,
            "schedule_start": self.start,
            "schedule_end": self.end,
            "schedule_interval": str(self.interval),
            "schedule_per_slot": str(self.per_slot),
        }

    def day_slots(self, day) -> list[datetime]:
        """Orele de publicare dintr-o zi (date), în ora Chișinăului."""
        start = datetime.combine(day, _time(self.start), TZ)
        end = datetime.combine(day, _time(self.end), TZ)
        if end < start:  # ex. 22:00 – 02:00 nu e permis; publicăm doar la start
            end = start
        slots, current = [], start
        while current <= end:
            slots.append(current)
            current += timedelta(minutes=self.interval)
        return slots

    def slots_after(self, after: datetime, count: int) -> list[datetime]:
        """Primele `count` ore de publicare strict după `after`."""
        after = after.astimezone(TZ)
        result: list[datetime] = []
        day = after.date()
        for _ in range(400):  # cel mult ~1 an înainte
            result += [s for s in self.day_slots(day) if s > after]
            if len(result) >= count:
                return result[:count]
            day += timedelta(days=1)
        return result

    def latest_slot(self, now: datetime) -> datetime | None:
        """Cea mai recentă oră de publicare ≤ now (azi sau ieri)."""
        now = now.astimezone(TZ)
        for day in (now.date(), now.date() - timedelta(days=1)):
            past = [s for s in self.day_slots(day) if s <= now]
            if past:
                return past[-1]
        return None

    @property
    def per_day(self) -> int:
        return len(self.day_slots(datetime.now(TZ).date())) * self.per_slot

    def estimate(self, queue_length: int, now: datetime) -> list[datetime]:
        """Când se publică fiecare produs din coadă (în ordinea cozii)."""
        slots = self.slots_after(now, -(-queue_length // self.per_slot)) if queue_length else []
        return [slots[i // self.per_slot] for i in range(queue_length) if i // self.per_slot < len(slots)]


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
    return time(int(hours), int(minutes))
