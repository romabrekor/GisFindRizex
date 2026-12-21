"""
Бот: ищет компании в 2ГИС БЕЗ сайта, пишет первое сообщение лиду с помощью ИИ
и помнит, кому ты уже писал (статусы хранятся в SQLite-файле leads.db).

Установка: pip install python-telegram-bot httpx
Переменные окружения: BOT_TOKEN, DGIS_KEY, ANTHROPIC_KEY
Необязательные: ALLOWED_ID, MODEL, PAGES, PAGE_SIZE, MAX_LEADS, DB_PATH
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

BOT_TOKEN = os.environ["BOT_TOKEN"]
DGIS_KEY = os.getenv("DGIS_KEY")  # нужен только для SOURCE=2gis
SOURCE = os.getenv("SOURCE", "osm")  # "osm" (бесплатно) или "2gis" (нужен ключ с доступом к контактам)
if SOURCE == "2gis" and not DGIS_KEY:
    raise SystemExit("Для SOURCE=2gis нужен DGIS_KEY")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_KEY")
OPENROUTER_KEY = os.getenv("OPENROUTER_KEY")  # если задан, используется вместо Claude
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-chat")
MODEL = os.getenv("MODEL", "claude-haiku-5-5")
if not (ANTHROPIC_KEY or OPENROUTER_KEY):
    raise SystemExit("Задай OPENROUTER_KEY или ANTHROPIC_KEY в переменных окружения")
PAGES = int(os.getenv("PAGES", "5"))
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "10"))
MAX_LEADS = int(os.getenv("MAX_LEADS", "40"))
ALLOWED_ID = os.getenv("ALLOWED_ID")
DB_PATH = os.getenv("DB_PATH", "leads.db")

DEFAULT_OFFER = "Делаю сайты для малого бизнеса под ключ: быстро, с заявками прямо в мессенджер."
API = "https://catalog.api.2gis.com/3.0/items"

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
- одна конкретная польза для ЭТОЙ ниши (например, клиенты ищут в Яндексе/Google, заявки онлайн, доверие);
- в конце лёгкий вопрос-приглашение, без давления и без «купите сейчас»;
- не выдумывай фактов о компании (отзывы, рейтинг, историю), используй только данные из запроса;
- без шаблонных плейсхолдеров вроде [Имя], без смайликов-спама (максимум один), без хэштегов;
- не используй слова «уникальное предложение», «скидка», «акция».
Верни ТОЛЬКО текст сообщения, без пояснений и кавычек."""

# ---------- база данных ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS leads(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, dgis_id TEXT, name TEXT, address TEXT, phone TEXT,
    socials TEXT, niche TEXT, status TEXT DEFAULT 'new', updated INTEGER,
    UNIQUE(user_id, dgis_id)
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
    rows = db.execute("SELECT dgis_id FROM leads WHERE user_id=? AND status!='new'", (uid,))
    return {r["dgis_id"] for r in rows}


def save_leads(uid: int, niche: str, leads: list[dict]) -> list[sqlite3.Row]:
    out = []
    for l in leads:
        db.execute(
            "INSERT OR IGNORE INTO leads(user_id,dgis_id,name,address,phone,socials,niche,updated) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (uid, l["dgis_id"], l["name"], l["address"], l["phone"], l["socials"], niche, int(time.time())),
        )
        out.append(db.execute(
            "SELECT * FROM leads WHERE user_id=? AND dgis_id=?", (uid, l["dgis_id"])
        ).fetchone())
    db.commit()
    return out


def set_status(uid: int, rid: int, status: str):
    db.execute("UPDATE leads SET status=?, updated=? WHERE id=? AND user_id=?",
               (status, int(time.time()), rid, uid))
    db.commit()


# ---------- 2ГИС ----------
def parse_contacts(item: dict) -> dict:
    out = {"phones": [], "website": False, "socials": []}
    for group in item.get("contact_groups", []) or []:
        for c in group.get("contacts", []) or []:
            t = c.get("type")
            if t == "phone":
                out["phones"].append(c.get("value") or c.get("text") or "")
            elif t == "website":
                out["website"] = True
            elif t in ("whatsapp", "telegram", "vkontakte", "instagram"):
                out["socials"].append(t)
    return out


