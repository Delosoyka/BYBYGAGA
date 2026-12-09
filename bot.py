import asyncio
import hashlib
import json
import logging
import os
import random
import re
import time
from urllib.parse import urlparse

import aiosqlite
from cryptography.fernet import Fernet
from playwright.async_api import async_playwright

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
OWNER_TG = os.getenv("OWNER_TG", "@Natalikcs").strip()
FERNET_KEY = os.getenv("FERNET_KEY", "")
DB_PATH = os.getenv("DB_PATH", "bot.sqlite3")
HEADLESS = os.getenv("HEADLESS", "1") == "1"

DAILY_CAP = int(os.getenv("DAILY_CAP", "10000"))

DEFAULT_MIN_DELAY = 3
DEFAULT_MAX_DELAY = 6

if not BOT_TOKEN: raise SystemExit("BOT_TOKEN не задан")
if not FERNET_KEY: raise SystemExit("FERNET_KEY не задан")

fernet = Fernet(FERNET_KEY.encode())

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, site TEXT NOT NULL, login TEXT NOT NULL,
  pass_enc TEXT NOT NULL, proxy TEXT, state TEXT, status TEXT NOT NULL DEFAULT 'new',
  daily_cap INTEGER NOT NULL DEFAULT 10000, cooldown_until INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
  UNIQUE(site, login)
);
CREATE TABLE IF NOT EXISTS targets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, target_user_id TEXT NOT NULL, listing_id TEXT,
  title TEXT, url TEXT, user_name TEXT, user_avatar TEXT, gender TEXT, status TEXT NOT NULL DEFAULT 'new',
  attempts INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, UNIQUE(site, target_user_id)
);
CREATE TABLE IF NOT EXISTS sent(
  id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER NOT NULL UNIQUE, account_id INTEGER NOT NULL,
  text TEXT NOT NULL, text_hash TEXT NOT NULL, ts INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sent_hash ON sent(text_hash);
CREATE TABLE IF NOT EXISTS counters(account_id INTEGER NOT NULL, day TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account_id, day));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS chat_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, user_id TEXT NOT NULL,
  tg_message_id INTEGER NOT NULL, text TEXT NOT NULL, ts INTEGER NOT NULL
);
"""

async def db_init():
    async with aiosqlite.connect(DB_PATH) as c:
        await c.executescript(SCHEMA)
        await c.execute("UPDATE targets SET status='new' WHERE status='inflight'")
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('min_delay', ?)", (str(DEFAULT_MIN_DELAY),))
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('max_delay', ?)", (str(DEFAULT_MAX_DELAY),))
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('gender_filter', 'any')")
        await c.commit()

async def get_setting(key, default):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default

async def set_setting(key, value):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, str(value)))
        await c.commit()

async def get_account(acc_id):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute("SELECT * FROM accounts WHERE id=?", (acc_id,))
        return await cur.fetchone()

async def accounts_of(owner_id):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute("SELECT * FROM accounts WHERE owner_id=? ORDER BY id", (owner_id,))
        return await cur.fetchall()

def acc_password(acc) -> str:
    return fernet.decrypt(acc["pass_enc"].encode()).decode()

async def set_account(acc_id, **kw):
    cols = ", ".join(f"{k}=?" for k in kw)
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute(f"UPDATE accounts SET {cols} WHERE id=?", (*kw.values(), acc_id))
        await c.commit()

async def claim_next_target(site):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        gender_filter = await get_setting("gender_filter", "any")
        query = """
            SELECT id FROM targets 
            WHERE site=? AND status='new' AND attempts<3 
            AND id NOT IN (SELECT target_id FROM sent)
        """
        params = [site]
        if gender_filter != "any":
            query += " AND gender=?"
            params.append(gender_filter)
        query += " ORDER BY id LIMIT 1"
        cur = await c.execute(query, tuple(params))
        row = await cur.fetchone()
        if not row: return None
        cur = await c.execute("UPDATE targets SET status='inflight', attempts=attempts+1 WHERE id=? AND status='new'", (row["id"],))
        await c.commit()
        if cur.rowcount != 1: return None
        cur = await c.execute("SELECT * FROM targets WHERE id=?", (row["id"],))
        return await cur.fetchone()

async def mark_target(tid, status):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("UPDATE targets SET status=? WHERE id=?", (status, tid))
        await c.commit()

async def save_sent(target_id, account_id, text, text_hash):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT INTO sent(target_id,account_id,text,text_hash,ts) VALUES(?,?,?,?,?)",
                        (target_id, account_id, text, text_hash, int(time.time())))
        await c.execute("UPDATE targets SET status='sent' WHERE id=?", (target_id,))
        await c.commit()

async def incr_today(acc_id):
    day = time.strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT INTO counters(account_id,day,n) VALUES(?,?,1) ON CONFLICT(account_id,day) DO UPDATE SET n=n+1", (acc_id, day))
        await c.commit()
        cur = await c.execute("SELECT n FROM counters WHERE account_id=? AND day=?", (acc_id, day))
        return (await cur.fetchone())[0]

async def today_count(acc_id):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT n FROM counters WHERE account_id=? AND day=?", (acc_id, time.strftime("%Y-%m-%d")))
        r = await cur.fetchone()
        return r[0] if r else 0

TEMPLATES = [
    "{Добрый день|Здравствуйте}! {Извините за беспокойство|Простите, что отвлекаю}, «%TITLE%» ещё {актуально|в силе|продается}?",
    "{Здравствуйте|Привет}! {Увидела|Заметила} ваше объявление «%TITLE%». Оно ещё {актуально|в наличии}? {Простите, если не вовремя|Извините за беспокойство}.",
    "{Добрый день|Привет}! По объявлению «%TITLE%» — {оно ещё актуально|ещё продаёте}? {Хотела бы уточнить пару деталей|Интересует пара моментов}.",
    "{Здравствуйте|Добрый день}! {Ищу|Присматриваю} {похожую вещь|что-то подобное} и наткнулась на ваше «%TITLE%». {Ещё актуально|Не продали ещё}?",
    "{Привет|Здравствуйте}! {Простите за беспокойство|Извините}, «%TITLE%» {ещё актуально|ещё продаётся}? {Хотела бы уточнить|Интересует}."
]
CTA = [
    "{Если да|Если ещё актуально}, {напишите|черкните} мне в телеграм: %TG%, {я там быстрее отвечу|я там всегда на связи}.",
    "{Мне удобнее|Проще} общаться в тг: %TG%. {Напишите туда|Черкните туда}, {пожалуйста}.",
    "Давайте {свяжемся|пообщаемся} в телеграме? Мой ник: %TG%. {Я там быстрее отвечу|Там удобнее}.",
    "Для связи пишите в тг: %TG%. {Я быстро отвечаю|Я на связи}."
]
TAILS = ["{Спасибо|Заранее спасибо}!", "{Буду ждать|Жду ответа}.", "{Хорошего дня|Всего доброго}!"]

def text_hash(text):
    norm = re.sub(r"\s+", " ", text.lower()).strip()
    return hashlib.sha256(norm.encode()).hexdigest()

def render_message(title):
    tg = OWNER_TG or "телеграм"
    t = random.choice(TEMPLATES).replace("%TITLE%", (title or "ваше объявление")[:70])
    c = random.choice(CTA).replace("%TG%", tg)
    return re.sub(r"\{[^{}]*\}", "", f"{t}\n\n{c}\n{random.choice(TAILS)}")

async def make_message(target):
    title = target["title"] or "ваше объявление"
    text = render_message(title)
    return text, text_hash(text)

SITES = {
    "leboard": {
        "base": "https://leboard.ru",
        "login_url": "https://leboard.ru/",
        "login_fields": ['form[action="/auth/login"] input[name="email"]', '#landing-login-popup input[name="email"]'],
        "pass_fields": ['form[action="/auth/login"] input[name="password"]', '#landing-login-popup input[name="password"]'],
        "submit": ['form[action="/auth/login"] input[name="go-login"]', 'input[type="submit"][value="Войти"]'],
        "chat_btn": ['button.post-mobile__send-msg', 'button:has-text("Написать сообщение")', 'button:has-text("Написать")', 'a:has-text("Написать")'],
        "input": ['#inputMessage', 'textarea.send-message-popup__field', 'textarea'],
        "send": ['#submitMessage', 'button:has-text("Отправить")', 'input[type="submit"][value="Отправить"]'],
        "sent_marker": ['text=Сообщение отправлено', '.send-message-popup__success']
    }
}

async def first_visible(page, selectors, timeout=5000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception: continue
    return None

class SiteAdapter:
    def __init__(self, acc):
        self.acc = acc
        self.cfg = SITES[acc["site"]]
        self._pw = None
        self.browser = None
        self.ctx = None
        self.page = None

    async def __aenter__(self):
        self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.launch(headless=HEADLESS, args=["--no-sandbox", "--disable-dev-shm-usage"])
        kwargs = dict(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36", viewport={"width": 1280, "height": 720}, locale="ru-RU")
        if self.acc["state"]: kwargs["storage_state"] = json.loads(self.acc["state"])
        self.ctx = await self.browser.new_context(**kwargs)
        self.page = await self.ctx.new_page()
        return self

    async def __aexit__(self, *exc):
        try:
            if self.ctx: await self.ctx.close()
        finally:
            if self.browser: await self.browser.close()
            if self._pw: await self._pw.stop()

    async def login(self):
        await self.page.goto(self.cfg["login_url"], wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(2)
        try:
            await self.page.evaluate("""const popup = document.querySelector('#landing-login-popup'); if (popup) { popup.style.display = 'block'; popup.classList.remove('b-none'); }""")
        except: pass
        await asyncio.sleep(1)
        login = await first_visible(self.page, self.cfg["login_fields"], 15000)
        if not login: raise Exception("Нет поля логина")
        await login.click()
        await self.page.keyboard.type(self.acc["login"], delay=20)
        pwd = await first_visible(self.page, self.cfg["pass_fields"], 8000)
        if not pwd: raise Exception("Нет поля пароля")
        await pwd.click()
        await self.page.keyboard.type(acc_password(self.acc), delay=20)
        btn = await first_visible(self.page, self.cfg["submit"], 5000)
        if btn: await btn.click()
        else: await self.page.keyboard.press("Enter")
        await asyncio.sleep(4)

    async def send(self, target, text):
        p = await self.ctx.new_page()
        try:
            await p.goto(target["url"], wait_until="domcontentloaded", timeout=30000)
            await p.wait_for_timeout(2500)
            btn = await first_visible(p, self.cfg["chat_btn"], timeout=4000)
            if not btn: return False, "Кнопка не найдена"
            await btn.click()
            await p.wait_for_timeout(2000)
            box = await first_visible(p, self.cfg["input"], timeout=4000)
            if not box: return False, "Поле ввода не найдено"
            await box.click()
            await box.fill("")
            await p.keyboard.type(text, delay=20)
            await p.wait_for_timeout(1000)
            send_btn = await first_visible(p, self.cfg["send"], timeout=3000)
            if send_btn: await send_btn.click()
            else: await p.keyboard.press("Enter")
            await p.wait_for_timeout(3000)
            try:
                input_val = await box.input_value()
                if not input_val or input_val.strip() == "": return True, "ОК"
            except: pass
            return False, "Не удалось нажать кнопку"
        except Exception as e:
            return False, f"Ошибка: {str(e)[:50]}"
        finally:
            await p.close()

async def account_loop(acc_id, stop, notify_chat_id):
    acc = await get_account(acc_id)
    status_msg = await bot.send_message(notify_chat_id, f"🤖 Акк #{acc_id}: Старт...", parse_mode="HTML")
    async def update_status(text):
        try:
            await bot.edit_message_text(chat_id=notify_chat_id, message_id=status_msg.message_id, text=f"🤖 Акк #{acc_id}\n{text}", parse_mode="HTML")
        except: pass
    try:
        async with SiteAdapter(acc) as ad:
            await update_status("🔄 Вход...")
            await ad.login()
            while not stop.is_set():
                if await today_count(acc_id) >= acc["daily_cap"]: break
                t = await claim_next_target(acc["site"])
                if t is None:
                    await update_status("⚠️ Цели закончились.")
                    break
                text_msg, h = await make_message(t)
                await update_status(f"⏳ Пишу: {t['title'][:20]}...")
                ok, reason = await ad.send(t, text_msg)
                if ok:
                    await save_sent(t["id"], acc_id, text_msg, h)
                    await incr_today(acc_id)
                    await update_status(f"✅ Отправлено: {t['user_name'] or 'Юзер'}")
                else:
                    await mark_target(t["id"], "failed")
                    await update_status(f"⚠️ Ошибка: {t['user_name'] or 'Юзер'} ({reason})")
                await asyncio.sleep(random.uniform(DEFAULT_MIN_DELAY, DEFAULT_MAX_DELAY))
    except Exception as e:
        await update_status(f"💥 ОШИБКА: {str(e)[:100]}")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
router = Router()
TASKS, STOPS = {}, {}

@router.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardBuilder()
    kb.button(text="▶️ Старт", callback_data="run")
    kb.button(text="⏸ Стоп", callback_data="stop")
    kb.adjust(2)
    await m.answer("Меню:", reply_markup=kb.as_markup())

@router.callback_query(F.data == "run")
async def run(c: CallbackQuery):
    started = 0
    for a in await accounts_of(c.from_user.id):
        if f"send_{a['id']}" in TASKS and not TASKS[f"send_{a['id']}"].done(): continue
        stop = asyncio.Event()
        STOPS[a["id"]] = stop
        TASKS[f"send_{a['id']}"] = asyncio.create_task(account_loop(a["id"], stop, c.from_user.id))
        started += 1
    await c.message.edit_text(f"Запущено: {started}")

@router.callback_query(F.data == "stop")
async def stop(c: CallbackQuery):
    for ev in STOPS.values(): ev.set()
    TASKS.clear(); STOPS.clear()
    await c.message.edit_text("Остановлено")

async def main():
    await db_init()
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

@router.callback_query(F.data == "stop")
async def stop(c: CallbackQuery):
    for ev in STOPS.values(): ev.set()
    TASKS.clear(); STOPS.clear()
    await c.message.edit_text("Остановлено")

async def main():
    await db_init()
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
