"""Бэкенд мониторинга слотов: MacroDroid → сервер → Telegram → MacroDroid.

HTTP:
  POST /screen?token=...   — макрос присылает текст экрана (тело запроса)
  POST /result?token=...   — макрос сообщает результат записи (slot_id, status, message)
  GET  /                   — проверка, что сервер жив
Telegram:
  сообщение на каждый новый слот с кнопкой «Записаться»;
  кнопка вызывает вебхук MacroDroid с данными слота.
"""
from __future__ import annotations

import asyncio
import hmac
import html
import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiohttp import web
from dotenv import load_dotenv

from screen_parser import ParseError, Screen, parse_screen
from store import ACTIVE, BOOKED, BOOKING, FAILED, GONE, SlotRecord, SlotStore

load_dotenv()

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
API_TOKEN = os.environ["API_TOKEN"]                     # секрет для запросов от макроса
# Необязательно: без него бот присылает слоты, но кнопка «Записаться» ничего не отправляет
MACRODROID_WEBHOOK_URL = os.getenv("MACRODROID_WEBHOOK_URL", "").strip()
# Секрет, который передаётся в вебхук параметром key — макрос сверяет его перед записью
MACRODROID_WEBHOOK_KEY = os.getenv("MACRODROID_WEBHOOK_KEY", "").strip()


def _int_env(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    return int(value) if value else None


# Координаты полоски дат на экране телефона (в пикселях), чтобы сервер сам считал,
# куда нажать: x = DAY_X0 + day_index * DAY_STEP, y = DAY_Y.
DAY_X0 = _int_env("DAY_X0")      # центр первого дня в полоске
DAY_STEP = _int_env("DAY_STEP")  # расстояние между центрами соседних дней
DAY_Y = _int_env("DAY_Y")        # высота полоски
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
GONE_ACTION = os.getenv("GONE_ACTION", "edit")          # edit — зачеркнуть, delete — удалить
STATE_FILE = os.getenv("STATE_FILE", "state.json")
DEBUG_SCREEN_FILE = os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), "last_screen.txt")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("monitor")

WEEKDAY_FULL = {"пн": "Пн", "вт": "Вт", "ср": "Ср", "чт": "Чт", "пт": "Пт", "сб": "Сб", "вс": "Вс"}
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]

store = SlotStore(STATE_FILE)
queue: asyncio.Queue[Screen] = asyncio.Queue()
router = Router()
bot: Bot
http: aiohttp.ClientSession


def today() -> date:
    return datetime.now(TZ).date()


# ---------------------------------------------------------------- оформление

def render(rec: SlotRecord, header: str = "🆕 <b>Новый слот</b>", note: str | None = None,
           strike: bool = False) -> str:
    d = date.fromisoformat(rec.date)
    time_line = f"🕘 <b>{rec.start} – {rec.end}</b>"
    if rec.duration:
        time_line += f" ({rec.duration} ч)"
    lines = [
        f"📅 <b>{WEEKDAY_FULL.get(rec.weekday, rec.weekday)}, {d.day} {MONTHS[d.month - 1]}</b>",
        f"📍 {html.escape(rec.place)}",
        time_line,
    ]
    money = []
    if rec.rate_hour:
        money.append(f"{rec.rate_hour} ₽/час")
    if rec.rate_order:
        money.append(f"{rec.rate_order} ₽/заказ")
    if money:
        lines.append("💰 " + " · ".join(money))
    body = "\n".join(lines)
    if strike:
        body = f"<s>{body}</s>"
    text = f"{header}\n{body}"
    if note:
        text += f"\n\n{note}"
    return text


def book_kb(rec: SlotRecord, label: str = "✅ Записаться") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data=f"book:{rec.id}")
    ]])


# ---------------------------------------------------------------- Telegram-обёртки

async def tg_call(func, *args, **kwargs):
    """Вызов Telegram API с ожиданием при флуд-лимите."""
    for _ in range(3):
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 0.5)
    return await func(*args, **kwargs)


