import asyncio
import contextlib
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
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ---------------- настройки ----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
OWNER_TG = os.getenv("OWNER_TG", "").strip()
FERNET_KEY = os.getenv("FERNET_KEY", "")
DB_PATH = os.getenv("DB_PATH", "bot.sqlite3")
HEADLESS = os.getenv("HEADLESS", "1") == "1"
DAILY_CAP = int(os.getenv("DAILY_CAP", "20"))

# Задержки теперь можно менять в боте
DEFAULT_MIN_DELAY = 180  # 3 минуты
DEFAULT_MAX_DELAY = 360  # 6 минут

# Отключаем автостарт (теперь только по кнопке)
AUTOSTART = False 

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан (secret BOT_TOKEN)")
if not FERNET_KEY or len(FERNET_KEY) < 40:
    raise SystemExit("FERNET_KEY не задан/короткий")

fernet = Fernet(FERNET_KEY.encode())

# ---------------- база ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id INTEGER NOT NULL,
  site TEXT NOT NULL,
  login TEXT NOT NULL,
  pass_enc TEXT NOT NULL,
  proxy TEXT,
  state TEXT,
  status TEXT NOT NULL DEFAULT 'new',
  daily_cap INTEGER NOT NULL DEFAULT 20,
  cooldown_until INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  UNIQUE(site, login)
);
CREATE TABLE IF NOT EXISTS targets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  site TEXT NOT NULL,
  target_user_id TEXT NOT NULL,
  listing_id TEXT,
  title TEXT,
  url TEXT,
  status TEXT NOT NULL DEFAULT 'new',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  UNIQUE(site, target_user_id)
);
CREATE TABLE IF NOT EXISTS sent(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target_id INTEGER NOT NULL UNIQUE,
  account_id INTEGER NOT NULL,
  text TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  code TEXT,
  ts INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sent_hash ON sent(text_hash);
CREATE TABLE IF NOT EXISTS counters(
  account_id INTEGER NOT NULL,
  day TEXT NOT NULL,
  n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(account_id, day)
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""

async def db_init():
    async with aiosqlite.connect(DB_PATH) as c:
        await c.executescript(SCHEMA)
        await c.execute("UPDATE targets SET status='new' WHERE status='inflight'")
        # Инициализация задержек
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('min_delay', ?)", (str(DEFAULT_MIN_DELAY),))
        await c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES('max_delay', ?)", (str(DEFAULT_MAX_DELAY),))
        await c.commit()

async def get_setting(key, default):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return int(row[0]) if row else default

async def set_setting(key, value):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, str(value)))
        await c.commit()

