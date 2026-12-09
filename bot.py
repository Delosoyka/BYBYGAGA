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
from aiogram.types import CallbackQuery, Message, BufferedInputFile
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
DEFAULT_MAX_DELAY = 5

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
        cur = await c.execute("""
            SELECT id FROM targets 
            WHERE site=? AND status='new' AND attempts<3 
            ORDER BY id LIMIT 1
        """, (site,))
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

async def get_stats():
    async with aiosqlite.connect(DB_PATH) as c:
        out = {}
        for name, sql in (("accounts", "SELECT COUNT(*) FROM accounts"),("targets_new", "SELECT COUNT(*) FROM targets WHERE status='new'"),("targets_sent", "SELECT COUNT(*) FROM targets WHERE status='sent'"),("targets_failed", "SELECT COUNT(*) FROM targets WHERE status='failed'"),("sent_total", "SELECT COUNT(*) FROM sent")):
            cur = await c.execute(sql)
            out[name] = (await cur.fetchone())[0]
        return out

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
        "logged_markers": ["выйти", "мой профиль", "мои объявления", "выход"],
        "page_param": "?page=",
        "chat_btn": ['button.post-mobile__send-msg', 'button:has-text("Написать сообщение")', 'button:has-text("Написать")', 'a:has-text("Написать")', '.js-event[data-event*="message"]'],
        "input": ['#inputMessage', 'textarea.send-message-popup__field', 'textarea', 'input[type="text"][name="message"]'],
        "send": ['#submitMessage', 'button:has-text("Отправить")', 'input[type="submit"][value="Отправить"]'],
        "sent_marker": ['text=Сообщение отправлено', '.send-message-popup__success'],
        "inbox_url": "https://leboard.ru/ru/messages",
        "card_js": r"""
        () => {
          const out = [];
          const cards = document.querySelectorAll('.card-post, article.card-post, .card-post-vip');
          for (const card of cards) {
            const linkEl = card.querySelector('a.card-post__link-wrap') || card.querySelector('a.card-post-vip__link-wrap') || card.querySelector('a[href*="/ru/"]');
            if (!linkEl) continue;
            const href = linkEl.href.split('#')[0].split('?')[0];
            let path;
            try { path = new URL(href).pathname; } catch (e) { continue; }
            const m = path.match(/_(\d+)$/) || path.match(/-(\d+)$/) || path.match(/(\d+)$/);
            if (!m) continue;
            const listing_id = m[1];
            if (out.find(r => r.listing_id === listing_id)) continue;
            let uid = null, uname = "", uavatar = "";
            const userLink = card.querySelector('a.card-post__user, a.info-user');
            if (userLink) {
              const mm = (userLink.getAttribute('href') || '').match(/\/user\/(\d+)/);
              if (mm) uid = mm[1];
              const nameEl = userLink.querySelector('.card-post__user-name, .user-info__name');
              if (nameEl) uname = nameEl.textContent.trim();
              const img = userLink.querySelector('img');
              if (img) uavatar = img.src;
            }
            let title = (linkEl.getAttribute('title') || '').trim();
            if (!title) {
              const titleEl = card.querySelector('.card-post__title, .vip-info__title');
              if (titleEl) title = titleEl.textContent.trim();
            }
            out.push({ listing_id, target_user_id: uid || ('lst'+listing_id), title: title.slice(0,70), url: href, user_name: uname, user_avatar: uavatar });
          }
          return out;
        }
        """
    }
}

UAS = ["Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"]

async def first_visible(page, selectors, timeout=5000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception: continue
    return None

class SiteAdapter:
    def __init__(self, acc, status_callback=None):
        self.acc = acc
        self.cfg = SITES[acc["site"]]
        self._pw = None
        self.browser = None
        self.ctx = None
        self.page = None
        self.status_callback = status_callback

    async def __aenter__(self):
        self._pw = await async_playwright().start()
        self.browser = await self._pw.chromium.launch(headless=HEADLESS, args=["--no-sandbox", "--disable-dev-shm-usage"])
        kwargs = dict(user_agent=random.choice(UAS), viewport={"width": 1280, "height": 720}, locale="ru-RU")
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
            if not btn: return False
                
            await btn.click()
            await p.wait_for_timeout(2000)
            
            box = await first_visible(p, self.cfg["input"], timeout=4000)
            if not box: return False
                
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
                if not input_val or input_val.strip() == "": return True
            except: pass
            return False
        except Exception:
            return False
        finally:
            await p.close()

async def account_loop(acc_id, stop, notify_chat_id):
    acc = await get_account(acc_id)
    status_msg = await bot.send_message(notify_chat_id, f"🤖 Акк #{acc_id}: старт...", parse_mode="HTML")
    
    async def update_status(text):
        try:
            await bot.edit_message_text(chat_id=notify_chat_id, message_id=status_msg.message_id, text=f"🤖 Акк #{acc_id}\n{text}", parse_mode="HTML")
        except: pass

    try:
        async with SiteAdapter(acc) as ad:
            await update_status("🔄 Авторизация...")
            await ad.login()
            
            while not stop.is_set():
                if await today_count(acc_id) >= acc["daily_cap"]: break
                
                t = await claim_next_target(acc["site"])
                if t is None:
                    await update_status("⚠️ Цели закончились.")
                    break
                
                text_msg, h = await make_message(t)
                await update_status(f"⏳ Пишу: {t['title'][:20]}...")
                
                ok = await ad.send(t, text_msg)
                
                if ok:
                    await save_sent(t["id"], acc_id, text_msg, h)
                    await incr_today(acc_id)
                    await update_status(f"✅ Отправлено: {t['user_name'] or 'Юзер'}")
                else:
                    await mark_target(t["id"], "failed")
                    await update_status(f"⚠️ Ошибка отправки: {t['user_name'] or 'Юзер'}")
                    
                await asyncio.sleep(random.uniform(DEFAULT_MIN_DELAY, DEFAULT_MAX_DELAY))
                
    except Exception as e:
        await update_status(f"💥 ОШИБКА: {str(e)[:100]}")