async def edit(rec: SlotRecord, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    if rec.message_id is None:
        return
    try:
        await tg_call(bot.edit_message_text, chat_id=CHAT_ID, message_id=rec.message_id,
                      text=text, reply_markup=kb)
    except TelegramBadRequest as e:
        log.warning("Не удалось изменить сообщение %s: %s", rec.message_id, e)


# ---------------------------------------------------------------- обработка экрана

async def worker() -> None:
    """Обрабатывает экраны строго по очереди, чтобы не было гонок с сообщениями."""
    while True:
        screen = await queue.get()
        try:
            await process_screen(screen)
        except Exception:
            log.exception("Ошибка обработки экрана")
        finally:
            store.save()
            queue.task_done()


async def process_screen(screen: Screen) -> None:
    store.prune(today())
    new, gone = store.apply_screen(screen)
    if new or gone:
        log.info("%s: новых %d, пропало %d", screen.date, len(new), len(gone))

    for rec in new:
        try:
            msg = await tg_call(bot.send_message, CHAT_ID, render(rec), reply_markup=book_kb(rec))
            rec.message_id = msg.message_id
        except Exception:
            log.exception("Не удалось отправить слот %s — попробуем при следующем экране", rec.key)
            store.forget(rec)

    for rec in gone:
        await handle_gone(rec)


async def handle_gone(rec: SlotRecord) -> None:
    prev = rec.status
    rec.status = GONE
    if prev == BOOKED:
        return  # уже записаны — слот и должен пропасть из доступных
    if prev == BOOKING:
        await edit(rec, render(rec, header="⏳ <b>Запись отправлена</b>",
                               note="ℹ️ Слот пропал из доступных — похоже, запись прошла "
                                    "(или его успели занять)."))
        return
    if GONE_ACTION == "delete" and rec.message_id is not None:
        try:
            await tg_call(bot.delete_message, CHAT_ID, rec.message_id)
            return
        except TelegramBadRequest as e:
            log.warning("Не удалось удалить сообщение: %s", e)
    await edit(rec, render(rec, header="❌ <b>Слот больше недоступен</b>", strike=True))


# ---------------------------------------------------------------- кнопка «Записаться»

def day_index_for(rec: SlotRecord) -> int | None:
    """Позиция дня слота в полоске дат — та, что была на экране, где макрос видел слот.

    Если с тех пор наступил новый день, полоска в приложении сдвигается на день влево,
    поэтому позиция уменьшается на число прошедших дней.
    """
    if rec.day_index < 0:
        return None
    idx = rec.day_index
    if rec.strip_start:
        shift = (today() - date.fromisoformat(rec.strip_start)).days
        if shift > 0:
            idx -= shift
    return idx if idx >= 0 else None


async def trigger_macro(rec: SlotRecord) -> str | None:
    """Вызывает вебхук MacroDroid. Возвращает текст ошибки или None при успехе."""
    d = date.fromisoformat(rec.date)
    params = {
        "slot_id": rec.id,
        "date": d.strftime("%d.%m.%Y"),
        "day": str(rec.day),
        "weekday": rec.weekday,
        "place": rec.place,
        "start": rec.start,
        "end": rec.end,
        "time": rec.time_text or f"{rec.start} - {rec.end}",
    }
    # Позиция дня в полоске дат и точка, куда нажать, чтобы его открыть.
    idx = day_index_for(rec)
    if idx is not None:
        params["day_index"] = str(idx)
        if DAY_X0 is not None and DAY_STEP is not None and DAY_Y is not None:
            params["day_x"] = str(DAY_X0 + idx * DAY_STEP)
            params["day_y"] = str(DAY_Y)
    else:
        log.warning("Позиция дня %s в полоске неизвестна — координаты не отправлены", d)
    log.info("Вебхук для слота %s: %s", rec.id, params)
    if MACRODROID_WEBHOOK_KEY:
        params["key"] = MACRODROID_WEBHOOK_KEY
    try:
        async with http.get(MACRODROID_WEBHOOK_URL, params=params,
                            timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status >= 400:
                return f"MacroDroid ответил {resp.status}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


@router.callback_query(F.data.startswith("book:"))
async def on_book(cb: CallbackQuery) -> None:
    if cb.message is None or cb.message.chat.id != CHAT_ID:
        await cb.answer("Нет доступа", show_alert=True)
        return
    rec = store.get(cb.data.split(":", 1)[1])
    if rec is None or rec.status == GONE:
        await cb.answer("Слот уже недоступен", show_alert=True)
        return
    if rec.status == BOOKED:
        await cb.answer("Вы уже записаны на этот слот")
        return
    if not MACRODROID_WEBHOOK_URL:
        await cb.answer("Запись пока не настроена: не задан MACRODROID_WEBHOOK_URL в .env",
                        show_alert=True)
        return

    err = await trigger_macro(rec)
    if err:
        await cb.answer(f"Не удалось отправить команду на телефон: {err}"[:200], show_alert=True)
        return

    rec.status = BOOKING
    store.save()
    await edit(rec, render(rec, header="⏳ <b>Запись отправлена</b>",
                           note="Команда ушла на телефон, ждём результат…"),
               book_kb(rec, "🔁 Отправить ещё раз"))
    await cb.answer("Отправлено на телефон")


# ---------------------------------------------------------------- команды бота

@router.message(Command("start"))
async def cmd_start(m: Message) -> None:
    await m.answer(f"Бот мониторинга слотов.\nID этого чата: <code>{m.chat.id}</code>\n\n"
                   "/slots — текущие слоты\n/clear — сбросить учёт")


@router.message(Command("slots"), F.chat.id == CHAT_ID)
async def cmd_slots(m: Message) -> None:
    recs = store.active()
    if not recs:
        await m.answer("Сейчас слотов нет.")
        return
    lines = []
    for r in recs:
        d = date.fromisoformat(r.date)
        lines.append(f"• {r.weekday} {d.day}.{d.month:02d} {r.start}–{r.end} — {html.escape(r.place)}")
    await m.answer("\n".join(lines))


@router.message(Command("clear"), F.chat.id == CHAT_ID)
async def cmd_clear(m: Message) -> None:
    store.clear()
    store.save()
    await m.answer("Учёт слотов очищен. Новые экраны пришлют все слоты заново.")


# ---------------------------------------------------------------- HTTP

def check_token(request: web.Request) -> None:
    token = request.query.get("token") or request.headers.get("X-Token", "")
    if not hmac.compare_digest(token, API_TOKEN):
        raise web.HTTPUnauthorized(text="bad token")


async def read_params(request: web.Request) -> dict[str, str]:
    params = dict(request.query)
    if request.can_read_body:
        if request.content_type == "application/json":
            data = await request.json()
            if isinstance(data, dict):
                params.update({k: str(v) for k, v in data.items()})
        elif request.content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
            params.update({k: str(v) for k, v in (await request.post()).items()})
        else:
            params.setdefault("text", await request.text())
    return params


async def handle_screen(request: web.Request) -> web.Response:
    check_token(request)
    params = await read_params(request)
    text = params.get("text") or params.get("screen") or ""
    # для отладки разбора — рядом с state.json
    with open(DEBUG_SCREEN_FILE, "w", encoding="utf-8") as f:
        f.write(text)
    try:
        screen = parse_screen(text, today())
    except ParseError as e:
        log.warning("Не разобрал экран: %s | %.200s", e, text)
        return web.json_response({"ok": False, "error": str(e)}, status=422)
    log.info("Экран: выбран %s %s (%s), позиция в полоске %s, полоска %s, слотов %d",
             screen.weekday, screen.day, screen.date, screen.selected_index,
             screen.day_strip, len(screen.slots))
    await queue.put(screen)
    return web.json_response({"ok": True, "date": screen.date.isoformat(), "slots": len(screen.slots)})


async def handle_result(request: web.Request) -> web.Response:
    check_token(request)
    params = await read_params(request)
    rec = store.get(params.get("slot_id", ""))
    if rec is None:
        return web.json_response({"ok": False, "error": "unknown slot_id"}, status=404)

    success = params.get("status", "").strip().lower() in ("ok", "success", "true", "1", "yes", "да")
    message = params.get("message", "").strip()
    if success:
        rec.status = BOOKED
        await edit(rec, render(rec, header="✅ <b>Вы записаны</b>"))
    else:
        note = "⚠️ Не получилось записаться" + (f": {html.escape(message)}" if message else "")
        if store.is_on_screen(rec):
            rec.status = FAILED
            await edit(rec, render(rec, header="⚠️ <b>Запись не удалась</b>", note=note),
                       book_kb(rec, "🔁 Попробовать снова"))
        else:
            rec.status = GONE
            await edit(rec, render(rec, header="❌ <b>Запись не удалась</b>", note=note, strike=True))
    store.save()
    return web.json_response({"ok": True})


async def handle_health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


# ---------------------------------------------------------------- запуск

async def main() -> None:
    global bot, http
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    http = aiohttp.ClientSession()

    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.router.add_get("/", handle_health)
    app.router.add_post("/screen", handle_screen)
    app.router.add_route("*", "/result", handle_result)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, HOST, PORT).start()
    log.info("HTTP-сервер слушает %s:%s", HOST, PORT)
    if not MACRODROID_WEBHOOK_URL:
        log.warning("MACRODROID_WEBHOOK_URL не задан — слоты будут приходить, "
                    "но кнопка «Записаться» работать не будет")
    if None in (DAY_X0, DAY_STEP, DAY_Y):
        log.warning("Не заданы DAY_X0/DAY_STEP/DAY_Y (сейчас %s/%s/%s) — "
                    "day_x и day_y в вебхук не попадут", DAY_X0, DAY_STEP, DAY_Y)
    else:
        log.info("Координаты полоски дат: X0=%s, шаг=%s, Y=%s", DAY_X0, DAY_STEP, DAY_Y)

    worker_task = asyncio.create_task(worker())
    dp = Dispatcher()
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        worker_task.cancel()
        await runner.cleanup()
        await http.close()
        await bot.session.close()
        store.save()


if __name__ == "__main__":
    asyncio.run(main())