async def add_account(owner_id, site, login, password, proxy=None):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute(
            "INSERT OR REPLACE INTO accounts(owner_id,site,login,pass_enc,proxy,daily_cap,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (owner_id, site, login, fernet.encrypt(password.encode()).decode(), proxy, DAILY_CAP, int(time.time())))
        await c.commit()
        return cur.lastrowid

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

async def all_accounts():
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute("SELECT * FROM accounts ORDER BY id")
        return await cur.fetchall()

def acc_password(acc) -> str:
    return fernet.decrypt(acc["pass_enc"].encode()).decode()

async def set_account(acc_id, **kw):
    cols = ", ".join(f"{k}=?" for k in kw)
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute(f"UPDATE accounts SET {cols} WHERE id=?", (*kw.values(), acc_id))
        await c.commit()

async def add_targets(site, rows):
    added = 0
    async with aiosqlite.connect(DB_PATH) as c:
        for r in rows:
            cur = await c.execute(
                "INSERT OR IGNORE INTO targets(site,target_user_id,listing_id,title,url,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (site, str(r["target_user_id"]), r.get("listing_id"), r.get("title"), r.get("url"), int(time.time())))
            added += cur.rowcount
        await c.commit()
    return added

async def claim_next_target(site):
    async with aiosqlite.connect(DB_PATH) as c:
        c.row_factory = aiosqlite.Row
        cur = await c.execute(
            "SELECT id FROM targets WHERE site=? AND status='new' AND attempts<3 ORDER BY id LIMIT 1", (site,))
        row = await cur.fetchone()
        if not row:
            return None
        cur = await c.execute(
            "UPDATE targets SET status='inflight', attempts=attempts+1 WHERE id=? AND status='new'", (row["id"],))
        await c.commit()
        if cur.rowcount != 1:
            return None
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

async def save_sent(target_id, account_id, text, text_hash, code):
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT INTO sent(target_id,account_id,text,text_hash,code,ts) VALUES(?,?,?,?,?,?)",
                        (target_id, account_id, text, text_hash, code, int(time.time())))
        await c.execute("UPDATE targets SET status='sent' WHERE id=?", (target_id,))
        await c.commit()

async def text_used(text_hash):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT 1 FROM sent WHERE text_hash=?", (text_hash,))
        return await cur.fetchone() is not None

async def incr_today(acc_id):
    day = time.strftime("%Y-%m-%d")
    async with aiosqlite.connect(DB_PATH) as c:
        await c.execute("INSERT INTO counters(account_id,day,n) VALUES(?,?,1)"
                        " ON CONFLICT(account_id,day) DO UPDATE SET n=n+1", (acc_id, day))
        await c.commit()
        cur = await c.execute("SELECT n FROM counters WHERE account_id=? AND day=?", (acc_id, day))
        return (await cur.fetchone())[0]

async def today_count(acc_id):
    async with aiosqlite.connect(DB_PATH) as c:
        cur = await c.execute("SELECT n FROM counters WHERE account_id=? AND day=?",
                              (acc_id, time.strftime("%Y-%m-%d")))
        r = await cur.fetchone()
        return r[0] if r else 0

async def get_stats():
    async with aiosqlite.connect(DB_PATH) as c:
        out = {}
        for name, sql in (
            ("accounts", "SELECT COUNT(*) FROM accounts"),
            ("targets_new", "SELECT COUNT(*) FROM targets WHERE status='new'"),
            ("targets_sent", "SELECT COUNT(*) FROM targets WHERE status='sent'"),
            ("targets_failed", "SELECT COUNT(*) FROM targets WHERE status='failed'"),
            ("sent_total", "SELECT COUNT(*) FROM sent"),
        ):
            cur = await c.execute(sql)
            out[name] = (await cur.fetchone())[0]
        return out

# ---------------- тексты (Живые и человечные) ----------------
SPIN = re.compile(r"\{([^{}]*)\}")
OPT = re.compile(r"\[([^\[\]]*)\]")

def _spintax(text):
    while True:
        m = SPIN.search(text)
        if not m:
            break
        text = text[:m.start()] + random.choice(m.group(1).split("|")) + text[m.end():]
    while True:
        m = OPT.search(text)
        if not m:
            break
        text = text[:m.start()] + random.choice(["", m.group(1)]) + text[m.end():]
    return text

# Убрали шаблонность, сделали похожим на живого покупателя
TEMPLATES = [
    "Здравствуйте! Подскажите, объявление «%TITLE%» ещё актуально?",
    "Добрый день! Увидел ваше объявление «%TITLE%». Ещё продаёте?",
    "Приветствую! По объявлению «%TITLE%» — вы продавец?",
    "Здравствуйте! Интересует «%TITLE%». Оно ещё есть в наличии?",
    "Добрый день! Пишу по объявлению «%TITLE%» — подскажете пару деталей?",
    "Здравствуйте! Ваше объявление «%TITLE%» смотрел. Ещё рассматриваете продажу?",
]
CTA = [
    "Если да, напишите мне в телеграм: %TG%",
    "Мне удобнее в тг: %TG% — напишите туда.",
    "Связь через телеграм: %TG%",
    "Дальше удобнее в телеграме — %TG%",
    "Напишите в тг, я там быстрее отвечу: %TG%",
]
TAILS = ["Спасибо!", "Буду ждать.", "Заранее спасибо.", "Ответьте, пожалуйста."]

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
        if not await text_used(h):
            return text, None, h # Код больше не генерируем
    text = render_message(title)
    return text, None, text_hash(text)

# ---------------- площадка ----------------
SITES = {
    "leboard": {
        "base": "https://leboard.ru",
        "login_url": "https://leboard.ru/auth/login",
        "login_fields": ['input[type="email"]', 'input[name="email"]'],
        "pass_fields": ['input[type="password"]', 'input[name="password"]'],
        "submit": ['button[type="submit"]', 'button:has-text("Войти")', 'input[type="submit"]'],
        "logged_markers": ["выйти", "мой профиль", "мои объявления"],
        "page_param": "?page=",
        "chat_btn": [
            'button.post-mobile__send-msg',
            'button:has-text("Написать сообщение")',
            'button:has-text("Отправить сообщение")'
        ],
        "input": ['#inputMessage', 'textarea.send-message-popup__field', 'textarea'],
        "send": ['#submitMessage', 'button:has-text("Отправить")'],
        "sent_marker": ['text=Сообщение отправлено', '.send-message-popup__success'],
    },
}

UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
]

