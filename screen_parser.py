"""Разбор текста экрана, который присылает макрос MacroDroid.

Пример входа (словарь, превращённый в строку):
    []: Доступные[$2]: Ваши слоты[$3]: вт80/12[$4]: ср9[$5]: чт100/12 ...
    [$11]: Выбрано дарксторов: 2[$12]: Красного Текстильщика, 10-12С SUPER1 слот
    [$13]: 09:00 - 11:00 ∙ 2 ч250 ₽ в час · 30 ₽ за заказ   бонус ...[$14]: Записаться
    [$15]: Не нашли подходящие слоты?...
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

# Разделитель элементов: "[]: " или "[$12]: "
ITEM_SPLIT_RE = re.compile(r"\[\$?\d*\]:\s?")
# Элементы приходят с переносами строк ("чт\n10\n0/12"), split_items превращает их
# в "чт 10 0/12". Старый склеенный вид ("чт100/12") тоже поддерживается.
# Выбранный день: только день недели и число, БЕЗ "0/12" в конце, например "ср 9".
SELECTED_DAY_RE = re.compile(r"^(пн|вт|ср|чт|пт|сб|вс)\s*(\d{1,2})$", re.IGNORECASE)
# Любой день из полоски дат (выбранный или нет)
ANY_DAY_RE = re.compile(r"^(пн|вт|ср|чт|пт|сб|вс)\s*\d{1,2}(?:\s*\d+/\d+)?$", re.IGNORECASE)
# Пометки после названия даркстора, которые не входят в название
STORE_BADGES_RE = re.compile(r"(?:\s*(?:[·•∙]|Любимый))+\s*$", re.IGNORECASE)
DARKSTORES_RE = re.compile(r"^Выбрано дарксторов:\s*(\d+)", re.IGNORECASE)
# Заголовок даркстора: название, сразу за ним "N слот/слота/слотов"
STORE_HEADER_RE = re.compile(r"^(.*?)\s*(\d+)\s*слот(?:а|ов)?\s*$", re.IGNORECASE)
TIME_RANGE_RE = re.compile(r"^(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})")
DURATION_RE = re.compile(r"[∙·•]\s*(\d+(?:[.,]\d+)?)\s*ч")
RATE_HOUR_RE = re.compile(r"(\d[\d\s]*)\s*₽\s*в\s*час")
RATE_ORDER_RE = re.compile(r"(\d[\d\s]*)\s*₽\s*за\s*заказ")
FOOTER_RE = re.compile(r"^Не нашли подходящие", re.IGNORECASE)
BOOK_BUTTON = "записаться"


@dataclass
class Slot:
    place: str
    start: str
    end: str
    duration: str | None = None
    rate_hour: str | None = None
    rate_order: str | None = None
    time_text: str = ""   # время ровно как на экране, например "09:00 - 11:00"
    raw: str = ""

    @property
    def key(self) -> str:
        """Ключ, по которому слот считается «тем же самым» внутри одной даты."""
        return f"{self.place}|{self.start}-{self.end}"


@dataclass
class Screen:
    weekday: str          # "ср"
    day: int              # 9
    date: date            # полная дата, восстановленная по дню недели и числу
    slots: list[Slot] = field(default_factory=list)
    stores_selected: int | None = None
    # Полоска дней ровно как на экране: ["вт80/12", "ср9", "чт100/12", ...]
    day_strip: list[str] = field(default_factory=list)
    selected_index: int = -1   # позиция выбранного дня в day_strip

    @property
    def strip_start(self) -> date | None:
        """Дата первого дня в полоске: дни идут подряд, поэтому считаем от выбранного.

        Цифры из склеенных элементов ("вт110/12" — 11 + 0/12 или 1 + 10/12?) не разбираем.
        """
        if self.selected_index < 0:
            return None
        return self.date - timedelta(days=self.selected_index)


class ParseError(ValueError):
    pass


def split_items(text: str) -> list[str]:
    parts = ITEM_SPLIT_RE.split(text)
    # переносы строк и повторные пробелы внутри элемента → один пробел
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p and p.strip()]


def infer_date(weekday: str, day: int, today: date) -> date:
    """Восстанавливает полную дату по числу и дню недели (месяца в тексте нет).

    Ищем ближайшую дату (от вчера и до +2 месяцев), у которой совпадают и число,
    и день недели. Если не нашли (например, сбиты часы), берём ближайшую по числу.
    """
    wd = WEEKDAYS.index(weekday.lower())
    fallback = None
    for offset in range(-1, 62):
        d = today + timedelta(days=offset)
        if d.day != day:
            continue
        if d.weekday() == wd:
            return d
        if fallback is None:
            fallback = d
    if fallback is None:
        raise ParseError(f"Не удалось подобрать дату для {weekday}{day}")
    return fallback


def _parse_slot(line: str, place: str) -> Slot:
    m = TIME_RANGE_RE.match(line)
    assert m
    dur = DURATION_RE.search(line)
    rh = RATE_HOUR_RE.search(line)
    ro = RATE_ORDER_RE.search(line)
    return Slot(
        place=place,
        start=m.group(1).zfill(5),
        end=m.group(2).zfill(5),
        duration=dur.group(1).replace(",", ".") if dur else None,
        rate_hour=re.sub(r"\s", "", rh.group(1)) if rh else None,
        rate_order=re.sub(r"\s", "", ro.group(1)) if ro else None,
        time_text=m.group(0).strip(),
        raw=re.sub(r"\s+", " ", line).strip(),
    )


def _store_name(header: str, slots_after: int) -> str | None:
    """Достаёт название даркстора из строки вида 'Название ...SUPER1 слот'.

    Число слотов приклеено к названию, поэтому если название само кончается цифрой,
    регулярка может ошибиться. Сначала пробуем отрезать ровно то число слотов,
    которое реально идёт следом; если не вышло — используем регулярку.
    """
    m = re.match(rf"^(.*?)\s*{slots_after}\s*слот(?:а|ов)?\s*$", header, re.IGNORECASE)
    if not (m and m.group(1).strip()):
        m = STORE_HEADER_RE.match(header)
    if not (m and m.group(1).strip()):
        return None
    # "Дунайский, 27к1 SUPER Любимый ·" → "Дунайский, 27к1 SUPER"
    name = STORE_BADGES_RE.sub("", m.group(1)).strip()
    return name or None


def parse_screen(text: str, today: date) -> Screen:
    items = split_items(text)

    # 1. Выбранная дата — элемент полоски дней без "0/12".
    selected = None
    for it in items:
        m = SELECTED_DAY_RE.match(it)
        if m:
            selected = (m.group(1).lower(), int(m.group(2)))
            break
    if not selected:
        raise ParseError("Не найден выбранный день (элемент вида 'ср9')")

    # 2. Начало блока дарксторов.
    start_idx = None
    stores_selected = None
    for i, it in enumerate(items):
        m = DARKSTORES_RE.match(it)
        if m:
            start_idx = i + 1
            stores_selected = int(m.group(1))
            break
    if start_idx is None:
        # Без этой строки нельзя быть уверенным, что экран загрузился целиком —
        # тогда лучше ничего не трогать, чем пометить все слоты пропавшими.
        raise ParseError("Не найдена строка 'Выбрано дарксторов'")

    # 3. Делим блок на группы: заголовок даркстора + его слоты.
    groups: list[tuple[str, list[str]]] = []
    for it in items[start_idx:]:
        if FOOTER_RE.match(it):
            break
        if it.lower() == BOOK_BUTTON or ANY_DAY_RE.match(it):
            continue
        if TIME_RANGE_RE.match(it):
            if not groups:
                groups.append(("Неизвестный даркстор", []))
            groups[-1][1].append(it)
        else:
            groups.append((it, []))

    slots: list[Slot] = []
    for header, slot_lines in groups:
        if not slot_lines:
            continue  # заголовок без слотов или посторонний текст
        place = _store_name(header, len(slot_lines)) or header
        slots.extend(_parse_slot(line, place) for line in slot_lines)

    # 4. Полоска дат — подряд идущие элементы-дни до блока дарксторов.
    day_strip: list[str] = []
    selected_index = -1
    for it in items[:start_idx]:
        if ANY_DAY_RE.match(it):
            if SELECTED_DAY_RE.match(it) and selected_index < 0:
                selected_index = len(day_strip)
            day_strip.append(it)

    weekday, day = selected
    return Screen(
        weekday=weekday,
        day=day,
        date=infer_date(weekday, day, today),
        slots=slots,
        stores_selected=stores_selected,
        day_strip=day_strip,
        selected_index=selected_index,
    )
