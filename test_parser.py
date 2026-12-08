from datetime import date

import pytest

from screen_parser import ParseError, parse_screen, split_items

SAMPLE = (
    "[]: Доступные[$2]: Ваши слоты[$3]: вт80/12[$4]: ср9[$5]: чт100/12[$6]: пт110/12"
    "[$7]: сб120/12[$8]: вс130/12[$9]: пн140/12[$10]: вт150/12[$11]: Выбрано дарксторов: 2"
    "[$12]: Красного Текстильщика, 10-12С SUPER1 слот"
    "[$13]: 09:00 - 11:00 ∙ 2 ч250 ₽ в час · 30 ₽ за заказ   бонус  за время на маршрутах"
    "[$14]: Записаться[$15]: Не нашли подходящие слоты?Попробуйте изменить список "
    "дарксторовИзменить список дарксторов"
)

TODAY = date(2026, 12, 8)  # вторник


def test_split():
    items = split_items(SAMPLE)
    assert items[0] == "Доступные"
    assert items[3] == "ср9"


def test_sample():
    s = parse_screen(SAMPLE, TODAY)
    assert (s.weekday, s.day) == ("ср", 9)
    assert s.date == date(2026, 12, 9)
    assert s.stores_selected == 2
    assert len(s.slots) == 1
    slot = s.slots[0]
    assert slot.place == "Красного Текстильщика, 10-12С SUPER"
    assert (slot.start, slot.end) == ("09:00", "11:00")
    assert slot.duration == "2"
    assert slot.rate_hour == "250"
    assert slot.rate_order == "30"


def test_two_stores_many_slots():
    text = (
        "[]: Доступные[$2]: Ваши слоты[$3]: вт80/12[$4]: ср90/12[$5]: чт10"
        "[$6]: Выбрано дарксторов: 2"
        "[$7]: Склад 123 слота"
        "[$8]: 09:00 - 11:00 ∙ 2 ч250 ₽ в час · 30 ₽ за заказ[$9]: Записаться"
        "[$10]: 12:00 - 16:00 ∙ 4 ч250 ₽ в час · 30 ₽ за заказ[$11]: Записаться"
        "[$12]: 18:00 - 23:00 ∙ 5 ч300 ₽ в час · 30 ₽ за заказ[$13]: Записаться"
        "[$14]: Ленина, 52 слота"
        "[$15]: 8:00 - 10:00 ∙ 2 ч250 ₽ в час[$16]: Записаться"
        "[$17]: 10:00 - 12:00 ∙ 2 ч250 ₽ в час[$18]: Записаться"
        "[$19]: Не нашли подходящие слоты?"
    )
    s = parse_screen(text, TODAY)
    assert s.date == date(2026, 12, 10)
    assert [x.place for x in s.slots] == ["Склад 12"] * 3 + ["Ленина, 5"] * 2
    assert s.slots[3].start == "08:00"
    assert len({x.key for x in s.slots}) == 5


def test_no_slots():
    text = "[]: Доступные[$3]: ср9[$4]: Выбрано дарксторов: 2[$5]: Не нашли подходящие слоты?"
    s = parse_screen(text, TODAY)
    assert s.slots == []


def test_month_rollover():
    s = parse_screen("[]: пт1[$2]: Выбрано дарксторов: 1", date(2026, 12, 30))
    assert s.date == date(2027, 1, 1)


def test_day_strip():
    s = parse_screen(SAMPLE, TODAY)
    assert s.day_strip[:3] == ["вт80/12", "ср9", "чт100/12"]
    assert s.find_day(date(2026, 12, 9)) == ("ср9", 1)
    assert s.find_day(date(2026, 12, 10)) == ("чт100/12", 2)
    # "пт110/12" — это 11-е, хотя цифры склеены
    assert s.find_day(date(2026, 12, 11)) == ("пт110/12", 3)
    assert s.find_day(date(2026, 12, 15)) == ("вт150/12", 7)
    assert s.find_day(date(2026, 12, 20)) is None


def test_incomplete_screen_raises():
    with pytest.raises(ParseError):
        parse_screen("[]: Доступные[$3]: ср9", TODAY)
    with pytest.raises(ParseError):
        parse_screen("[]: Загрузка...", TODAY)
