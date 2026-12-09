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
DAILY_CAP = int(os.getenv("DAILY_CAP", "1000"))

# УСКОРЕННЫЕ ПАУЗЫ
DEFAULT_MIN_DELAY = 10
DEFAULT_MAX_DELAY = 15

if not BOT_TOKEN: raise SystemExit("BOT_TOKEN не задан")
if not FERNET_KEY: raise SystemExit("FERNET_KEY не задан")

fernet = Fernet(FERNET_KEY.encode())

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, site TEXT NOT NULL, login TEXT NOT NULL,
  pass_enc TEXT NOT NULL, proxy TEXT, state TEXT, status TEXT NOT NULL DEFAULT 'new',
  daily_cap INTEGER NOT NULL DEFAULT 1000, cooldown_until INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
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
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('parse_filter', 'new')")
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('parse_pages', '5')")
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

async def add_account(owner_id, site, login, password, proxy=None):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute(
            "INSERT OR REPLACE INTO accounts(owner_id,site,login,pass_enc,proxy,daily_cap,created_at) VALUES(?,?,?,?,?,?,?)",
            (owner_id, site, login, fernet.encrypt(password.encode()).decode(), proxy, DAILY_CAP, int(time.time())))
        await c.commit()
        return cur.lastrowid

async def get_account(acc_id):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute("SELECT * FROM accounts WHERE id=?", (acc_id,))
        return await cur.fetchone()

async def del_account(acc_id):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
        await c.commit()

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

FEMALE_NAMES = ["анна", "мария", "елена", "ольга", "наталья", "ирина", "татьяна", "светлана", "юлия", "екатерина", "дарья", "анастасия", "виктория", "евгения", "валентина", "галина", "людмила", "марина", "вера", "любовь"]
MALE_NAMES = ["александр", "дмитрий", "максим", "сергей", "андрей", "алексей", "артем", "илья", "кирилл", "михаил", "никита", "матвей", "роман", "егор", "иван", "павел", "евгений", "владимир", "николай"]

def determine_gender(name):
    if not name: return "unknown"
    name_lower = name.lower().strip()
    if any(f in name_lower for f in FEMALE_NAMES): return "female"
    if any(m in name_lower for m in MALE_NAMES): return "male"
    return "unknown"

async def add_targets(site, rows):
    added = 0
    async with aiosqlite.connect(DB_PATH) as c:
        for r in rows:
            gender = determine_gender(r.get("user_name", ""))
            cur = await c.execute(
                "INSERT OR IGNORE INTO targets(site,target_user_id,listing_id,title,url,user_name,user_avatar,gender,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (site, str(r["target_user_id"]), r.get("listing_id"), r.get("title"), r.get("url"), r.get("user_name"), r.get("user_avatar"), gender, int(time.time())))
            added += cur.rowcount
        await c.commit()
    return added

async def claim_next_target(site):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        gender_filter = await get_setting("gender_filter", "any")
        
        # ЖЕСТКАЯ ЗАЩИТА ОТ ДУБЛЕЙ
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

async def requeue_failed():
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("UPDATE targets SET status='new', attempts=0 WHERE status='failed'")
        await c.commit()
        return cur.rowcount

async def save_sent(target_id, account_id, text, text_hash):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT INTO sent(target_id,account_id,text,text_hash,ts) VALUES(?,?,?,?,?)",
                        (target_id, account_id, text, text_hash, int(time.time())))
        await c.execute("UPDATE targets SET status='sent' WHERE id=?", (target_id,))
        await c.commit()

async def text_used(text_hash):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT 1 FROM sent WHERE text_hash=?", (text_hash,))
        return await cur.fetchone() is not None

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

SPIN = re.compile(r"\{([^{}]*)\}")
OPT = re.compile(r"\[([^\[\]]*)\]")

def _spintax(text):
    while True:
        m = SPIN.search(text)
        if not m: break
        text = text[:m.start()] + random.choice(m.group(1).split("|")) + text[m.end():]
    while True:
        m = OPT.search(text)
        if not m: break
        text = text[:m.start()] + random.choice(["", m.group(1)]) + text[m.end():]
    return text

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
    return _spintax(f"{t}\n\n{c}\n{random.choice(TAILS)}")

