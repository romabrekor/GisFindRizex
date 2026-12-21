"""
Бот: ищет компании БЕЗ сайта в 2ГИС (через Playwright, без API-ключа),
fallback на OSM. Пишет первое сообщение лиду через ИИ. Статусы в SQLite.

Установка:
    pip install python-telegram-bot httpx playwright
    playwright install chromium

Переменные окружения:
    BOT_TOKEN          — обязательно
    ALLOWED_ID         — обязательно (твой Telegram ID)
    WEBHOOK_URL        — для webhook-режима (например https://myapp.onrender.com)
    PORT               — порт для webhook (по умолчанию 8080)
    SOURCE             — "2gis" (по умолчанию) или "osm"
    OPENROUTER_KEY     — ключ OpenRouter (рекомендуется)
    OPENROUTER_MODEL   — по умолчанию "deepseek/deepseek-chat"
    ANTHROPIC_KEY      — альтернатива OpenRouter
    MODEL              — по умолчанию "claude-3-5-haiku-20241022"
    MAX_LEADS          — по умолчанию 30
    DB_PATH            — по умолчанию leads.db
"""

import asyncio
import csv
import html
import io
import os
import re
import sqlite3
import time
from urllib.parse import quote

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler,
    ContextTypes, MessageHandler, filters,
)

# ---------- конфиг ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
ALLOWED_ID = os.environ["ALLOWED_ID"]
SOURCE = os.getenv("SOURCE", "2gis")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
OPENROUTER_KEY = os.getenv("OPENROUTER_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-chat")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_KEY")
MODEL = os.getenv("MODEL", "claude-3-5-haiku-20241022")
MAX_LEADS = int(os.getenv("MAX_LEADS", "30"))
DB_PATH = os.getenv("DB_PATH", "leads.db")

DEFAULT_OFFER = "Делаю сайты для малого бизнеса под ключ: быстро, с заявками прямо в мессенджер."

STATUS_NAMES = {
    "new": "🆕 Новый",
    "written": "✅ Написал",
    "replied": "💬 Ответил",
    "sold": "💰 Купил",
    "skip": "🚫 Не то",
}

SYSTEM_PROMPT = """Ты пишешь ПЕРВОЕ сообщение владельцу малого бизнеса в WhatsApp/Telegram от фрилансера, который делает сайты.
Правила:
- по-русски, 3-4 коротких предложения, живым человеческим тоном, на «вы»;
- скажи, что нашёл компанию на картах и заметил, что у неё нет сайта;
- одна конкретная польза для ЭТОЙ ниши;
- в конце лёгкий вопрос-приглашение, без давления;
- не выдумывай фактов о компании;
- без плейсхолдеров вроде [Имя], без спама смайликами, без хэштегов;
- не используй «уникальное предложение», «скидка», «акция».
Верни ТОЛЬКО текст сообщения, без пояснений и кавычек."""