def wa_link(phone: str, text: str = "") -> str:
    d = re.sub(r"\D", "", phone)
    if len(d) == 11 and d.startswith("8"):
        d = "7" + d[1:]
    elif len(d) == 10:
        d = "7" + d
    if not d:
        return ""
    return f"https://wa.me/{d}" + (f"?text={quote(text)}" if text else "")


async def search_2gis(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    leads, seen, hidden = [], set(), 0
    stats = {"seen": 0, "with_site": 0, "no_phone": 0}
    async with httpx.AsyncClient(timeout=20) as client:
        for page in range(1, PAGES + 1):
            r = await client.get(API, params={
                "q": query,
                "key": DGIS_KEY,
                "page": page,
                "page_size": PAGE_SIZE,
                "type": "branch",
                "fields": "items.contact_groups,items.address_name",
            })
            data = r.json()
            meta = data.get("meta") or {}
            if meta.get("code", 200) != 200:
                msg = (meta.get("error") or {}).get("message") or f"код {meta.get('code')}"
                raise RuntimeError(f"2ГИС: {msg}")
            items = (data.get("result") or {}).get("items") or []
            if not items:
                break
            for it in items:
                if it["id"] in seen:
                    continue
                seen.add(it["id"])
                stats["seen"] += 1
                c = parse_contacts(it)
                if c["website"]:
                    stats["with_site"] += 1
                    continue
                if not c["phones"]:
                    stats["no_phone"] += 1
                    continue
                if it["id"] in exclude:
                    hidden += 1  # уже в работе
                    continue
                leads.append({
                    "dgis_id": it["id"],
                    "name": it.get("name", ""),
                    "address": it.get("address_name", ""),
                    "phone": c["phones"][0],
                    "socials": ", ".join(sorted(set(c["socials"]))),
                })
                if len(leads) >= MAX_LEADS:
                    return leads, hidden, stats
            await asyncio.sleep(0.3)
    return leads, hidden, stats


# ---------- OpenStreetMap (бесплатный источник, ключ не нужен) ----------
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
OSM_HEADERS = {"User-Agent": "leadbot/1.0 (personal telegram bot)"}

MULTIWORD_CITIES = [
    "нижний новгород", "нижний тагил", "набережные челны", "великий новгород",
    "старый оскол", "великие луки", "горно-алтайск", "усть-каменогорск",
]

# ключевые слова ниши -> теги OpenStreetMap (конкретные ниши выше общих)
NICHES = [
    (("стоматолог", "зубн"), [("amenity", "dentist"), ("healthcare", "dentist")]),
    (("шиномонтаж",), [("shop", "tyres")]),
    (("автомойк",), [("amenity", "car_wash")]),
    (("автосервис", "ремонт авто", " сто ", "автомастерск"), [("shop", "car_repair")]),
    (("салон красот", "парикмахерск", "барбершоп", "барбер", "маникюр", "ногтев", "косметолог"),
     [("shop", "hairdresser"), ("shop", "beauty")]),
    (("спортзал", "фитнес", "тренажерн", "тренажёрн"),
     [("leisure", "fitness_centre"), ("leisure", "sports_centre")]),
    (("сантехник",), [("craft", "plumber")]),
    (("электрик",), [("craft", "electrician")]),
    (("мастер на час", "муж на час", "ремонт квартир", "строител"),
     [("craft", "handyman"), ("craft", "builder")]),
    (("ремонт обув", "сапожник"), [("craft", "shoemaker"), ("shop", "shoe_repair")]),
    (("ремонт телефон", "ремонт техник", "ремонт ноутбук", "сервисный центр"),
     [("craft", "electronics_repair"), ("shop", "mobile_phone")]),
    (("ателье", "пошив"), [("craft", "tailor"), ("shop", "tailor")]),
    (("кафе",), [("amenity", "cafe")]),
    (("ресторан",), [("amenity", "restaurant")]),
    (("пекарн", "булочн", "кондитер"), [("shop", "bakery"), ("shop", "pastry")]),
    (("цветы", "цветоч", "флорист"), [("shop", "florist")]),
    (("аптек",), [("amenity", "pharmacy")]),
    (("ветеринар", "ветклиник"), [("amenity", "veterinary")]),
    (("клиник", "медцентр", "врач"), [("amenity", "clinic"), ("amenity", "doctors")]),
    (("юрист", "адвокат", "нотариус"), [("office", "lawyer"), ("office", "notary")]),
    (("массаж",), [("shop", "massage")]),
    (("химчистк",), [("shop", "dry_cleaning")]),
    (("прачечн",), [("shop", "laundry")]),
    (("фотограф", "фотостуди"), [("craft", "photographer"), ("shop", "photo")]),
    (("гостиниц", "отель", "хостел"),
     [("tourism", "hotel"), ("tourism", "hostel"), ("tourism", "guest_house")]),
    (("баня", "саун"), [("leisure", "sauna"), ("amenity", "public_bath")]),
    (("такси",), [("amenity", "taxi")]),
    (("детский сад", "садик"), [("amenity", "kindergarten")]),
    (("танц",), [("amenity", "dancing_school")]),
    (("тату", "татуировк"), [("shop", "tattoo")]),
    (("зоомагазин", "зоотовар"), [("shop", "pet")]),
    (("мебел",), [("shop", "furniture"), ("craft", "carpenter")]),
    (("окна", "окон"), [("craft", "window_construction")]),
]


def split_query(text: str) -> tuple[str, str]:
    """'стоматология Казань' -> ('стоматология', 'Казань'); можно через запятую."""
    t = text.strip()
    if "," in t:
        niche, city = t.rsplit(",", 1)
        return niche.strip(), city.strip()
    low = t.lower()
    for c in MULTIWORD_CITIES:
        if low.endswith(c):
            return t[: len(t) - len(c)].strip(), t[len(t) - len(c):].strip()
    parts = t.split()
    if len(parts) < 2:
        return t, ""
    return " ".join(parts[:-1]), parts[-1]


def niche_selectors(niche: str) -> tuple[list[str], str]:
    q = f" {niche.lower()} "
    for keys, tags in NICHES:
        if any(k in q for k in keys):
            return [f'["{k}"="{v}"]' for k, v in tags], "по категории"
    words = re.findall(r"[а-яёa-z]{4,}", niche.lower())
    if not words:
        raise RuntimeError("Не понял нишу. Пример: «стоматология Казань».")
    rx = "|".join(f"{w[:5]}|{w[:5].capitalize()}" for w in words)
    return [f'["name"~"{rx}"]'], "по названию"


def build_query(selectors: list[str], area_decl: str, area_filter: str) -> str:
    absent = '[!"website"][!"contact:website"][!"url"][!"contact:url"]'
    lines = []
    for sel in selectors:
        for pk in ("phone", "contact:phone"):
            lines.append(f'nwr{sel}["{pk}"]{absent}{area_filter};')
    return f"[out:json][timeout:60];{area_decl}(" + "".join(lines) + ");out center tags 300;"


def pick_phone(raw: str) -> str:
    parts = [p.strip() for p in re.split(r"[;,]", raw) if p.strip()]
    if not parts:
        return ""
    for p in parts:  # мобильный номер лучше: на него работает WhatsApp
        if re.match(r"^(7|8)?9\d{9}$", re.sub(r"\D", "", p)):
            return p
    return parts[0]


async def geocode(client: httpx.AsyncClient, city: str):
    base = {"q": city, "format": "json", "limit": 1, "accept-language": "ru",
            "countrycodes": "ru,kz,by,uz,kg,az,ge,am,ua"}
    for extra in ({"featuretype": "settlement"}, {}):
        r = await client.get(NOMINATIM, params={**base, **extra}, headers=OSM_HEADERS)
        res = r.json()
        if res:
            return res[0]
        await asyncio.sleep(1)  # правила Nominatim: не чаще 1 запроса в секунду
    return None


async def run_overpass(client: httpx.AsyncClient, query: str) -> list[dict]:
    last = ""
    for url in OVERPASS_URLS:
        try:
            r = await client.post(url, data={"data": query}, headers=OSM_HEADERS, timeout=90)
            if r.status_code == 200:
                return r.json().get("elements", [])
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = str(e) or type(e).__name__
    raise RuntimeError(f"OpenStreetMap сейчас недоступен ({last}). Попробуй через минуту.")


async def search_osm(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    niche, city = split_query(query)
    if not city:
        raise RuntimeError("Напиши нишу и город, например: «стоматология Казань».")
    selectors, category = niche_selectors(niche)
    async with httpx.AsyncClient(timeout=30) as client:
        geo = await geocode(client, city)
        if not geo:
            raise RuntimeError(f"Не нашёл город «{city}». Пиши так: «ниша город» или «ниша, город».")
        if geo.get("osm_type") == "relation":
            area_decl = f"area(id:{3600000000 + int(geo['osm_id'])})->.a;"
            area_filter = "(area.a)"
        else:  # город записан точкой: берём квадрат вокруг центра
            lat, lon = float(geo["lat"]), float(geo["lon"])
            area_decl = ""
            area_filter = f"({lat - 0.12},{lon - 0.2},{lat + 0.12},{lon + 0.2})"
        elements = await run_overpass(client, build_query(selectors, area_decl, area_filter))

    city_name = (geo.get("display_name") or city).split(",")[0]
    leads, seen, hidden = [], set(), 0
    for el in elements:
        tags = el.get("tags") or {}
        name = tags.get("name")
        if not name:
            continue
        oid = f"osm:{el['type']}/{el['id']}"
        if oid in seen:
            continue
        seen.add(oid)
        phone = pick_phone(tags.get("phone") or tags.get("contact:phone") or "")
        if not phone:
            continue
        if oid in exclude:
            hidden += 1
            continue
        street = f"{tags.get('addr:street', '')} {tags.get('addr:housenumber', '')}".strip()
        socials = [lbl for key, lbl in (
            ("contact:instagram", "instagram"), ("instagram", "instagram"),
            ("contact:telegram", "telegram"), ("contact:vk", "vkontakte"), ("vk", "vkontakte"),
            ("contact:whatsapp", "whatsapp"), ("contact:facebook", "facebook"), ("facebook", "facebook"),
        ) if tags.get(key)]
        leads.append({
            "dgis_id": oid,
            "name": name,
            "address": ", ".join(x for x in (city_name, street) if x),
            "phone": phone,
            "socials": ", ".join(sorted(set(socials))),
        })
        if len(leads) >= MAX_LEADS:
            break
    return leads, hidden, {"seen": len(elements), "city": city_name, "category": category}


async def search(query: str, exclude: set) -> tuple[list[dict], int, dict]:
    if SOURCE == "2gis":
        return await search_2gis(query, exclude)
    return await search_osm(query, exclude)


# ---------- ИИ ----------
async def gen_message(lead, niche: str, offer: str) -> str:
    user_text = (
        f"Компания: {lead['name']}\n"
        f"Ниша/запрос поиска: {niche}\n"
        f"Адрес: {lead['address']}\n"
        f"Соцсети в карточке: {lead['socials'] or 'нет'}\n"
        f"Что я предлагаю: {offer}"
    )
    if OPENROUTER_KEY:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {OPENROUTER_KEY}",
                    "content-type": "application/json",
                },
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
        try:
            return data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError):
            raise RuntimeError((data.get("error") or {}).get("message", "ошибка OpenRouter"))

    async with httpx.AsyncClient(timeout=40) as client:
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": MODEL,
                "max_tokens": 400,
                "system": SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": user_text}],
            },
        )
    data = r.json()
    if "content" not in data:
        raise RuntimeError((data.get("error") or {}).get("message", "ошибка API"))
    return "".join(b.get("text", "") for b in data["content"]).strip()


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
    return not ALLOWED_ID or str(update.effective_user.id) == ALLOWED_ID


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "Привет! Напиши нишу и город, например:\n\n"
        "стоматология Казань\nавтосервис Новосибирск\n\n"
        "Покажу компании без сайта. Жми ✉️ — ИИ напишет первое сообщение, "
        "а кнопками статусов отмечай, кому уже написал.\n\n"
        "Команды:\n"
        "/offer — что ты продаёшь\n"
        "/stats — твоя воронка\n"
        "/waiting — написал, но не ответили (пора догнать)\n"
        "/hot — ответили, ещё не купили\n"
        "/backup — скачать базу"
    )