CARD_JS = r"""
() => {
  const out = [];
  const links = Array.from(document.querySelectorAll('a[href*="/ru/"]'));
  for (const a of links) {
    const href = a.href.split('#')[0].split('?')[0];
    let path;
    try { path = new URL(href).pathname; } catch (e) { continue; }
    
    const m = path.match(/_(\d+)$/) || path.match(/-(\d+)$/);
    if (!m) continue;
    
    const listing_id = m[1];
    if (out.find(r => r.listing_id === listing_id)) continue;

    let uid = null;
    let box = a.closest('article') || a.closest('div');
    for (let i = 0; i < 8 && box && !uid; i++) {
      const u = box.querySelector('a[href*="/user/"]');
      if (u) {
        const mm = (u.getAttribute('href') || '').match(/\/user\/(\d+)/);
        if (mm) uid = mm[1];
      }
      box = box.parentElement;
    }

    let title = (a.getAttribute('title') || a.textContent || '').trim().replace(/\s+/g, ' ');
    if (!title) {
      const h3 = box ? box.querySelector('h3') : null;
      if (h3) title = h3.textContent.trim();
    }

    out.push({
      listing_id: listing_id,
      target_user_id: uid || ('lst' + listing_id),
      title: title.slice(0, 70),
      url: href
    });
  }
  return out;
}
"""

async def first_visible(page, selectors, timeout=8000):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            return loc
        except Exception:
            continue
    return None

