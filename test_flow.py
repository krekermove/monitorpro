"""Проверка логики без настоящего Telegram: бот и вебхук подменены заглушками."""
import asyncio
import os
from datetime import date

os.environ.update(BOT_TOKEN="1:x", CHAT_ID="100", API_TOKEN="secret",
                  MACRODROID_WEBHOOK_URL="http://example.invalid/hook")

import main  # noqa: E402
from screen_parser import parse_screen  # noqa: E402
from store import BOOKING, GONE, SlotStore  # noqa: E402
from test_parser import SAMPLE, TODAY  # noqa: E402


class FakeMsg:
    def __init__(self, mid):
        self.message_id = mid


class FakeBot:
    def __init__(self):
        self.sent, self.edited, self.deleted = [], [], []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append(text)
        return FakeMsg(len(self.sent))

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((message_id, text, reply_markup))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


def setup(tmp_path):
    main.store = SlotStore(tmp_path / "state.json")
    main.bot = FakeBot()
    main.today = lambda: TODAY


def test_new_repeat_gone(tmp_path):
    setup(tmp_path)
    screen = parse_screen(SAMPLE, TODAY)

    asyncio.run(main.process_screen(screen))
    assert len(main.bot.sent) == 1
    assert "Красного Текстильщика" in main.bot.sent[0]

    # тот же экран — ничего нового
    asyncio.run(main.process_screen(screen))
    assert len(main.bot.sent) == 1

    # слот пропал — сообщение зачёркнуто, кнопки нет
    empty = parse_screen("[]: ср9[$2]: Выбрано дарксторов: 2[$3]: Не нашли подходящие", TODAY)
    asyncio.run(main.process_screen(empty))
    mid, text, kb = main.bot.edited[-1]
    assert mid == 1 and "больше недоступен" in text and kb is None
    assert main.store.active() == []

    # слот появился снова — новое сообщение
    asyncio.run(main.process_screen(screen))
    assert len(main.bot.sent) == 2


def test_other_date_untouched(tmp_path):
    setup(tmp_path)
    asyncio.run(main.process_screen(parse_screen(SAMPLE, TODAY)))
    other = parse_screen("[]: чт10[$2]: Выбрано дарксторов: 2", TODAY)
    asyncio.run(main.process_screen(other))
    assert main.bot.edited == []
    assert len(main.store.active()) == 1


def test_booking_then_gone(tmp_path):
    setup(tmp_path)
    asyncio.run(main.process_screen(parse_screen(SAMPLE, TODAY)))
    rec = main.store.active()[0]
    rec.status = BOOKING
    empty = parse_screen("[]: ср9[$2]: Выбрано дарксторов: 2", TODAY)
    asyncio.run(main.process_screen(empty))
    assert "похоже, запись прошла" in main.bot.edited[-1][1]
    assert rec.status == GONE


class FakeResp:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeHttp:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return FakeResp()


def test_webhook_key(tmp_path, monkeypatch):
    setup(tmp_path)
    asyncio.run(main.process_screen(parse_screen(SAMPLE, TODAY)))
    rec = main.store.active()[0]
    main.http = FakeHttp()

    monkeypatch.setattr(main, "MACRODROID_WEBHOOK_KEY", "")
    assert asyncio.run(main.trigger_macro(rec)) is None
    assert "key" not in main.http.calls[-1][1]

    monkeypatch.setattr(main, "MACRODROID_WEBHOOK_KEY", "s3cret")
    asyncio.run(main.trigger_macro(rec))
    params = main.http.calls[-1][1]
    assert params["key"] == "s3cret"
    assert params["time"] == "09:00 - 11:00" and params["slot_id"] == rec.id
    assert "day_text" not in params
    for name in ("DAY_X0", "DAY_STEP", "DAY_Y"):
        monkeypatch.setattr(main, name, None)
    # позиция дня — та, что была на экране со слотом ("ср9" — второй в полоске)
    assert rec.day_index == 1 and rec.strip_start == "2026-12-08"
    asyncio.run(main.trigger_macro(rec))
    assert main.http.calls[-1][1]["day_index"] == "1"
    assert "day_x" not in main.http.calls[-1][1]
    # наступил следующий день — полоска сдвинулась на день
    monkeypatch.setattr(main, "today", lambda: date(2026, 12, 9))
    asyncio.run(main.trigger_macro(rec))
    assert main.http.calls[-1][1]["day_index"] == "0"
    monkeypatch.setattr(main, "today", lambda: TODAY)
    # с настроенными координатами — готовая точка для нажатия
    monkeypatch.setattr(main, "DAY_X0", 70)
    monkeypatch.setattr(main, "DAY_STEP", 130)
    monkeypatch.setattr(main, "DAY_Y", 420)
    asyncio.run(main.trigger_macro(rec))
    assert main.http.calls[-1][1]["day_x"] == "200"
    assert main.http.calls[-1][1]["day_y"] == "420"


def test_day_index_from_screen_not_from_date(tmp_path):
    """Полоска начинается не с сегодня — позиция всё равно берётся с экрана."""
    setup(tmp_path)
    text = ("[]: пт110/12[$2]: сб120/12[$3]: вс13[$4]: пн140/12[$5]: Выбрано дарксторов: 1"
            "[$6]: Склад1 слот[$7]: 10:00 - 12:00 ∙ 2 ч")
    asyncio.run(main.process_screen(parse_screen(text, TODAY)))
    rec = main.store.active()[0]
    assert rec.date == "2026-12-13" and rec.day_index == 2


def test_state_persists(tmp_path):
    setup(tmp_path)
    asyncio.run(main.process_screen(parse_screen(SAMPLE, TODAY)))
    main.store.save()
    again = SlotStore(tmp_path / "state.json")
    new, gone = again.apply_screen(parse_screen(SAMPLE, TODAY))
    assert new == [] and gone == []
    again.prune(date(2026, 12, 10))
    assert again.active() == []