async def make_message(target):
    title = target["title"] or "ваше объявление"
    for _ in range(40):
        text = render_message(title)
        h = text_hash(text)
        if not await text_used(h): return text, h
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
        "chat_btn": ['button.post-mobile__send-msg', 'button:has-text("Написать сообщение")', 'button:has-text("Отправить сообщение")', 'a:has-text("Написать сообщение")'],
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
    },
    "gde": {
        "base": "https://gde.ru",
        "login_url": "https://gde.ru/login",
        "login_fields": ['input[name="email"]', 'input[name="login"]', 'input[type="email"]', 'input[placeholder*="mail"]'],
        "pass_fields": ['input[name="password"]', 'input[type="password"]', 'input[placeholder*="ароль"]'],
        "submit": ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Войти")'],
        "logged_markers": ["выйти", "мой профиль", "мои объявления", "личный кабинет"],
        "page_param": "?page=",
        "chat_btn": ['button:has-text("Написать сообщение")', 'a:has-text("Написать")', '.v3-goods__actions button', '.v3-goods__actions a'],
        "input": ['textarea', 'input[type="text"][name="message"]'],
        "send": ['button:has-text("Отправить")', 'input[type="submit"]'],
        "sent_marker": ['text=Сообщение отправлено', '.success-message'],
        "inbox_url": "https://gde.ru/messages",
        "card_js": r"""
        () => {
          const out = [];
          const cards = document.querySelectorAll('.v3-goods__item, .v3-goods');
          for (const card of cards) {
            const a = card.querySelector('a[href*="/"]');
            if (!a) continue;
            const href = a.href.split('#')[0].split('?')[0];
            let listing_id = href.match(/\/[a-zA-Z0-9_]+$/)?.[0] || href.split('/').pop();
            if (!listing_id) continue;
            let uname = "", uavatar = "";
            const nameEl = card.querySelector('.v3-seller__name, .user-name');
            if (nameEl) uname = nameEl.textContent.trim();
            const img = card.querySelector('img');
            if (img) uavatar = img.src;
            let title = (a.getAttribute('title') || a.textContent || '').trim().replace(/\s+/g, ' ');
            out.push({ listing_id, target_user_id: uname || ('lst'+listing_id), title: title.slice(0,70), url: href, user_name: uname, user_avatar: uavatar });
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

def proxy_cfg(p):
    if not p: return None
    if "://" not in p: p = "http://" + p
    u = urlparse(p)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username: cfg["username"] = u.username; cfg["password"] = u.password or ""
    return cfg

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
        self.browser = await self._pw.chromium.launch(
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox", "--disable-dev-shm-usage"])
        kwargs = dict(user_agent=random.choice(UAS), viewport={"width": 1280, "height": 720}, locale="ru-RU", timezone_id="Europe/Moscow")
        pc = proxy_cfg(self.acc["proxy"])
        if pc: kwargs["proxy"] = pc
        if self.acc["state"]: kwargs["storage_state"] = json.loads(self.acc["state"])
        self.ctx = await self.browser.new_context(**kwargs)
        await self.ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        self.page = await self.ctx.new_page()
        return self

    async def __aexit__(self, *exc):
        try:
            if self.ctx: await self.ctx.close()
        finally:
            if self.browser: await self.browser.close()
            if self._pw: await self._pw.stop()

    async def is_logged(self):
        try:
            await self.page.goto(self.cfg["base"] + "/", wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(random.uniform(1, 2))
            html = (await self.page.content()).lower()
            return any(m in html for m in self.cfg["logged_markers"]) or "войти" not in html
        except Exception:
            return False

    async def login(self):
        await self.page.goto(self.cfg["login_url"], wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(random.uniform(2, 4))

        if self.acc["site"] == "leboard":
            try:
                await self.page.evaluate("""
                    const popup = document.querySelector('#landing-login-popup');
                    if (popup) {
                        popup.style.display = 'block';
                        popup.classList.remove('b-none');
                    }
                """)
                await asyncio.sleep(1)
            except Exception: pass

        login = await first_visible(self.page, self.cfg["login_fields"], 15000)
        if not login: raise RuntimeError("login: не нашёл поле почты")
        await login.click()
        await self.page.keyboard.type(self.acc["login"], delay=30)
        await asyncio.sleep(0.5)

        pwd = await first_visible(self.page, self.cfg["pass_fields"], 8000)
        if not pwd: raise RuntimeError("login: не нашёл поле пароля")
        await pwd.click()
        await self.page.keyboard.type(acc_password(self.acc), delay=30)
        
        btn = await first_visible(self.page, self.cfg["submit"], 5000)
        if btn: 
            await btn.click()
        else: 
            await self.page.keyboard.press("Enter")

        await asyncio.sleep(5) 
        
        if not await self.is_logged():
            await set_account(self.acc["id"], status="bad_pass")
            raise RuntimeError("bad_pass: не удалось войти (возможно, капча или неверный пароль)")
            
        await set_account(self.acc["id"], state=json.dumps(await self.ctx.storage_state()), status="ok")

    async def collect(self, url_or_path, max_pages=5):
        if not await self.is_logged():
            await self.login()
        
        base_url = url_or_path if url_or_path.startswith("http") else self.cfg["base"] + url_or_path
        rows, seen = [], set()
        
        if self.status_callback: await self.status_callback(f"🔍 Начинаю сбор: {base_url}\nСтраниц: {max_pages}")

        empty_pages = 0

        for page_num in range(1, max_pages + 1):
            url = base_url + (self.cfg["page_param"] + str(page_num) if page_num > 1 else "")
            if self.status_callback: await self.status_callback(f"📄 Страница {page_num}/{max_pages}: {url}\nСобрано: {len(rows)}")
            try:
                await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                if self.status_callback: await self.status_callback(f"❌ Ошибка загрузки: {e}")
                break
            
            try: await self.page.wait_for_selector('.card-post, article.card-post, .card-post-vip', timeout=15000)
            except Exception: pass
            
            await asyncio.sleep(random.uniform(2, 3))

            last_count = len(rows)
            stagnant_rounds = 0
            scroll_num = 0
            
            while True:
                scroll_num += 1
                await self.page.mouse.wheel(0, 3000)
                await asyncio.sleep(random.uniform(1.0, 1.5))
                
                new_items = 0
                for r in (await self.page.evaluate(self.cfg["card_js"]) or []):
                    if r["listing_id"] in seen: continue
                    seen.add(r["listing_id"])
                    rows.append(r)
                    new_items += 1
                
                if self.status_callback and scroll_num % 2 == 0:
                    await self.status_callback(f"📄 Стр. {page_num}/{max_pages}, прокрутка {scroll_num}: +{new_items}, всего {len(rows)}")
                
                if new_items == 0:
                    stagnant_rounds += 1
                    if stagnant_rounds >= 5: break
                else:
                    stagnant_rounds = 0
                
                if len(rows) > last_count:
                    last_count = len(rows)
                    stagnant_rounds = 0
            
            if len(rows) == last_count:
                empty_pages += 1
                if empty_pages >= 2:
                    if self.status_callback: await self.status_callback("⏹ 2 страницы подряд без новых целей — останавливаю сбор.")
                    break
            else:
                empty_pages = 0
                    
        if self.status_callback: await self.status_callback(f"✅ ИТОГО собрано: {len(rows)}")
        return rows

    async def send(self, target, text):
        p = await self.ctx.new_page()
        try:
            await p.goto(target["url"], wait_until="domcontentloaded", timeout=30000)
            await p.wait_for_timeout(3000)
            
            btn = None
            for sel in self.cfg["chat_btn"]:
                try:
                    loc = p.locator(sel).first
                    await loc.wait_for(state="visible", timeout=5000)
                    btn = loc
                    break
                except Exception: continue
                
            if not btn: return False
                
            await btn.click()
            await p.wait_for_timeout(2000)
            
            box = None
            for sel in self.cfg["input"]:
                try:
                    loc = p.locator(sel).first
                    await loc.wait_for(state="visible", timeout=5000)
                    box = loc
                    break
                except Exception: continue
                
            if not box: return False
                
            await box.click()
            await box.fill("")
            await p.keyboard.type(text, delay=20)
            await p.wait_for_timeout(1000)
            
            send_btn = None
            for sel in self.cfg["send"]:
                try:
                    loc = p.locator(sel).first
                    await loc.wait_for(state="visible", timeout=3000)
                    send_btn = loc
                    break
                except Exception: continue
                
            if send_btn:
                await send_btn.click()
            else:
                await p.keyboard.press("Enter")
                
            await p.wait_for_timeout(3000)
            
            try:
                input_val = await box.input_value()
                if not input_val or input_val.strip() == "":
                    return True
            except Exception: pass
                
            for s in self.cfg["sent_marker"]:
                if await p.locator(s).count() > 0: return True
                    
            return False
        except Exception:
            return False
        finally:
            await p.close()

def make_progress_bar(current, total, length=10):
    if total == 0: return "[░░░░░░░░░░]"
    filled = int(length * current / total)
    return f"[{'█' * filled}{'░' * (length - filled)}]"

async def account_loop(acc_id, stop, notify_chat_id):
    acc = await get_account(acc_id)
    site_name = SITE_TITLES.get(acc['site'], acc['site']) if acc else "?"
    
    status_msg = await bot.send_message(notify_chat_id, f"🤖 Акк #{acc_id} ({site_name}): инициализация...", parse_mode="HTML")
    recent_sends = []
    
    async def update_status(text, add_send=None):
        nonlocal recent_sends
        if add_send: recent_sends.append(add_send)
        
        log_text = "\n".join(recent_sends) if recent_sends else "Пока нет отправок."
        full_text = f"🤖 <b>Акк #{acc_id} ({site_name})</b>\n{text}\n\n<b>Отправки:</b>\n{log_text}"
        try:
            await bot.edit_message_text(chat_id=notify_chat_id, message_id=status_msg.message_id, text=full_text, parse_mode="HTML")
        except Exception: pass

    while not stop.is_set():
        acc = await get_account(acc_id)
        if acc is None: return
        try:
            if await today_count(acc_id) >= acc["daily_cap"]:
                await asyncio.sleep(300)
                continue

            async with SiteAdapter(acc, status_callback=update_status) as ad:
                if acc["status"] == "new" or not acc["state"] or not await ad.is_logged():
                    await update_status("🔄 Пытаюсь авторизоваться...")
                    try:
                        await asyncio.wait_for(ad.login(), timeout=120)
                        await update_status("✅ УСПЕШНО АВТОРИЗОВАЛСЯ! Начинаю рассылку...")
                    except asyncio.TimeoutError:
                        await update_status("❌ ТАЙМАУТ! Бот не смог зайти за 2 минуты.")
                        await asyncio.sleep(60)
                        continue
                    except Exception as e:
                        await update_status(f"❌ НЕ СМОГ ЗАЙТИ: {str(e)[:100]}")
                        await asyncio.sleep(300)
                        continue
                else:
                    await update_status("✅ Сессия активна. Начинаю рассылку...")

                acc = await get_account(acc_id)

                while not stop.is_set():
                    if await today_count(acc_id) >= acc["daily_cap"]: break
                    
                    stats = await get_stats()
                    total_new = stats['targets_new']
                    sent_today = await today_count(acc_id)
                    limit_today = acc['daily_cap']
                    
                    bar = make_progress_bar(sent_today, limit_today)
                    
                    t = await claim_next_target(acc["site"])
                    if t is None:
                        await update_status(f"⚠️ Цели закончились.\n{bar} (Отправлено: {sent_today}/{limit_today})")
                        await asyncio.sleep(60)
                        break
                    
                    text_msg, h = await make_message(t)
                    
                    status_text = f"📊 <b>Прогресс дня:</b> {bar} {sent_today}/{limit_today}\n📦 <b>Осталось целей:</b> {total_new}\n⏳ <b>Текущая цель:</b> {t['title'][:30]}..."
                    await update_status(status_text)
                    
                    try:
                        ok = await asyncio.wait_for(ad.send(t, text_msg), timeout=30)
                    except asyncio.TimeoutError:
                        ok = False
                        await update_status("❌ ТАЙМАУТ при отправке.")
                    
                    if ok:
                        await save_sent(t["id"], acc_id, text_msg, h)
                        await incr_today(acc_id)
                        uname = t['user_name'] if t['user_name'] else "Неизвестный"
                        g_icon = "👩" if t['gender'] == 'female' else "👨" if t['gender'] == 'male' else "👤"
                        title = (t['title'] or "")[:30] + "..."
                        
                        await update_status(f"✅ <b>Отправлено!</b> {g_icon} {uname}\nТовар: {title}", add_send=f"• {g_icon} {uname} — {title}")
                    else:
                        await mark_target(t["id"], "failed")
                        await update_status(f"⚠️ Не смог отправить (кнопка не найдена).")

                    min_d = int(await get_setting("min_delay", DEFAULT_MIN_DELAY))
                    max_d = int(await get_setting("max_delay", DEFAULT_MAX_DELAY))
                    await asyncio.sleep(random.uniform(min_d, max_d))
        except Exception as e:
            await update_status(f"💥 ОШИБКА: {str(e)[:100]}")
            await asyncio.sleep(60)

async def inbox_loop(acc_id, stop, notify_chat_id):
    acc = await get_account(acc_id)
    if not acc: return
    seen_hashes = set()
    while not stop.is_set():
        try:
            async with SiteAdapter(acc) as ad:
                if acc["status"] == "new" or not acc["state"] or not await ad.is_logged():
                    await ad.login()
                msgs = await ad.get_new_messages()
                for m in msgs:
                    msg_text = m.get("text", "").strip()
                    if not msg_text or len(msg_text) < 2: continue
                    h = hashlib.md5((msg_text + m.get("link", "")).encode()).hexdigest()
                    if h in seen_hashes: continue
                    seen_hashes.add(h)
                    sent_msg = await bot.send_message(
                        chat_id=notify_chat_id,
                        text=f"💬 <b>Новое сообщение</b> (Акк #{acc_id}):\n\n{msg_text}\n\n<i>Ответьте на это сообщение, чтобы написать пользователю.</i>")
                    async with aiosqlite.connect(DB_PATH) as c:
                        await c.execute("INSERT INTO chat_messages(account_id, user_id, tg_message_id, text, ts) VALUES(?,?,?,?,?)",
                                        (acc_id, m.get("link", "unknown"), sent_msg.message_id, msg_text, int(time.time())))
                        await c.commit()
        except Exception: pass
        await asyncio.sleep(120)

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
router = Router()
TASKS, STOPS = {}, {}
SITE_TITLES = {"leboard": "Leboard.ru", "gde": "Gde.ru"}

@router.message(F.reply_to_message)
async def handle_reply(m: Message):
    tg_msg_id = m.reply_to_message.message_id
    reply_text = m.text.strip()
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute("SELECT * FROM chat_messages WHERE tg_message_id=?", (tg_msg_id,))
        chat_msg = await cur.fetchone()
    if not chat_msg: return await m.answer("Это сообщение не связано с чатом.")
    acc = await get_account(chat_msg["account_id"])
    if not acc: return await m.answer("Аккаунт не найден.")
    await m.answer("Отправляю ответ...")
    try:
        async with SiteAdapter(acc) as ad:
            if not await ad.is_logged(): await ad.login()
            chat_url = chat_msg["user_id"]
            p = await ad.ctx.new_page()
            await p.goto(chat_url, wait_until="domcontentloaded")
            await asyncio.sleep(2)
            box = await first_visible(p, ad.cfg["input"], 5000)
            if box:
                await box.click()
                await p.keyboard.type(reply_text, delay=20)
                await asyncio.sleep(1)
                send_btn = await first_visible(p, ad.cfg["send"], 3000)
                if send_btn: await send_btn.click()
                else: await p.keyboard.press("Enter")
                await asyncio.sleep(2)
                await m.answer("✅ Ответ отправлен!")
            else:
                await m.answer("❌ Не нашел поле ввода в чате.")
            await p.close()
    except Exception as e:
        await m.answer(f"❌ Ошибка: {str(e)[:100]}")

def menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Аккаунт", callback_data="acc:add")
    kb.button(text="📋 Аккаунты", callback_data="acc:list")
    kb.button(text="🎯 Добавить цели", callback_data="tgt:add")
    kb.button(text="▶️ Старт (Все)", callback_data="run")
    kb.button(text="⏸ Стоп (Все)", callback_data="stop")
    kb.button(text="⚙️ Настройки", callback_data="settings")
    kb.button(text="📊 Статистика", callback_data="stats")
    kb.button(text="🔁 Повторить ошибки", callback_data="retry")
    kb.adjust(2)
    return kb.as_markup()

async def get_settings_menu():
    parse_filter = await get_setting("parse_filter", "new")
    parse_pages = await get_setting("parse_pages", "5")
    
    filter_text = {"new": "Только новые", "old": "Только старые", "all": "Все подряд"}[parse_filter]
    
    kb = InlineKeyboardBuilder()
    kb.button(text="Пауза (Мин)", callback_data="set_min")
    kb.button(text="Пауза (Макс)", callback_data="set_max")
    kb.button(text="Кому писать (Пол)", callback_data="set_gender")
    kb.button(text=f"Фильтр: {filter_text}", callback_data="set_filter")
    kb.button(text=f"Страниц: {parse_pages}", callback_data="set_pages")
    kb.button(text="🔙 Назад", callback_data="back_to_menu")
    kb.adjust(2, 1, 1)
    return kb.as_markup()

class SettingsStates(StatesGroup): min_delay = State(); max_delay = State()
class AddAcc(StatesGroup): site = State(); login = State(); password = State(); proxy = State()
class AddTgt(StatesGroup): site = State(); data = State()

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Бот готов к работе. Добавь аккаунт и цели.", reply_markup=menu())

@router.callback_query(F.data == "back_to_menu")
async def back_to_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Главное меню:", reply_markup=menu())

@router.callback_query(F.data == "settings")
async def settings_menu_handler(c: CallbackQuery):
    markup = await get_settings_menu()
    await c.message.edit_text("⚙️ Настройки:", reply_markup=markup)

@router.callback_query(F.data == "set_filter")
async def set_filter_handler(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="Новые", callback_data="parse_filter:new")
    kb.button(text="Старые", callback_data="parse_filter:old")
    kb.button(text="Все подряд", callback_data="parse_filter:all")
    kb.button(text="Назад", callback_data="settings")
    kb.adjust(1)
    await c.message.edit_text("Какой фильтр применять при парсинге?", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("parse_filter:"))
async def save_filter(c: CallbackQuery):
    await set_setting("parse_filter", c.data.split(":")[1])
    markup = await get_settings_menu()
    await c.message.edit_text("Сохранено.", reply_markup=markup)

@router.callback_query(F.data == "set_pages")
async def set_pages_handler(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    for p in [1, 2, 3, 5, 10, 20]:
        kb.button(text=str(p), callback_data=f"parse_pages:{p}")
    kb.button(text="Назад", callback_data="settings")
    kb.adjust(3, 3)
    await c.message.edit_text("Сколько страниц максимум парсить?", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("parse_pages:"))
async def save_pages(c: CallbackQuery):
    await set_setting("parse_pages", c.data.split(":")[1])
    markup = await get_settings_menu()
    await c.message.edit_text("Сохранено.", reply_markup=markup)

@router.callback_query(F.data == "set_gender")
async def set_gender_handler(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="Всем", callback_data="gender:any")
    kb.button(text="Только Ж", callback_data="gender:female")
    kb.button(text="Только М", callback_data="gender:male")
    kb.button(text="Назад", callback_data="settings")
    kb.adjust(1)
    await c.message.edit_text("Кому писать?", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("gender:"))
async def save_gender(c: CallbackQuery):
    await set_setting("gender_filter", c.data.split(":")[1])
    markup = await get_settings_menu()
    await c.message.edit_text("Сохранено.", reply_markup=markup)

@router.callback_query(F.data == "set_min")
async def set_min_handler(c: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.min_delay)
    await c.message.edit_text("Введите минимальную паузу (сек):")

@router.message(SettingsStates.min_delay)
async def process_min(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Только число.")
    await set_setting("min_delay", m.text)
    await state.clear()
    await m.answer("Сохранено.", reply_markup=menu())

@router.callback_query(F.data == "set_max")
async def set_max_handler(c: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.max_delay)
    await c.message.edit_text("Введите максимальную паузу (сек):")

@router.message(SettingsStates.max_delay)
async def process_max(m: Message, state: FSMContext):
    if not m.text.isdigit(): return await m.answer("Только число.")
    await set_setting("max_delay", m.text)
    await state.clear()
    await m.answer("Сохранено.", reply_markup=menu())

@router.callback_query(F.data == "acc:add")
async def acc_add(c: CallbackQuery, state: FSMContext):
    kb = InlineKeyboardBuilder()
    for s in SITES: kb.button(text=SITE_TITLES.get(s, s), callback_data=f"site:{s}")
    kb.adjust(1)
    await state.set_state(AddAcc.site)
    await c.message.edit_text("Выбери площадку:", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("site:"), AddAcc.site)
async def acc_site(c: CallbackQuery, state: FSMContext):
    await state.update_data(site=c.data.split(":")[1])
    await state.set_state(AddAcc.login)
    await c.message.edit_text("Логин (почта):")

@router.message(AddAcc.login)
async def acc_login(m: Message, state: FSMContext):
    await state.update_data(login=m.text.strip())
    await state.set_state(AddAcc.password)
    await m.answer("Пароль:")

@router.message(AddAcc.password)
async def acc_pass(m: Message, state: FSMContext):
    await state.update_data(password=m.text.strip())
    await state.set_state(AddAcc.proxy)
    await m.answer("Прокси (обязательно для Gde.ru, или /skip):")

@router.message(AddAcc.proxy)
async def acc_proxy(m: Message, state: FSMContext):
    d = await state.get_data()
    proxy = None if m.text.strip().lower() in ("/skip", "skip") else m.text.strip()
    acc_id = await add_account(m.from_user.id, d["site"], d["login"], d["password"], proxy)
    await state.clear()
    await m.answer(f"Аккаунт #{acc_id} добавлен.", reply_markup=menu())

@router.callback_query(F.data == "acc:list")
async def acc_list(c: CallbackQuery):
    rows = await accounts_of(c.from_user.id)
    if not rows: return await c.message.edit_text("Аккаунтов нет.", reply_markup=menu())
    kb = InlineKeyboardBuilder()
    for a in rows:
        kb.button(text=f"#{a['id']} {a['site']} ({a['status']})", callback_data=f"acc_info:{a['id']}")
    kb.button(text="🔙 Назад", callback_data="back_to_menu")
    kb.adjust(1)
    await c.message.edit_text("Выберите аккаунт:", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("acc_info:"))
async def acc_info(c: CallbackQuery):
    acc_id = int(c.data.split(":")[1])
    acc = await get_account(acc_id)
    if not acc: return await c.answer("Аккаунт не найден.")
    kb = InlineKeyboardBuilder()
    kb.button(text="🔍 Проверить", callback_data=f"acc_check:{acc_id}")
    kb.button(text="🗑 Удалить", callback_data=f"acc_del:{acc_id}")
    kb.button(text="🔙 Назад", callback_data="acc:list")
    kb.adjust(2)
    await c.message.edit_text(
        f"Аккаунт <b>#{acc['id']}</b>\nПлощадка: {SITE_TITLES.get(acc['site'])}\nЛогин: <code>{acc['login']}</code>\nСтатус: <b>{acc['status']}</b>\nПрокси: {acc['proxy'] or 'Нет'}",
        reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("acc_check:"))
async def acc_check(c: CallbackQuery):
    acc_id = int(c.data.split(":")[1])
    acc = await get_account(acc_id)
    if not acc: return await c.answer("Аккаунт не найден.")
    await c.message.edit_text("🔄 Проверяю авторизацию...")
    try:
        async with SiteAdapter(acc) as ad:
            await ad.login()
        await c.message.edit_text("✅ Авторизация успешна!", reply_markup=menu())
    except Exception as e:
        await c.message.edit_text(f"❌ Ошибка авторизации: {str(e)[:100]}", reply_markup=menu())

@router.callback_query(F.data.startswith("acc_del:"))
async def acc_del(c: CallbackQuery):
    acc_id = int(c.data.split(":")[1])
    await del_account(acc_id)
    await c.message.edit_text("🗑 Аккаунт удален.", reply_markup=menu())

@router.callback_query(F.data == "tgt:add")
async def tgt_add(c: CallbackQuery, state: FSMContext):
    kb = InlineKeyboardBuilder()
    for s in SITES: kb.button(text=SITE_TITLES.get(s, s), callback_data=f"tgt:{s}")
    kb.adjust(1)
    await state.set_state(AddTgt.site)
    await c.message.edit_text("Выбери площадку для сбора:", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("tgt:"), AddTgt.site)
async def tgt_site(c: CallbackQuery, state: FSMContext):
    await state.update_data(site=c.data.split(":")[1])
    await state.set_state(AddTgt.data)
    await c.message.edit_text("Пришли ссылку на категорию (например, https://leboard.ru/ru/elektronika):")

@router.message(AddTgt.data)
async def tgt_data(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    acc = next((a for a in await accounts_of(m.from_user.id) if a["site"] == d.get("site")), None)
    if not acc: return await m.answer("Сначала добавь аккаунт для этой площадки.", reply_markup=menu())
    
    status_msg = await m.answer("🔍 Начинаю сбор целей...")
    
    async def update_parse_status(text):
        try:
            await bot.edit_message_text(chat_id=m.chat.id, message_id=status_msg.message_id, text=text)
        except Exception: pass

    parse_filter = await get_setting("parse_filter", "new")
    max_pages = int(await get_setting("parse_pages", "5"))
    
    filter_params = {"new": "?t=0&s=1", "old": "?t=0&s=2", "all": ""}
    param = filter_params.get(parse_filter, "")

    total = 0
    try:
        async with SiteAdapter(acc, status_callback=update_parse_status) as ad:
            if not await ad.is_logged(): await ad.login()
            for line in m.text.splitlines():
                if line.strip():
                    url = line.strip() + param
                    rows = await ad.collect(url, max_pages=max_pages)
                    total += await add_targets(d["site"], rows)
    except Exception as e:
        return await status_msg.edit_text(f"❌ Ошибка: {str(e)[:100]}", reply_markup=menu())
    await status_msg.edit_text(f"✅ Добавлено новых целей: {total}", reply_markup=menu())

@router.callback_query(F.data == "run")
async def run(c: CallbackQuery):
    started = 0
    for a in await accounts_of(c.from_user.id):
        if f"send_{a['id']}" in TASKS and not TASKS[f"send_{a['id']}"].done(): continue
        stop = asyncio.Event()
        STOPS[a["id"]] = stop
        TASKS[f"send_{a['id']}"] = asyncio.create_task(account_loop(a["id"], stop, c.from_user.id))
        TASKS[f"inbox_{a['id']}"] = asyncio.create_task(inbox_loop(a["id"], stop, c.from_user.id))
        started += 1
    await c.message.edit_text(f"Запущено: {started} акк.", reply_markup=menu())

@router.callback_query(F.data == "stop")
async def stop(c: CallbackQuery):
    cnt = 0
    for ev in STOPS.values(): ev.set(); cnt += 1
    TASKS.clear(); STOPS.clear()
    await c.message.edit_text(f"Остановлено: {cnt}", reply_markup=menu())

@router.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    s = await get_stats()
    try:
        await c.message.edit_text(f"Аккаунтов: {s['accounts']}\nЦелей: {s['targets_new']}\nОтправлено: {s['targets_sent']}\nОшибок: {s['targets_failed']}\nВсего: {s['sent_total']}", reply_markup=menu())
    except Exception: pass

@router.callback_query(F.data == "retry")
async def retry(c: CallbackQuery):
    n = await requeue_failed()
    await c.message.edit_text(f"Возвращено: {n}", reply_markup=menu())

async def main():
    await db_init()
    logging.info("bot started")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try: asyncio.run(main())
    except (KeyboardInterrupt, SystemExit): raise