def proxy_cfg(p):
    if not p:
        return None
    if "://" not in p:
        p = "http://" + p
    u = urlparse(p)
    cfg = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        cfg["username"] = u.username
        cfg["password"] = u.password or ""
    return cfg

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
        self.browser = await self._pw.chromium.launch(
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"])
        kwargs = dict(
            user_agent=random.choice(UAS),
            viewport={"width": random.choice([1366, 1440, 1536]),
                      "height": random.choice([768, 864, 900])},
            locale="ru-RU",
            timezone_id="Europe/Moscow")
        pc = proxy_cfg(self.acc["proxy"])
        if pc:
            kwargs["proxy"] = pc
        if self.acc["state"]:
            kwargs["storage_state"] = json.loads(self.acc["state"])
        self.ctx = await self.browser.new_context(**kwargs)
        await self.ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
        self.page = await self.ctx.new_page()
        return self

    async def __aexit__(self, *exc):
        try:
            if self.ctx:
                await self.ctx.close()
        finally:
            if self.browser:
                await self.browser.close()
            if self._pw:
                await self._pw.stop()

    async def is_logged(self):
        await self.page.goto(self.cfg["base"] + "/ru", wait_until="domcontentloaded")
        await asyncio.sleep(random.uniform(1.5, 3))
        html = (await self.page.content()).lower()
        if any(m in html for m in self.cfg["logged_markers"]):
            return True
        return "войти" not in html

    async def login(self):
        await self.page.goto(self.cfg["login_url"], wait_until="domcontentloaded")
        await asyncio.sleep(random.uniform(2, 4))
        login = await first_visible(self.page, self.cfg["login_fields"], 12000)
        if login is None:
            raise RuntimeError("login: не нашёл поле почты")
        await login.click()
        await self.page.keyboard.type(self.acc["login"], delay=random.randint(40, 120))
        await asyncio.sleep(random.uniform(0.5, 1.4))
        pwd = await first_visible(self.page, self.cfg["pass_fields"], 12000)
        if pwd is None:
            raise RuntimeError("login: не нашёл поле пароля")
        await pwd.click()
        await self.page.keyboard.type(acc_password(self.acc), delay=random.randint(40, 120))
        await asyncio.sleep(random.uniform(0.4, 1.2))
        btn = await first_visible(self.page, self.cfg["submit"], 8000)
        if btn:
            await btn.click()
        else:
            await self.page.keyboard.press("Enter")
        await asyncio.sleep(random.uniform(4, 7))
        if not await self.is_logged():
            html = (await self.page.content()).lower()
            status = "captcha" if "captcha" in html else "bad_pass"
            await set_account(self.acc["id"], status=status)
            raise RuntimeError(f"login: {status}")
        await set_account(self.acc["id"], state=json.dumps(await self.ctx.storage_state()), status="ok")

    async def collect(self, url_or_path, limit=100, pages=3):
        base_url = url_or_path if url_or_path.startswith("http") else self.cfg["base"] + url_or_path
        rows, seen = [], set()
        for page_num in range(1, max(pages, 1) + 1):
            url = base_url + (self.cfg["page_param"] + str(page_num) if page_num > 1 else "")
            await self.page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(random.uniform(2, 4))
            for _ in range(2):
                await self.page.mouse.wheel(0, 2000)
                await asyncio.sleep(random.uniform(0.6, 1.2))
            for r in (await self.page.evaluate(CARD_JS) or []):
                if r["listing_id"] in seen:
                    continue
                seen.add(r["listing_id"])
                rows.append(r)
            if len(rows) >= limit:
                break
            await asyncio.sleep(random.uniform(1.5, 3))
        return rows[:limit]

    async def send(self, target, text):
        p = await self.ctx.new_page()
        try:
            await p.goto(target["url"], wait_until="domcontentloaded")
            await asyncio.sleep(random.uniform(2.0, 4.0))
            
            btn = await first_visible(p, self.cfg["chat_btn"], 10000)
            if btn is None:
                return False
                
            await btn.click()
            await asyncio.sleep(random.uniform(1.5, 3.0))
            
            box = await first_visible(p, self.cfg["input"], 10000)
            if box is None:
                return False
                
            await box.click()
            await p.keyboard.type(text, delay=random.randint(20, 60))
            await asyncio.sleep(random.uniform(1.0, 2.0))
            
            send_btn = await first_visible(p, self.cfg["send"], 5000)
            if send_btn:
                is_disabled = await send_btn.is_disabled()
                if is_disabled:
                    await p.keyboard.press("Space")
                    await asyncio.sleep(0.5)
                await send_btn.click()
            else:
                await p.keyboard.press("Enter")
                
            await asyncio.sleep(random.uniform(2.0, 4.0))
            
            for s in self.cfg["sent_marker"]:
                if await p.locator(s).count() > 0:
                    return True
                    
            return False
        except Exception as e:
            print(f"Ошибка в send: {e}")
            return False
        finally:
            await p.close()

# ---------------- воркер ----------------
async def account_loop(acc_id, stop, notify=None):
    async def log(text):
        if notify:
            await notify(f"🤖 Акк #{acc_id}: {text}")

    while not stop.is_set():
        acc = await get_account(acc_id)
        if acc is None:
            return
        try:
            if await today_count(acc_id) >= acc["daily_cap"]:
                await asyncio.sleep(600)
                continue

            await log("Запускаю браузер и захожу на сайт...")
            async with SiteAdapter(acc) as ad:
                if acc["status"] == "new" or not acc["state"]:
                    await log("Авторизуюсь...")
                    await ad.login()
                elif not await ad.is_logged():
                    await log("Сессия слетела, авторизуюсь заново...")
                    await ad.login()
                else:
                    await log("Сессия активна, захожу в кабинет...")
                
                acc = await get_account(acc_id)

                while not stop.is_set():
                    if await today_count(acc_id) >= acc["daily_cap"]:
                        await log("Достигнут дневной лимит, отдыхаю.")
                        break
                    
                    acc = await get_account(acc_id)
                    if time.time() < acc["cooldown_until"]:
                        await asyncio.sleep(30)
                        continue

                    t = await claim_next_target(acc["site"])
                    if t is None:
                        await log("Цели закончились. Жду новых.")
                        await asyncio.sleep(60)
                        continue

                    await log(f"Взял цель: {(t['title'] or '')[:30]}...\nГенерирую текст и ищу чат...")
                    text, code, h = await make_message(t)
                    
                    try:
                        ok = await ad.send(t, text)
                    except Exception as e:
                        ok = False
                        await log(f"❌ ОШИБКА при отправке: {str(e)[:200]}")
                    
                    if ok:
                        await save_sent(t["id"], acc_id, text, h, code)
                        n = await incr_today(acc_id)
                        await log(f"✅ УСПЕХ! Сообщение отправлено.\nТовар: {t['title'][:30]}\nСегодня: {n}/{acc['daily_cap']}")
                    else:
                        await mark_target(t["id"], "failed")
                        await log(f"⚠️ Не удалось отправить.")
                    
                    # Получаем задержки из настроек
                    min_d = await get_setting("min_delay", DEFAULT_MIN_DELAY)
                    max_d = await get_setting("max_delay", DEFAULT_MAX_DELAY)
                    delay = random.uniform(min_d, max_d)
                    
                    await log(f"Пауза {int(delay)} сек. перед следующим...")
                    await asyncio.sleep(delay)
                    
        except Exception as e:
            msg = str(e)
            await log(f"💥 КРИТИЧЕСКАЯ ОШИБКА: {msg[:200]}")
            if "captcha" in msg:
                await set_account(acc_id, status="captcha", cooldown_until=int(time.time()) + 3600)
                await asyncio.sleep(3600)
            elif "bad_pass" in msg:
                await set_account(acc_id, status="bad_pass")
                return
            else:
                await asyncio.sleep(120)

# ---------------- телеграм ----------------
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
router = Router()
TASKS = {}
STOPS = {}
SITE_TITLES = {"leboard": "Leboard.ru"}

async def resolve_owner_tg(user_id=0):
    global OWNER_TG
    if OWNER_TG:
        return OWNER_TG
    for uid in ([user_id] if user_id else list(ADMIN_IDS)):
        try:
            chat = await bot.get_chat(uid)
            if getattr(chat, "username", None):
                OWNER_TG = "@" + chat.username
                return OWNER_TG
        except Exception:
            continue
    return OWNER_TG

def menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Аккаунт", callback_data="acc:add")
    kb.button(text="📋 Аккаунты", callback_data="acc:list")
    kb.button(text="🎯 Добавить цели", callback_data="tgt:add")
    kb.button(text="▶️ Старт", callback_data="run")
    kb.button(text="⏸ Стоп", callback_data="stop")
    kb.button(text="⚙️ Настройки", callback_data="settings")
    kb.button(text="📊 Статистика", callback_data="stats")
    kb.button(text="🔁 Повторить ошибки", callback_data="retry")
    kb.adjust(2)
    return kb.as_markup()

def settings_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="Изменить паузу (Мин)", callback_data="set_min")
    kb.button(text="Изменить паузу (Макс)", callback_data="set_max")
    kb.button(text="🔙 Назад", callback_data="back_to_menu")
    kb.adjust(1)
    return kb.as_markup()