# ---------- база ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, source_id TEXT, name TEXT, address TEXT, phone TEXT,
    socials TEXT, niche TEXT, status TEXT DEFAULT 'new', updated INTEGER,
    UNIQUE(user_id, source_id)
);
CREATE TABLE IF NOT EXISTS settings(user_id INTEGER PRIMARY KEY, offer TEXT);
""")
db.commit()


def get_offer(uid: int) -> str:
    r = db.execute("SELECT offer FROM settings WHERE user_id=?", (uid,)).fetchone()
    return r["offer"] if r else DEFAULT_OFFER


def set_offer(uid: int, text: str):
    db.execute("INSERT OR REPLACE INTO settings(user_id, offer) VALUES(?,?)", (uid, text))
    db.commit()


def contacted_ids(uid: int) -> set:
    rows = db.execute("SELECT source_id FROM leads WHERE user_id=? AND status!='new'", (uid,))
    return {r["source_id"] for r in rows}


def save_leads(uid: int, niche: str, leads: list[dict]) -> list[sqlite3.Row]:
    out = []
    for l in leads:
        db.execute(
            "INSERT OR IGNORE INTO leads(user_id,source_id,name,address,phone,socials,niche,updated) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (uid, l["source_id"], l["name"], l["address"], l["phone"], l["socials"], niche, int(time.time())),
        )
        out.append(db.execute(
            "SELECT * FROM leads WHERE user_id=? AND source_id=?", (uid, l["source_id"])
        ).fetchone())
    db.commit()
    return out


def set_status(uid: int, rid: int, status: str):
    db.execute("UPDATE leads SET status=?, updated=? WHERE id=? AND user_id=?",
               (status, int(time.time()), rid, uid))
    db.commit()


# ---------- утилиты ----------
def normalize_phone(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 11 and d.startswith("8"):
        d = "7" + d[1:]
    elif len(d) == 10:
        d = "7" + d
    if len(d) != 11 or not d.startswith("7"):
        return ""
    return f"+{d}"


def wa_link(phone: str, text: str = "") -> str:
    d = re.sub(r"\D", "", phone or "")
    if not d:
        return ""
    return f"https://wa.me/{d}" + (f"?text={quote(text)}" if text else "")


def split_query(text: str) -> tuple[str, str]:
    t = text.strip()
    if "," in t:
        niche, city = t.rsplit(",", 1)
        return niche.strip(), city.strip()
    parts = t.split()
    if len(parts) < 2:
        return t, ""
    return " ".join(parts[:-1]), parts[-1]


# ---------- 2ГИС через Playwright (без API-ключа) ----------
DGIS_SEARCH_URL = "https://2gis.ru/search/{query}"


async def search_2gis_playwright(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    """
    Ищем в 2ГИС через браузер. Перехватываем XHR-ответы catalog.api.2gis.ru,
    из которых достаём карточки с контактами.
    """
    from playwright.async_api import async_playwright

    niche, city = split_query(query)
    if not city:
        raise RuntimeError("Напиши нишу и город, например: «стоматология Казань».")

    leads, seen, hidden = [], set(), 0
    stats = {"seen": 0, "with_site": 0, "no_phone": 0, "source": "2gis"}

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            locale="ru-RU",
            user_agent=("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"),
            viewport={"width": 390, "height": 844},
        )
        page = await context.new_page()

        captured: list[dict] = []

        async def on_response(resp):
            url = resp.url
            if "catalog.api.2gis" in url and ("items" in url or "search" in url):
                try:
                    data = await resp.json()
                except Exception:
                    return
                if isinstance(data, dict):
                    captured.append(data)

        page.on("response", on_response)

        # город + ниша в поиске 2ГИС
        url = "https://2gis.ru/search/" + quote(f"{niche} {city}")
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(4000)

        # скроллим, чтобы подгрузить карточки
        for _ in range(5):
            await page.mouse.wheel(0, 2000)
            await page.wait_for_timeout(1500)

        # если XHR не поймали — fallback: парсим DOM карточек
        dom_items = []
        if not captured:
            cards = await page.query_selector_all('[class*="card"], [data-company-id]')
            for card in cards[:MAX_LEADS * 2]:
                try:
                    txt = await card.inner_text()
                except Exception:
                    continue
                name_el = await card.query_selector("h3, [class*='name']")
                name = (await name_el.inner_text()).strip() if name_el else ""
                phone_match = re.search(r"\+7[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}", txt)
                phone = phone_match.group(0) if phone_match else ""
                if name and phone:
                    dom_items.append({"name": name, "phone": phone, "address": "", "id": name + phone})

        # из XHR-ответов вытаскиваем items
        api_items = []
        for data in captured:
            for it in (data.get("result") or {}).get("items") or []:
                api_items.append(it)
            for it in data.get("items") or []:
                api_items.append(it)

        for it in api_items:
            sid = str(it.get("id") or "")
            name = it.get("name") or ""
            if not sid or not name or sid in seen:
                continue
            seen.add(sid)
            stats["seen"] += 1

            phones, has_site, socials = [], False, []
            for grp in it.get("contact_groups") or []:
                for c in grp.get("contacts") or []:
                    t = c.get("type")
                    v = c.get("value") or c.get("text") or ""
                    if t == "phone":
                        phones.append(v)
                    elif t == "website":
                        has_site = True
                    elif t in ("whatsapp", "telegram", "vkontakte", "instagram"):
                        socials.append(t)

            if has_site:
                stats["with_site"] += 1
                continue
            if not phones:
                stats["no_phone"] += 1
                continue
            if sid in exclude:
                hidden += 1
                continue

            norm = normalize_phone(phones[0])
            if not norm:
                stats["no_phone"] += 1
                continue

            addr = it.get("address_name") or ""
            if isinstance(addr, dict):
                addr = addr.get("name", "")

            leads.append({
                "source_id": f"2gis:{sid}",
                "name": name,
                "address": addr,
                "phone": norm,
                "socials": ", ".join(sorted(set(socials))),
            })
            if len(leads) >= MAX_LEADS:
                break

        # если API-ответов не было — берём DOM-карточки
        if not leads and dom_items:
            for it in dom_items:
                norm = normalize_phone(it["phone"])
                if not norm:
                    continue
                sid = f"2gis:dom:{it['id']}"
                if sid in exclude:
                    hidden += 1
                    continue
                leads.append({
                    "source_id": sid,
                    "name": it["name"],
                    "address": it.get("address", ""),
                    "phone": norm,
                    "socials": "",
                })
                if len(leads) >= MAX_LEADS:
                    break

        await browser.close()

    return leads, hidden, stats


# ---------- OSM fallback ----------
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
OSM_HEADERS = {"User-Agent": "leadbot/1.0 (personal telegram bot)"}


async def geocode(client: httpx.AsyncClient, city: str):
    r = await client.get(NOMINATIM, params={
        "q": city, "format": "json", "limit": 1, "accept-language": "ru"
    }, headers=OSM_HEADERS)
    res = r.json()
    return res[0] if res else None


async def search_osm(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    niche, city = split_query(query)
    if not city:
        raise RuntimeError("Напиши нишу и город, например: «стоматология Казань».")
    async with httpx.AsyncClient(timeout=60) as client:
        geo = await geocode(client, city)
        if not geo:
            raise RuntimeError(f"Не нашёл город «{city}».")
        lat, lon = float(geo["lat"]), float(geo["lon"])
        bbox = f"{lat - 0.12},{lon - 0.2},{lat + 0.12},{lon + 0.2}"
        q = f'[out:json][timeout:60];nwr["name"~"{niche}",i]["phone"]({bbox});out center tags 300;'
        r = await client.post(OVERPASS_URLS[0], data={"data": q}, headers=OSM_HEADERS, timeout=90)
        elements = r.json().get("elements", [])

    leads, seen, hidden = [], set(), 0
    for el in elements:
        tags = el.get("tags") or {}
        name = tags.get("name")
        if not name:
            continue
        sid = f"osm:{el['type']}/{el['id']}"
        if sid in seen:
            continue
        seen.add(sid)
        if tags.get("website") or tags.get("contact:website"):
            continue
        phone = normalize_phone(tags.get("phone") or tags.get("contact:phone") or "")
        if not phone:
            continue
        if sid in exclude:
            hidden += 1
            continue
        street = f"{tags.get('addr:street', '')} {tags.get('addr:housenumber', '')}".strip()
        leads.append({
            "source_id": sid,
            "name": name,
            "address": ", ".join(x for x in (city, street) if x),
            "phone": phone,
            "socials": "",
        })
        if len(leads) >= MAX_LEADS:
            break
    return leads, hidden, {"seen": len(elements), "source": "osm"}


async def search(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    if SOURCE == "2gis":
        try:
            return await search_2gis_playwright(query, exclude)
        except Exception:
            # fallback на OSM, если 2ГИС не дал ничего
            return await search_osm(query, exclude)
    return await search_osm(query, exclude)


# ---------- ИИ ----------
async def gen_message(lead, niche: str, offer: str) -> str:
    user_text = (
        f"Компания: {lead['name']}\n"
        f"Ниша: {niche}\n"
        f"Адрес: {lead['address']}\n"
        f"Соцсети: {lead['socials'] or 'нет'}\n"
        f"Предложение: {offer}"
    )
    if OPENROUTER_KEY:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {OPENROUTER_KEY}",
                         "Content-Type": "application/json"},
                json={
                    "model": OPENROUTER_MODEL,
                    "max_tokens": 400,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_text},
                    ],
                },
            )
        data = r.json()
        if "choices" not in data:
            raise RuntimeError((data.get("error") or {}).get("message", "ошибка OpenRouter"))
        return data["choices"][0]["message"]["content"].strip()

    if ANTHROPIC_KEY:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_KEY,
                         "anthropic-version": "2023-06-01",
                         "Content-Type": "application/json"},
                json={
                    "model": MODEL,
                    "max_tokens": 400,
                    "system": SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": user_text}],
                },
            )
        data = r.json()
        if "content" not in data:
            raise RuntimeError((data.get("error") or {}).get("message", "ошибка Anthropic"))
        return "".join(b.get("text", "") for b in data["content"]).strip()

    raise RuntimeError("Нет ключа ИИ: задай OPENROUTER_KEY или ANTHROPIC_KEY.")


# ---------- интерфейс ----------
def to_csv(rows) -> io.BytesIO:
    fields = ["name", "address", "phone", "socials"]
    s = io.StringIO()
    w = csv.writer(s)
    w.writerow(fields)
    for r in rows:
        w.writerow([r[k] for k in fields])
    b = io.BytesIO(("\ufeff" + s.getvalue()).encode("utf-8"))
    b.name = "leads.csv"
    return b


def msg_keyboard(rows) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"✉️ {n}", callback_data=f"msg:{r['id']}") for n, r in rows]
    return InlineKeyboardMarkup([btns[k:k + 5] for k in range(0, len(btns), 5)])


def action_kb(rid: int, wa_url: str | None = None, current: str = "new") -> InlineKeyboardMarkup:
    def b(label, st):
        return InlineKeyboardButton(("✔ " if current == st else "") + label, callback_data=f"st:{rid}:{st}")
    rows = []
    if wa_url:
        rows.append([InlineKeyboardButton("📲 Открыть в WhatsApp с текстом", url=wa_url)])
    rows.append([InlineKeyboardButton("🔄 Другой вариант", callback_data=f"msg:{rid}")])
    rows.append([b("✅ Написал", "written"), b("💬 Ответил", "replied")])
    rows.append([b("💰 Купил", "sold"), b("🚫 Не то", "skip")])
    return InlineKeyboardMarkup(rows)


def allowed(update: Update) -> bool:
    return str(update.effective_user.id) == ALLOWED_ID


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "Привет! Напиши нишу и город, например:\n\n"
        "стоматология Казань\nавтосервис Новосибирск\n\n"
        "Ищу компании без сайта в 2ГИС. Жми ✉️ — ИИ напишет сообщение.\n\n"
        "/offer — что ты продаёшь\n/stats — воронка\n/waiting — написал, не ответили\n"
        "/hot — ответили\n/backup — скачать базу"
    )


async def offer_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    text = " ".join(ctx.args).strip() if ctx.args else ""
    if text:
        set_offer(uid, text[:500])
        await update.message.reply_text("✅ Сохранено.")
    else:
        await update.message.reply_text(f"Сейчас: {get_offer(uid)}\n\n/offer Новый текст")


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    d = {r["status"]: r["c"] for r in db.execute(
        "SELECT status, COUNT(*) c FROM leads WHERE user_id=? GROUP BY status", (uid,))}
    w, rp, s = d.get("written", 0), d.get("replied", 0), d.get("sold", 0)
    text = "📊 Воронка\n\n" + "\n".join(f"{STATUS_NAMES[k]}: {d.get(k, 0)}" for k in STATUS_NAMES)
    contacted = w + rp + s
    if contacted:
        text += f"\n\nОтвечают: {round((rp + s) * 100 / contacted)}% · Покупают: {round(s * 100 / contacted)}%"
    await update.message.reply_text(text)


async def show_status_list(update: Update, status: str, title: str, oldest_first: bool):
    uid = update.effective_user.id
    order = "ASC" if oldest_first else "DESC"
    rows = db.execute(
        f"SELECT * FROM leads WHERE user_id=? AND status=? ORDER BY updated {order} LIMIT 25",
        (uid, status)).fetchall()
    if not rows:
        await update.message.reply_text("Пока пусто.")
        return
    text = f"<b>{title}</b>\n\n"
    for r in rows:
        wa = wa_link(r["phone"])
        text += (f"<b>{html.escape(r['name'])}</b>\n📞 {html.escape(r['phone'])}"
                 + (f" · <a href=\"{wa}\">WhatsApp</a>" if wa else "") + "\n\n")
    await update.message.reply_text(text[:4000], parse_mode="HTML", disable_web_page_preview=True)


async def waiting_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if allowed(update):
        await show_status_list(update, "written", "⏳ Написал, не ответили", True)


async def hot_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if allowed(update):
        await show_status_list(update, "replied", "🔥 Ответили", False)


async def backup_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    db.commit()
    with open(DB_PATH, "rb") as f:
        await update.message.reply_document(f, filename="leads.db", caption="Копия базы")


async def handle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    query = update.message.text.strip()
    wait = await update.message.reply_text(f"🔎 Ищу «{query}»...")
    try:
        leads, hidden, st = await search(query, contacted_ids(uid))
    except Exception as e:
        await wait.edit_text(f"Ошибка поиска: {e}")
        return
    if not leads:
        extra = f" ({hidden} уже в работе)" if hidden else ""
        await wait.edit_text(
            f"Новых компаний без сайта не нашёл{extra}.\n"
            f"Источник: {st.get('source', SOURCE)}. "
            f"Проверь город/нишу или попробуй «ниша, город»."
        )
        return

    rows = save_leads(uid, query, leads)
    note = f" Ещё {hidden} уже в работе." if hidden else ""
    await wait.edit_text(f"✅ Нашёл {len(rows)} новых.{note}\nЖми ✉️:")

    chunk, group = "", []
    for n, r in enumerate(rows, 1):
        wa = wa_link(r["phone"])
        line = (
            f"<b>{n}. {html.escape(r['name'])}</b>\n"
            f"📍 {html.escape(r['address'])}\n"
            f"📞 {html.escape(r['phone'])}"
            + (f" · <a href=\"{wa}\">WhatsApp</a>" if wa else "")
            + "\n\n"
        )
        if len(chunk) + len(line) > 3800 or len(group) >= 10:
            await update.message.reply_text(
                chunk, parse_mode="HTML", disable_web_page_preview=True,
                reply_markup=msg_keyboard(group))
            chunk, group = "", []
        chunk += line
        group.append((n, r))
    if chunk:
        await update.message.reply_text(
            chunk, parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=msg_keyboard(group))
    await update.message.reply_document(to_csv(rows), caption="Таблица для Excel")


async def on_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not allowed(update):
        await q.answer()
        return
    uid = update.effective_user.id
    rid = int(q.data.split(":")[1])
    lead = db.execute("SELECT * FROM leads WHERE id=? AND user_id=?", (rid, uid)).fetchone()
    if not lead:
        await q.answer("Лид не найден", show_alert=True)
        return
    await q.answer("✍️ Пишу...")
    try:
        text = await gen_message(lead, lead["niche"], get_offer(uid))
    except Exception as e:
        await q.message.reply_text(f"Не получилось: {e}")
        return
    await q.message.reply_text(
        f"<b>{html.escape(lead['name'])}</b>\n"
        f"📞 {html.escape(lead['phone'])}\n"
        f"Статус: {STATUS_NAMES[lead['status']]}\n\n"
        f"<code>{html.escape(text)}</code>\n\n"
        "👆 Нажми, чтобы скопировать.",
        parse_mode="HTML",
        reply_markup=action_kb(rid, wa_link(lead["phone"], text) or None, lead["status"]),
    )


async def on_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not allowed(update):
        await q.answer()
        return
    uid = update.effective_user.id
    _, rid, status = q.data.split(":")
    rid = int(rid)
    if status not in STATUS_NAMES:
        await q.answer()
        return
    set_status(uid, rid, status)
    await q.answer(f"Сохранено: {STATUS_NAMES[status]}")
    wa_url = None
    mk = q.message.reply_markup
    if mk and mk.inline_keyboard and mk.inline_keyboard[0][0].url:
        wa_url = mk.inline_keyboard[0][0].url
    try:
        await q.edit_message_reply_markup(action_kb(rid, wa_url, status))
    except BadRequest:
        pass


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("offer", offer_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("waiting", waiting_cmd))
    app.add_handler(CommandHandler("hot", hot_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CallbackQueryHandler(on_msg, pattern=r"^msg:\d+$"))
    app.add_handler(CallbackQueryHandler(on_status, pattern=r"^st:\d+:\w+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle))

    if WEBHOOK_URL:
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            webhook_url=f"{WEBHOOK_URL}/{BOT_TOKEN}",
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        app.run_polling()


if __name__ == "__main__":
    main()