async def offer_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    text = " ".join(ctx.args).strip() if ctx.args else ""
    if text:
        set_offer(uid, text[:500])
        await update.message.reply_text("✅ Предложение сохранено.")
    else:
        await update.message.reply_text(
            f"Сейчас: {get_offer(uid)}\n\nЧтобы изменить:\n/offer Делаю сайты-визитки за 5 дней, от 15 000 ₽"
        )


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    d = {r["status"]: r["c"] for r in db.execute(
        "SELECT status, COUNT(*) c FROM leads WHERE user_id=? GROUP BY status", (uid,))}
    w, rp, s = d.get("written", 0), d.get("replied", 0), d.get("sold", 0)
    text = "📊 Твоя воронка\n\n" + "\n".join(
        f"{STATUS_NAMES[k]}: {d.get(k, 0)}" for k in ("new", "written", "replied", "sold", "skip"))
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
        await show_status_list(update, "written", "⏳ Написал, но не ответили (старые сверху)", True)


async def hot_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if allowed(update):
        await show_status_list(update, "replied", "🔥 Ответили, ещё не купили", False)


async def backup_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    db.commit()
    with open(DB_PATH, "rb") as f:
        await update.message.reply_document(f, filename="leads.db", caption="Копия базы лидов")


async def handle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    uid = update.effective_user.id
    query = update.message.text.strip()
    wait = await update.message.reply_text(f"🔎 Ищу «{query}»...")
    try:
        leads, hidden, st = await search(query, contacted_ids(uid))
    except Exception as e:
        await wait.edit_text(f"Ошибка поиска: {e}\nПроверь ключ 2ГИС и попробуй ещё раз.")
        return
    if not leads:
        extra = f" ({hidden} уже в работе, скрыл)" if hidden else ""
        if SOURCE != "2gis":
            await wait.edit_text(
                f"Новых компаний без сайта не нашёл{extra}.\n\n"
                f"🔍 Город: {st.get('city')}, подходящих записей на карте: {st['seen']}.\n\n"
                "В OpenStreetMap мало данных по малому бизнесу. Попробуй крупный город, "
                "другую формулировку ниши («автосервис», «барбершоп», «стоматология») "
                "или запятую: «ниша, город».")
            return
        text = (f"Новых компаний без сайта не нашёл{extra}.\n\n"
                f"🔍 Диагностика: 2ГИС отдал {st['seen']} компаний, "
                f"с сайтом — {st['with_site']}, без телефона в данных — {st['no_phone']}.")
        if st["seen"] == 0:
            text += "\n\n2ГИС ничего не вернул: проверь, что ключ активен и написан без пробелов."
        elif st["no_phone"] == st["seen"]:
            text += ("\n\n⚠️ 2ГИС не отдаёт телефоны по этому ключу (демо-ключ ограничен). "
                     "Нужен ключ с доступом к контактам организаций.")
        await wait.edit_text(text)
        return

    rows = save_leads(uid, query, leads)
    note = f" Ещё {hidden} уже в работе, скрыл." if hidden else ""
    await wait.edit_text(f"✅ Нашёл {len(rows)} новых компаний без сайта.{note}\nЖми ✉️ — ИИ напишет сообщение:")

    chunk, group = "", []
    for n, r in enumerate(rows, 1):
        wa = wa_link(r["phone"])
        line = (
            f"<b>{n}. {html.escape(r['name'])}</b>\n"
            f"📍 {html.escape(r['address'])}\n"
            f"📞 {html.escape(r['phone'])}"
            + (f" · <a href=\"{wa}\">WhatsApp</a>" if wa else "")
            + (f"\n🔗 {html.escape(r['socials'])}" if r["socials"] else "")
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
    await update.message.reply_document(to_csv(rows), caption="Таблица для Excel / Google Sheets")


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
    await q.answer("✍️ Пишу сообщение...")
    try:
        text = await gen_message(lead, lead["niche"], get_offer(uid))
    except Exception as e:
        await q.message.reply_text(f"Не получилось сгенерировать: {e}\nПроверь ключ ИИ (OPENROUTER_KEY или ANTHROPIC_KEY) и баланс.")
        return
    await q.message.reply_text(
        f"<b>{html.escape(lead['name'])}</b>\n"
        f"📞 {html.escape(lead['phone'])}\n"
        f"Статус: {STATUS_NAMES[lead['status']]}\n\n"
        f"<code>{html.escape(text)}</code>\n\n"
        "👆 Нажми на текст, чтобы скопировать. После отправки отметь статус 👇",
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
    app.run_polling()


if __name__ == "__main__":
    main()