def notify_for(user_id):
    async def notify(text):
        with contextlib.suppress(Exception):
            await bot.send_message(user_id, text)
    return notify

class AddAcc(StatesGroup):
    site = State()
    login = State()
    password = State()
    proxy = State()

class AddTgt(StatesGroup):
    site = State()
    data = State()

class SettingsStates(StatesGroup):
    min_delay = State()
    max_delay = State()

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    tg = await resolve_owner_tg(m.from_user.id)
    await m.answer(
        "Рассылка по объявлениям Leboard.\n\n"
        "1) ➕ Аккаунт — почта и пароль от аккаунта площадки\n"
        "2) 🎯 Добавить цели — ссылка на категорию/город\n"
        "3) ⚙️ Настройки — изменить паузы между сообщениями\n"
        "4) ▶️ Старт\n\n"
        f"В текстах будет: <b>{tg or 'не задано'}</b>\n"
        "Бот больше не пишет коды, тексты живые.",
        reply_markup=menu())

@router.callback_query(F.data == "back_to_menu")
async def back_to_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Главное меню:", reply_markup=menu())

@router.callback_query(F.data == "settings")
async def settings_menu_handler(c: CallbackQuery):
    min_d = await get_setting("min_delay", DEFAULT_MIN_DELAY)
    max_d = await get_setting("max_delay", DEFAULT_MAX_DELAY)
    await c.message.edit_text(
        f"⚙️ <b>Настройки задержек</b>\n\n"
        f"Текущая мин. пауза: <b>{min_d} сек</b>\n"
        f"Текущая макс. пауза: <b>{max_d} сек</b>\n\n"
        f"Внимание: чтобы бот не улетел в бан, ставьте паузу не менее 120 секунд.",
        reply_markup=settings_menu())

