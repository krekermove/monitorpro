"""Учёт слотов: словарь «дата → слоты», плюс индекс по id для кнопок в Telegram.

Всё хранится в памяти и дублируется в state.json, чтобы после перезапуска бот
не присылал заново уже отправленные слоты.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from screen_parser import Screen, Slot

# Статусы слота
ACTIVE = "active"      # слот есть на экране, сообщение с кнопкой отправлено
BOOKING = "booking"    # нажали «Записаться», команда ушла на телефон
BOOKED = "booked"      # макрос сообщил об успешной записи
FAILED = "failed"      # макрос сообщил, что записаться не вышло
GONE = "gone"          # слот пропал с экрана


@dataclass
class SlotRecord:
    id: str
    date: str              # ISO, "2026-12-09"
    weekday: str           # "ср"
    day: int               # 9
    place: str
    start: str
    end: str
    duration: str | None
    rate_hour: str | None
    rate_order: str | None
    time_text: str = ""
    # Позиция дня слота в полоске дат — ровно та, что была на экране, где виден слот
    # (на таком экране день слота и есть выбранный день), и дата первого дня полоски.
    day_index: int = -1
    strip_start: str = ""
    status: str = ACTIVE
    message_id: int | None = None
    first_seen: float = 0.0
    last_seen: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.place}|{self.start}-{self.end}"


class SlotStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        # {"2026-12-09": {"Место|09:00-11:00": "a1"}}
        self.by_date: dict[str, dict[str, str]] = {}
        self.by_id: dict[str, SlotRecord] = {}
        self._counter = 0
        self.load()

    # ---------- основная логика ----------

    def apply_screen(self, screen: Screen) -> tuple[list[SlotRecord], list[SlotRecord]]:
        """Сравнивает пришедший экран с учётом.

        Возвращает (новые слоты, пропавшие слоты). Новые сразу добавляются в учёт,
        пропавшие убираются из учёта по дате (но остаются в by_id, чтобы кнопка
        и отчёт макроса могли их найти).
        """
        now = time.time()
        d = screen.date.isoformat()
        known = self.by_date.setdefault(d, {})

        seen_keys: set[str] = set()
        new: list[SlotRecord] = []
        for slot in screen.slots:
            if slot.key in seen_keys:
                continue  # дубль на одном экране
            seen_keys.add(slot.key)
            if slot.key in known:
                rec = self.by_id[known[slot.key]]
                rec.last_seen = now
                self._remember_day(rec, screen)
                continue
            rec = self._new_record(screen, slot, now)
            known[slot.key] = rec.id
            self.by_id[rec.id] = rec
            new.append(rec)

        gone: list[SlotRecord] = []
        for key in list(known):
            if key not in seen_keys:
                rec = self.by_id.get(known.pop(key))
                if rec:
                    gone.append(rec)
        return new, gone

    def get(self, slot_id: str) -> SlotRecord | None:
        return self.by_id.get(slot_id)

    def is_on_screen(self, rec: SlotRecord) -> bool:
        """Есть ли слот на экране по последним данным от макроса."""
        return self.by_date.get(rec.date, {}).get(rec.key) == rec.id

    def forget(self, rec: SlotRecord) -> None:
        """Полностью убрать слот (например, если сообщение не отправилось —
        тогда при следующем экране он снова будет считаться новым)."""
        if self.is_on_screen(rec):
            del self.by_date[rec.date][rec.key]
        self.by_id.pop(rec.id, None)

    def active(self) -> list[SlotRecord]:
        ids = [i for slots in self.by_date.values() for i in slots.values()]
        recs = [self.by_id[i] for i in ids if i in self.by_id]
        return sorted(recs, key=lambda r: (r.date, r.start, r.place))

    def prune(self, today: date) -> None:
        """Удаляет прошедшие даты."""
        t = today.isoformat()
        for d in [d for d in self.by_date if d < t]:
            del self.by_date[d]
        for i in [i for i, r in self.by_id.items() if r.date < t]:
            del self.by_id[i]

    def clear(self) -> None:
        self.by_date.clear()
        self.by_id.clear()

    @staticmethod
    def _remember_day(rec: SlotRecord, screen: Screen) -> None:
        if screen.selected_index >= 0 and screen.strip_start:
            rec.day_index = screen.selected_index
            rec.strip_start = screen.strip_start.isoformat()

    def _new_record(self, screen: Screen, slot: Slot, now: float) -> SlotRecord:
        self._counter += 1
        rec = SlotRecord(
            id=_b36(self._counter),
            date=screen.date.isoformat(),
            weekday=screen.weekday,
            day=screen.day,
            place=slot.place,
            start=slot.start,
            end=slot.end,
            duration=slot.duration,
            rate_hour=slot.rate_hour,
            rate_order=slot.rate_order,
            time_text=slot.time_text,
            first_seen=now,
            last_seen=now,
        )
        self._remember_day(rec, screen)
        return rec

    # ---------- сохранение ----------

    def save(self) -> None:
        data = {
            "counter": self._counter,
            "by_date": self.by_date,
            "slots": [asdict(r) for r in self.by_id.values()],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._counter = data.get("counter", 0)
        self.by_date = data.get("by_date", {})
        self.by_id = {s["id"]: SlotRecord(**s) for s in data.get("slots", [])}


def _b36(n: int) -> str:
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = chars[r] + out
        if n == 0:
            return out