@router.callback_query(F.data == "set_min")
async def set_min_handler(c: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.min_delay)
    await c.message.edit_text("Введите минимальную паузу в секундах (например, 120):")

@router.message(SettingsStates.min_delay)
async def process_min_delay(m: Message, state: FSMContext):
    if not m.text.isdigit():
        await m.answer("Пожалуйста, введите число.")
        return
    await set_setting("min_delay", m.text)
    await state.clear()
    await m.answer(f"Мин. пауза установлена: {m.text} сек.", reply_markup=menu())

@router.callback_query(F.data == "set_max")
async def set_max_handler(c: CallbackQuery, state: FSMContext):
    await state.set_state(SettingsStates.max_delay)
    await c.message.edit_text("Введите максимальную паузу в секундах (например, 300):")

@router.message(SettingsStates.max_delay)
async def process_max_delay(m: Message, state: FSMContext):
    if not m.text.isdigit():
        await m.answer("Пожалуйста, введите число.")
        return
    await set_setting("max_delay", m.text)
    await state.clear()
    await m.answer(f"Макс. пауза установлена: {m.text} сек.", reply_markup=menu())

@router.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=menu())

@router.callback_query(F.data == "acc:add")
async def acc_add(c: CallbackQuery, state: FSMContext):
    kb = InlineKeyboardBuilder()
    for s in SITES:
        kb.button(text=SITE_TITLES.get(s, s), callback_data=f"site:{s}")
    kb.adjust(1)
    await state.set_state(AddAcc.site)
    await c.message.edit_text("Площадка:", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("site:"), AddAcc.site)
async def acc_site(c: CallbackQuery, state: FSMContext):
    await state.update_data(site=c.data.split(":")[1])
    await state.set_state(AddAcc.login)
    await c.message.edit_text("Логин (почта от аккаунта Leboard):")

@router.message(AddAcc.login)
async def acc_login(m: Message, state: FSMContext):
    await state.update_data(login=m.text.strip())
    await state.set_state(AddAcc.password)
    await m.answer("Пароль (сообщение удалю из чата):")
    with contextlib.suppress(Exception):
        await m.delete()

@router.message(AddAcc.password)
async def acc_pass(m: Message, state: FSMContext):
    with contextlib.suppress(Exception):
        await m.delete()
    await state.update_data(password=m.text.strip())
    await state.set_state(AddAcc.proxy)
    await m.answer("Прокси вида http://user:pass@host:port или /skip")

@router.message(AddAcc.proxy)
async def acc_proxy(m: Message, state: FSMContext):
    d = await state.get_data()
    proxy = None if m.text.strip().lower() in ("/skip", "skip", "-") else m.text.strip()
    if not d.get("login") or not d.get("site"):
        await state.clear()
        await m.answer("Сессия сбилась, начни заново: /start")
        return
    acc_id = await add_account(m.from_user.id, d["site"], d["login"], d["password"], proxy)
    await state.clear()
    await m.answer(f"Аккаунт #{acc_id} добавлен. Жми ▶️ Старт.", reply_markup=menu())

@router.callback_query(F.data == "acc:list")
async def acc_list(c: CallbackQuery):
    rows = await accounts_of(c.from_user.id)
    if not rows:
        await c.message.edit_text("Аккаунтов нет.", reply_markup=menu())
        return
    out = []
    for a in rows:
        n = await today_count(a["id"])
        flags = []
        if a["proxy"]:
            flags.append("proxy")
        if a["id"] in TASKS and not TASKS[a["id"]].done():
            flags.append("работает")
        out.append(f"#{a['id']} · {SITE_TITLES.get(a['site'], a['site'])} · {a['login']}\n"
                   f"   {a['status']} · сегодня {n}/{a['daily_cap']}"
                   + (" · " + ", ".join(flags) if flags else ""))
    await c.message.edit_text("\n".join(out), reply_markup=menu())

@router.callback_query(F.data == "tgt:add")
async def tgt_add(c: CallbackQuery, state: FSMContext):
    kb = InlineKeyboardBuilder()
    for s in SITES:
        kb.button(text=SITE_TITLES.get(s, s), callback_data=f"tgt:{s}")
    kb.adjust(1)
    await state.set_state(AddTgt.site)
    await c.message.edit_text("Площадка для сбора:", reply_markup=kb.as_markup())

@router.callback_query(F.data.startswith("tgt:"), AddTgt.site)
async def tgt_site(c: CallbackQuery, state: FSMContext):
    await state.update_data(site=c.data.split(":")[1])
    await state.set_state(AddTgt.data)
    await c.message.edit_text(
        "Пришли ссылку на категорию/город, например:\n"
        "https://leboard.ru/ru/moskva/elektronika\n\n"
        "Можно несколько ссылок в столбик.")

@router.message(AddTgt.data)
async def tgt_data(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    accs = await accounts_of(m.from_user.id)
    acc = next((a for a in accs if a["site"] == d.get("site")), None)
    if not acc:
        await m.answer("Сначала добавь аккаунт этой площадки.", reply_markup=menu())
        return
    await m.answer("Собираю объявления, до пары минут…")
    total = 0
    try:
        async with SiteAdapter(acc) as ad:
            if acc["status"] == "new" or not acc["state"]:
                await ad.login()
            for line in m.text.splitlines():
                line = line.strip()
                if not line:
                    continue
                total += await add_targets(d["site"], await ad.collect(line))
    except Exception as e:
        await m.answer(f"Ошибка сбора: {str(e)[:200]}", reply_markup=menu())
        return
    await m.answer(f"Добавлено новых целей: {total}", reply_markup=menu())

@router.callback_query(F.data == "run")
async def run(c: CallbackQuery):
    started = 0
    for a in await accounts_of(c.from_user.id):
        if a["id"] in TASKS and not TASKS[a["id"]].done():
            continue
        stop = asyncio.Event()
        STOPS[a["id"]] = stop
        TASKS[a["id"]] = asyncio.create_task(account_loop(a["id"], stop, notify_for(c.from_user.id)))
        started += 1
    await c.message.edit_text(f"Запущено аккаунтов: {started}", reply_markup=menu())

@router.callback_query(F.data == "stop")
async def stop(c: CallbackQuery):
    cnt = 0
    for ev in STOPS.values():
        ev.set()
        cnt += 1
    TASKS.clear()
    STOPS.clear()
    await c.message.edit_text(f"Остановлено: {cnt}", reply_markup=menu())

@router.callback_query(F.data == "stats")
async def stats(c: CallbackQuery):
    s = await get_stats()
    try:
        await c.message.edit_text(
            f"Аккаунтов: {s['accounts']}\n"
            f"Новых целей: {s['targets_new']}\n"
            f"Отправлено: {s['targets_sent']}\n"
            f"Ошибок: {s['targets_failed']}\n"
            f"Всего сообщений: {s['sent_total']}",
            reply_markup=menu())
    except Exception:
        pass

@router.callback_query(F.data == "retry")
async def retry(c: CallbackQuery):
    n = await requeue_failed()
    await c.message.edit_text(f"Возвращено в очередь: {n}", reply_markup=menu())

async def autostart():
    # Автостарт отключен, функция пустая
    pass

async def main():
    await db_init()
    await resolve_owner_tg()
    await autostart()
    logging.info("bot started, OWNER_TG=%s, AUTOSTART=False", OWNER_TG or "(пусто)")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
