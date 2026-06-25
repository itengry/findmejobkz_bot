#!/usr/bin/env python3
"""
Job Search Fetcher — Yerke Salmurza
=====================================
Ищет вакансии BI/Data Analyst на HH.kz + Gmail (LinkedIn алёрты)
и добавляет их в Google Sheets.

Запуск обычный:      python3 fetch_jobs.py
Пересоздать таблицу: python3 fetch_jobs.py --reset
"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
import gspread

# ─── Флаги ────────────────────────────────────────────────────────────────────

RESET_SHEET   = "--reset"  in sys.argv
STATUS_ONLY   = "--status" in sys.argv   # только статус-отчёт, без поиска

# ─── Telegram уведомления ─────────────────────────────────────────────────────
# Читаем из переменных окружения (GitHub Actions Secrets),
# с запасным вариантом — прямые значения для локального запуска.

TELEGRAM_BOT_TOKEN = os.environ.get(
    "TELEGRAM_BOT_TOKEN",
    "8503626867:AAEvmz32N8_lZqJcMrJ6OeHx0V8KoN9wA7c"
)
TELEGRAM_CHAT_ID = os.environ.get(
    "TELEGRAM_CHAT_ID",
    "-5094096054"
)

# ─── Поисковые запросы ────────────────────────────────────────────────────────

SEARCH_QUERIES = [
    "Power BI аналитик",
    "BI аналитик",
    "BI разработчик",
    "Data Analyst",
    "аналитик данных",
    "Product Analyst",
    "аналитик Power BI",
    "DAX аналитик",
    "Tableau аналитик",
    "Qlik аналитик",
    "Looker аналитик",
    "BI Developer",
    # Доп. запросы: hh.kz ищет по точному совпадению слов в названии (search_field=name),
    # поэтому "BI аналитик" не находит дефисные/чисто английские варианты заголовков
    # ("BI-аналитик", "BI-разработчик", "Senior BI Analyst", "BI Engineer" и т.д.)
    "BI Analyst",
    "BI Engineer",
    "BI-аналитик",
    "BI-разработчик",
    "Business Intelligence",
]

# ─── Регионы HH.kz ───────────────────────────────────────────────────────────
# remote_only=False → все форматы (офис + удалёнка)
# remote_only=True  → только удалёнка
# Алматы: офис + удалёнка. Остальные страны/города — только удалёнка.

HH_AREAS = [
    {"id": 160,  "name": "Алматы",  "priority": 1, "remote_only": False},
    {"id": 28,   "name": "Грузия",  "priority": 5, "remote_only": True},
    {"id": 1563, "name": "Кипр",    "priority": 6, "remote_only": True},
    {"id": 1041, "name": "Сербия",  "priority": 6, "remote_only": True},
    {"id": 74,   "name": "Польша",  "priority": 6, "remote_only": True},
]

# ─── Приоритет городов ────────────────────────────────────────────────────────

def city_priority(location: str) -> int:
    loc = location.lower()
    if "алматы" in loc or "almaty" in loc:
        return 1
    if "грузия" in loc or "тбилиси" in loc or "tbilisi" in loc or "georgia" in loc:
        return 5
    if "кипр" in loc or "cyprus" in loc:
        return 6
    if "сербия" in loc or "serbia" in loc or "белград" in loc or "belgrade" in loc:
        return 6
    if "польша" in loc or "poland" in loc:
        return 6
    return 7

# ─── Allowlist: в заголовке ОБЯЗАН быть хотя бы один из этих паттернов ───────

REQUIRED_TITLE_ANY = [
    "power bi", "bi аналитик", "bi analyst", "bi developer",
    "bi разработчик", "аналитик bi", "analyst bi",
    "data analyst", "аналитик данных", "аналитик по данным",
    "product analyst", "аналитик продукта", "analytics engineer",
    "tableau", "qlik", "looker", "metabase",
]

BI_PATTERN = re.compile(r'\bBI\b', re.IGNORECASE)

# ─── Blocklist: нерелевантные должности ───────────────────────────────────────

EXCLUDE_TITLE_KEYWORDS = [
    # BI Group — строительная компания Казахстана, не имеет отношения к BI-аналитике
    "bi group",
    # BI Education — образовательная компания, не название должности
    "bi education",
    "qa ", "qa-", " qa", "tester", "тестировщик", "тестирование",
    "quality assurance", "qa engineer", "qa analyst",
    "системный аналитик", "system analyst",
    "бизнес-аналитик", "бизнес аналитик", "business analyst",
    "1с", "1c",
    "финансовый аналитик", "financial analyst",
    "кредитный аналитик", "credit analyst",
    "аналитик рисков", "risk analyst",
    "data scientist", "machine learning", "ml engineer", "deep learning",
    "python разработчик", "python developer", "разработчик python",
    "крипто", "crypto", "форензик", "blockchain",
    "project manager", "product manager",
    "руководитель проектов", "менеджер проектов", "продакт менеджер", "pm ",
    "seo", "маркетолог", "контент аналитик", "веб-аналитик", "web analyst",
    "аналитик качества", "аналитик по закупкам",
    "аналитик безопасности", "security analyst",
    "спортивный аналитик", "sport analyst",
    "трейдер", "trader", "форекс", "forex",
]

# ─── Исключить российские локации ────────────────────────────────────────────

EXCLUDE_LOCATIONS = [
    "россия", "russia", "москва", "moscow",
    "санкт-петербург", "saint petersburg", "spb",
    "оренбург", "орск", "самара", "новосибирск",
    "екатеринбург", "казань", "краснодар",
    "нижний новгород", "уфа", "воронеж",
    "ростов-на-дону", "пермь", "волгоград", "красноярск",
    "саратов", "тюмень",
]

# ─── Колонки таблицы ──────────────────────────────────────────────────────────
# Статус не пишем — Ерке ведёт его сама через свои колонки "Отлик"/
# "Собеседование с HR"/"Тех. задание"/"Результат".

HEADERS = [
    "📅 Дата", "🌐 Источник", "💼 Должность", "🏢 Компания",
    "📍 Локация", "🔄 Формат", "💰 Зарплата", "📨 Дата отклика",
    "🔗 Ссылка", "🔗 Ссылка", "📝 Заметки",
]

# ─── Карта колонок (по заголовкам, а не по жёстким позициям A-L) ─────────────
# Раньше код был жёстко привязан к буквам A-L. После того как Ерке вручную
# перестроила лист (добавила "Отлик"/"Собеседование с HR"/"Тех. задание"/
# "Результат", убрала "Статус"), жёсткие позиции стали врать: бот писал
# ссылку в колонку статуса отклика, id — в колонку "Собеседование с HR" и
# т.д. Теперь нужные колонки ищутся по тексту заголовка в живом листе.
# "🔗 Ссылка" встречается дважды: первая — обычная ссылка на вакансию,
# вторая (по договорённости с Ерке) — скрытый _id (hh_XXXXXXX/li_XXXXXXX).

REQUIRED_COLUMNS = {
    "date":     "📅 Дата",
    "source":   "🌐 Источник",
    "title":    "💼 Должность",
    "company":  "🏢 Компания",
    "location": "📍 Локация",
    "format":   "🔄 Формат",
    "salary":   "💰 Зарплата",
}


def get_column_map(ws) -> dict:
    """Возвращает 1-индексные (как в gspread) номера нужных колонок по заголовкам."""
    header_row = ws.row_values(1)

    def find(text, occurrence=1):
        seen = 0
        for i, h in enumerate(header_row):
            if h.strip() == text:
                seen += 1
                if seen == occurrence:
                    return i + 1
        return None

    cmap = {key: find(text) for key, text in REQUIRED_COLUMNS.items()}
    cmap["link"] = find("🔗 Ссылка", 1)
    cmap["id"]   = find("🔗 Ссылка", 2)

    missing = [k for k, v in cmap.items() if v is None]
    if missing:
        raise RuntimeError(
            f"Не нашёл в шапке таблицы колонки: {missing}. "
            f"Проверь заголовки листа «Вакансии» — структура изменилась "
            f"(сейчас: {header_row})."
        )
    return cmap


def build_row(cmap: dict, *, date, source, title, company, location,
              fmt, salary, link, jid) -> list:
    """Собирает строку под реальные позиции колонок; остальное остаётся пустым,
    чтобы не задевать ручные колонки Ерке (Отлик/Собеседование с HR и т.п.)."""
    width = max(cmap.values())
    row = [""] * width
    row[cmap["date"] - 1]     = date
    row[cmap["source"] - 1]   = source
    row[cmap["title"] - 1]    = title
    row[cmap["company"] - 1] = company
    row[cmap["location"] - 1] = location
    row[cmap["format"] - 1]  = fmt
    row[cmap["salary"] - 1]  = salary
    row[cmap["link"] - 1]    = link
    row[cmap["id"] - 1]      = jid
    return row

# ─── Пути к файлам ────────────────────────────────────────────────────────────

BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
CREDS_FILE = os.path.join(BASE_DIR, "credentials.json")
TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
IDS_FILE   = os.path.join(BASE_DIR, "seen_ids.json")

SPREADSHEET_NAME = "Job Search — Yerke 2026"

# Gmail + Sheets + Drive scopes
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/gmail.readonly",
]

# ─── Фильтрация ───────────────────────────────────────────────────────────────

def is_relevant(title: str, company: str, snippet: str, location: str = "") -> bool:
    title_l    = title.lower()
    company_l  = company.lower()
    snippet_l  = snippet.lower()
    location_l = location.lower()

    has_required = (
        any(kw in title_l for kw in REQUIRED_TITLE_ANY)
        or bool(BI_PATTERN.search(title))
    )
    if not has_required:
        return False

    for kw in EXCLUDE_LOCATIONS:
        if kw in location_l:
            return False

    for kw in EXCLUDE_TITLE_KEYWORDS:
        if kw in title_l:
            return False

    return True

# ─── Google авторизация ───────────────────────────────────────────────────────

def authorize():
    """
    Возвращает (gspread_client, raw_credentials).
    При первом запуске открывает браузер для OAuth.
    В GitHub Actions использует token.json из переменной окружения.
    """
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDS_FILE):
                print("\n❌  credentials.json не найден. Следуй инструкции в SETUP.md\n")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(CREDS_FILE, SCOPES)
            creds = flow.run_local_server(port=0, prompt="consent")
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())

    gc = gspread.authorize(creds)
    return gc, creds

# ─── Таблица ──────────────────────────────────────────────────────────────────

def get_sheet(gc):
    try:
        sh = gc.open(SPREADSHEET_NAME)
    except gspread.exceptions.SpreadsheetNotFound:
        sh = gc.create(SPREADSHEET_NAME)
        print(f"  ✅ Создана новая таблица: https://docs.google.com/spreadsheets/d/{sh.id}")

    ws = sh.sheet1
    ws.update_title("Вакансии")

    if RESET_SHEET:
        print("  🗑️  Очищаем таблицу (--reset)...")
        ws.clear()
        if os.path.exists(IDS_FILE):
            os.remove(IDS_FILE)

    if not ws.acell("A1").value:
        ws.append_row(HEADERS, value_input_option="RAW")
        ws.freeze(rows=1)
        link_positions = [i for i, h in enumerate(HEADERS) if h == "🔗 Ссылка"]
        id_col_0idx = link_positions[1] if len(link_positions) > 1 else link_positions[0]
        _format_header(sh, ws, id_col_0idx)

    return sh, ws


def _format_header(sh, ws, id_col_0idx: int):
    ws.format("A1:K1", {
        "backgroundColor": {"red": 0.13, "green": 0.16, "blue": 0.33},
        "textFormat": {
            "bold": True,
            "foregroundColor": {"red": 1.0, "green": 1.0, "blue": 1.0},
            "fontSize": 10,
        },
        "horizontalAlignment": "CENTER",
    })
    try:
        sh.batch_update({"requests": [{
            "updateDimensionProperties": {
                "range": {"sheetId": ws.id, "dimension": "COLUMNS",
                          "startIndex": id_col_0idx, "endIndex": id_col_0idx + 1},
                "properties": {"hiddenByUser": True},
                "fields": "hiddenByUser",
            }
        }]})
    except Exception:
        pass

# ─── Seen IDs / ссылки ────────────────────────────────────────────────────────

def load_seen_ids(ws, cmap: dict) -> set:
    """
    Загружаем ID из локального кэша + из скрытой колонки таблицы, которая
    реально используется под _id (определяется динамически через cmap —
    см. get_column_map). Раньше колонка была захардкожена (сначала L, потом
    J), и после очередной ручной перестройки листа Ерке снова перестала
    совпадать с тем, куда бот реально пишет id — отсюда был баг
    "бот сошёл с ума" с повторным закидыванием вакансий.
    """
    ids = set()
    if os.path.exists(IDS_FILE):
        with open(IDS_FILE) as f:
            ids.update(json.load(f))
    try:
        col_id = ws.col_values(cmap["id"])
        ids.update(v for v in col_id[1:] if v)
    except Exception:
        pass
    return ids


def load_seen_links(ws, cmap: dict) -> set:
    """Доп. подстраховка от дублей: сверяем и по самой ссылке (колонка "link"),
    на случай если вакансия была добавлена вручную без id в скрытой колонке."""
    links = set()
    try:
        col_link = ws.col_values(cmap["link"])
        links.update(v.split("?")[0] for v in col_link[1:] if v)
    except Exception:
        pass
    return links


def save_seen_ids(ids: set):
    with open(IDS_FILE, "w") as f:
        json.dump(list(ids), f)

# ─── Фильтр зарплаты ─────────────────────────────────────────────────────────

MIN_SALARY_KZT = 800_000
MIN_SALARY_USD = 1_600

def parse_salary_text(text: str):
    """
    Парсит текст зарплаты с hh.kz обратно в dict-формат, который
    раньше отдавал API: {'from': int|None, 'to': int|None, 'currency': str}.
    Поддерживает форматы: 'от 500 000 ₸', 'до 1 500 000 ₸',
    '500 000 – 1 500 000 ₸', '$2,000 – $3,500', '' (нет зарплаты).
    """
    if not text:
        return None
    t = text.replace(" ", " ").replace(" ", " ").strip()
    tl = t.lower()
    cur = ""
    if "₸" in t or "тенге" in tl:
        cur = "KZT"
    elif "$" in t or "usd" in tl:
        cur = "USD"
    elif "€" in t or "eur" in tl:
        cur = "EUR"
    elif "₽" in t or "руб" in tl:
        cur = "RUB"
    nums = [int(s.replace(" ", "").replace(",", ""))
            for s in re.findall(r"[\d][\d  ,]*\d|\d", t)
            if s.replace(" ", "").replace(",", "").isdigit()]
    if not nums:
        return None
    if "от" in tl and "до" not in tl:
        return {"from": nums[0], "to": None, "currency": cur}
    if "до" in tl and "от" not in tl:
        return {"from": None, "to": nums[0], "currency": cur}
    if len(nums) >= 2:
        return {"from": nums[0], "to": nums[1], "currency": cur}
    return {"from": nums[0], "to": nums[0], "currency": cur}


def salary_too_low(sal) -> bool:
    """
    Возвращает True если зарплата указана И она ниже порога.
    Если зарплата не указана — возвращает False (показываем вакансию).
    Сравниваем по верхней границе (to), если нижней нет; иначе по нижней (from).
    """
    if not sal:
        return False
    cur = sal.get("currency", "").upper()
    # Берём наибольшее из указанных значений: если есть "до", значит компания
    # готова платить минимум столько — это и есть ориентир.
    value = sal.get("to") or sal.get("from")
    if not value:
        return False
    if cur == "KZT":
        return value < MIN_SALARY_KZT
    if cur == "USD":
        return value < MIN_SALARY_USD
    # Другие валюты (EUR, RUB и т.д.) — не фильтруем
    return False

# ─── Форматирование зарплаты ──────────────────────────────────────────────────

def fmt_salary(sal) -> str:
    if not sal:
        return ""
    lo, hi, cur = sal.get("from"), sal.get("to"), sal.get("currency", "")
    cur = cur.replace("KZT", "₸").replace("USD", "$").replace("EUR", "€")
    if lo and hi:
        return f"{lo:,}–{hi:,} {cur}".replace(",", " ")
    if lo:
        return f"от {lo:,} {cur}".replace(",", " ")
    if hi:
        return f"до {hi:,} {cur}".replace(",", " ")
    return ""

# ─── Формат работы ────────────────────────────────────────────────────────────

def fmt_work_format(item) -> str:
    wf = item.get("work_format") or []
    if isinstance(wf, list):
        labels = [x.get("name", "") for x in wf if isinstance(x, dict)]
        if labels:
            return ", ".join(labels)
    schedule = item.get("schedule", {})
    sid = schedule.get("id", "") if isinstance(schedule, dict) else ""
    mapping = {
        "remote": "Удалённо", "flexible": "Гибкий",
        "fullDay": "Офис", "shift": "Сменный",
    }
    return mapping.get(sid, "")

# ─── Локация ──────────────────────────────────────────────────────────────────

def fmt_location(item) -> str:
    area_name = item.get("area", {}).get("name", "")
    address   = item.get("address") or {}
    if isinstance(address, dict):
        city     = address.get("city", "")
        street   = address.get("street", "")
        building = address.get("building", "")
        if city and ("алматы" in city.lower() or "almaty" in city.lower()):
            parts = [city]
            if street:
                parts.append(street)
                if building:
                    parts.append(building)
            return ", ".join(parts)
        if city:
            return city
    return area_name

# ─── Парсинг HH.kz ────────────────────────────────────────────────────────────
# С 15.12.2025 HH прекратили публичный API для соискателей и поставили
# api.hh.ru за DDoS-Guard. Зато hh.kz/search/vacancy остаётся доступным
# через обычный nginx и отдаёт SSR-HTML, который мы и парсим.

HH_BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9",
    "Accept-Language": "ru,en;q=0.9",
}


def _hh_card_field(card, qa_pattern: str) -> str:
    """Достаёт текст из элемента с data-qa, матчащим pattern."""
    if not card:
        return ""
    el = card.find(attrs={"data-qa": re.compile(qa_pattern)})
    return el.get_text(strip=True) if el else ""


def fetch_hh(existing_ids: set, existing_links: set, cmap: dict) -> list:
    new_rows = []
    today = datetime.now().strftime("%Y-%m-%d")
    logged_status_codes: set = set()

    for area in HH_AREAS:
        for query in SEARCH_QUERIES:
            for page in range(3):  # 3 страницы по 50 = до 150 на запрос
                params = {
                    "text": query, "area": area["id"],
                    "page": page, "items_on_page": 50,
                    "search_field": "name", "order_by": "publication_time",
                }
                if area["remote_only"]:
                    params["schedule"] = "remote"

                try:
                    r = requests.get(
                        "https://hh.kz/search/vacancy",
                        params=params, headers=HH_BROWSER_HEADERS,
                        timeout=15, allow_redirects=True,
                    )
                    if r.status_code != 200:
                        if r.status_code not in logged_status_codes:
                            logged_status_codes.add(r.status_code)
                            server = r.headers.get("server", "?")
                            print(f"    ⚠️  hh.kz вернул {r.status_code} (server={server})")
                        break

                    soup = BeautifulSoup(r.text, "html.parser")
                    title_links = soup.select('a[data-qa="serp-item__title"]')
                    if not title_links:
                        break

                    for a in title_links:
                        url_v = (a.get("href") or "").split("?")[0]
                        m = re.search(r"/vacancy/(\d+)", url_v)
                        if not m:
                            continue
                        jid = f"hh_{m.group(1)}"
                        if jid in existing_ids or url_v in existing_links:
                            continue

                        title = a.get_text(strip=True)
                        # Поднимаемся к карточке вакансии (родитель с data-qa="vacancy-serp__vacancy"
                        # или контейнером magritte-card). Если не найдём — берём ближайший <article>/<div>.
                        card = a
                        for _ in range(8):
                            if card is None:
                                break
                            parent = card.parent
                            if parent is None:
                                break
                            qa = parent.get("data-qa", "") if hasattr(parent, "get") else ""
                            if "vacancy-serp__vacancy" in str(qa):
                                card = parent
                                break
                            card = parent

                        company = _hh_card_field(card, r"vacancy-serp__vacancy-employer|serp-item__employer")
                        location = _hh_card_field(card, r"vacancy-serp__vacancy-address|serp-item__address")
                        salary_text = _hh_card_field(card, r"^vacancy-serp__compensation$|^serp-item__compensation$")
                        salary = parse_salary_text(salary_text)

                        # ВАЖНО: добавляем в seen_ids ТОЛЬКО если вакансия прошла фильтр.
                        # Иначе при ослаблении фильтров ранее отсечённые вакансии
                        # никогда не вернутся — баг с «застрявшими» ID
                        # (см. кейс hh_133460509: BI / Data Analyst, Halyk).
                        if not is_relevant(title, company, "", location):
                            continue

                        existing_ids.add(jid)
                        existing_links.add(url_v)

                        new_rows.append({
                            "priority": city_priority(location),
                            "row": build_row(
                                cmap, date=today, source="HH.kz", title=title,
                                company=company, location=location, fmt="",
                                salary=fmt_salary(salary), link=url_v, jid=jid,
                            )
                        })

                    time.sleep(0.5)

                except Exception as e:
                    print(f"    ⚠️  hh.kz ({query} / {area['name']} / стр.{page}): {e}")

    new_rows.sort(key=lambda x: x["priority"])
    return [r["row"] for r in new_rows]

# ─── LinkedIn через Gmail API ─────────────────────────────────────────────────

def _get_email_html(msg: dict) -> str:
    """Извлекает HTML-тело письма из объекта Gmail API."""
    def _find_html(part):
        if part.get("mimeType") == "text/html":
            data = part.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
        for sub in part.get("parts", []):
            result = _find_html(sub)
            if result:
                return result
        return ""
    return _find_html(msg.get("payload", {}))


def _parse_linkedin_html(html: str) -> list:
    """Парсит HTML письма LinkedIn Job Alert, возвращает список вакансий."""
    from urllib.parse import unquote

    soup = BeautifulSoup(html, "html.parser")

    # Ловим ID вакансии в любой форме (в т.ч. URL-encoded внутри трекеров)
    job_url_re = re.compile(
        r"linkedin\.com(?:/|%2F)(?:comm(?:/|%2F))?jobs(?:/|%2F)view(?:/|%2F)(\d+)",
        re.IGNORECASE,
    )

    bad_titles = {
        "view job", "apply", "see more", "view", "unsubscribe",
        "see all jobs", "see all", "view all", "показать ещё",
        "все вакансии", "откликнуться", "смотреть",
    }

    # Собираем все анкоры, группируя по job_id
    by_id: dict = {}  # job_id -> {title, anchor}
    for a in soup.find_all("a", href=True):
        href = unquote(a["href"])
        m = job_url_re.search(href)
        if not m:
            continue
        job_id = f"li_{m.group(1)}"
        raw_id = m.group(1)

        text = a.get_text(separator=" ", strip=True)

        # Отбираем лучший title: самый длинный, непустой, не служебный
        existing = by_id.get(job_id)
        is_better = False
        if existing is None:
            is_better = True
        else:
            cur_bad = (not text) or text.lower() in bad_titles
            old_bad = (not existing["title"]) or existing["title"].lower() in bad_titles
            if old_bad and not cur_bad:
                is_better = True
            elif (not cur_bad) and len(text) > len(existing["title"]):
                is_better = True

        if is_better:
            by_id[job_id] = {"title": text, "anchor": a, "raw_id": raw_id}

    jobs = []
    for job_id, data in by_id.items():
        title = data["title"]
        anchor = data["anchor"]
        raw_id = data["raw_id"]

        # Если всё что нашлось — это служебная кнопка, пытаемся достать
        # нормальный заголовок из ближайшего <img alt="..."> или родителя
        if not title or title.lower() in bad_titles:
            container = anchor.parent
            found = ""
            for _ in range(5):
                if container is None:
                    break
                # Сначала ищем <img alt>
                img = container.find("img", alt=True)
                if img and img.get("alt", "").strip():
                    found = img["alt"].strip()
                    break
                # Затем текст контейнера
                txt = container.get_text(separator=" ", strip=True)
                if txt and len(txt) > 4:
                    found = txt[:200]
                    break
                container = container.parent
            if found:
                title = found

        if not title:
            continue

        # Ищем компанию и локацию в окружении
        company = location = ""
        container = anchor.parent
        for _ in range(5):
            if container is None:
                break
            candidates = []
            for tag in container.find_all(["span", "p", "div", "td"], recursive=False):
                t = tag.get_text(strip=True)
                if t and t != title and len(t) > 1:
                    candidates.append(t)
            if candidates:
                company  = candidates[0] if len(candidates) >= 1 else ""
                location = candidates[1] if len(candidates) >= 2 else ""
                if company:
                    break
            container = container.parent

        jobs.append({
            "id":       job_id,
            "title":    title,
            "company":  company,
            "location": location,
            "url":      f"https://www.linkedin.com/jobs/view/{raw_id}",
        })

    return jobs


def fetch_linkedin_from_gmail(creds, existing_ids: set, existing_links: set, cmap: dict) -> list:
    """Читает LinkedIn job alert письма из Gmail напрямую через API."""
    try:
        service = build("gmail", "v1", credentials=creds)
    except Exception as e:
        print(f"  ⚠️  Gmail API недоступен: {e}")
        return []

    # LinkedIn отправляет job-алерты с разных адресов — ловим всё от домена
    gmail_query = "from:linkedin.com newer_than:2d"
    try:
        result = service.users().messages().list(
            userId="me",
            q=gmail_query,
            maxResults=50,
        ).execute()
    except Exception as e:
        print(f"  ⚠️  Gmail поиск не удался: {e}")
        return []

    messages = result.get("messages", [])
    print(f"    📧 Найдено писем от LinkedIn: {len(messages)}")
    if not messages:
        return []

    today = datetime.now().strftime("%Y-%m-%d")
    raw_jobs: list[dict] = []
    seen_jids: set = set()

    html_count = 0
    debug_dumped = False
    for ref in messages:
        try:
            msg = service.users().messages().get(
                userId="me", id=ref["id"], format="full"
            ).execute()
            html = _get_email_html(msg)
            if not html:
                continue
            html_count += 1

            # Дампим первые 10 href'ов из первого письма с HTML, чтобы понять формат
            if not debug_dumped:
                debug_dumped = True
                try:
                    dbg_soup = BeautifulSoup(html, "html.parser")
                    hrefs = [a.get("href", "") for a in dbg_soup.find_all("a", href=True)]
                    print(f"    🐛 Письмо с HTML, всего <a>: {len(hrefs)}")
                    for i, h in enumerate(hrefs[:10]):
                        print(f"    🐛 href[{i}]: {h[:200]}")
                    # Также ищем упоминания 'jobs/view' в сыром HTML
                    raw_hits = re.findall(r"jobs[/%]2?[Ff]?view[/%]2?[Ff]?\d+", html)[:5]
                    print(f"    🐛 Сырые упоминания jobs/view: {raw_hits}")
                except Exception as de:
                    print(f"    🐛 debug dump error: {de}")

            for job in _parse_linkedin_html(html):
                if job["id"] not in seen_jids:
                    seen_jids.add(job["id"])
                    raw_jobs.append(job)
        except Exception as e:
            print(f"  ⚠️  Gmail письмо {ref['id']}: {e}")

    print(f"    📨 Писем с HTML телом: {html_count}")
    print(f"    📬 Распарсено вакансий из писем: {len(raw_jobs)}")

    new_rows = []
    filtered_out = 0
    already_seen = 0
    for job in raw_jobs:
        jid = job["id"]
        url = job["url"].split("?")[0]
        if jid in existing_ids or url in existing_links:
            already_seen += 1
            continue
        if not is_relevant(job["title"], job["company"], "", job["location"]):
            filtered_out += 1
            # Не пишем в seen_ids — чтобы при ослаблении фильтров
            # вакансия могла вернуться (см. аналогичный фикс в fetch_hh)
            continue
        existing_ids.add(jid)
        existing_links.add(url)
        new_rows.append({
            "priority": city_priority(job["location"]),
            "row": build_row(
                cmap, date=today, source="LinkedIn", title=job["title"],
                company=job["company"], location=job["location"],
                fmt="Удалённо", salary="", link=url, jid=jid,
            )
        })

    print(f"    🔎 Диагностика LinkedIn: "
          f"уже в базе={already_seen}, отфильтровано={filtered_out}, "
          f"новых={len(new_rows)}")

    new_rows.sort(key=lambda x: x["priority"])
    return [r["row"] for r in new_rows]

# ─── Telegram уведомление ─────────────────────────────────────────────────────

def _tg_escape(text: str) -> str:
    """Экранирует спецсимволы для MarkdownV2."""
    return re.sub(r"[_*\[\]()~`>#+=|{}.!-]", lambda m: "\\" + m.group(), text)


def _tg_send(text: str):
    """
    Отправляет сообщение в Telegram. При ошибке 400 (обычно — MarkdownV2
    парсер споткнулся о нестандартный символ в названии/компании) делает
    fallback на plain text без parse_mode, чтобы уведомление точно дошло.
    Раньше падали из-за конструкций вроде `__` (пустая company обрамляется
    одиночными `_` → две `_` подряд → Telegram читает как underline без
    закрытия) — теперь даже если такое случится, юзер всё равно получит
    сообщение, просто без курсива/ссылок.
    """
    api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(api, json={
            "chat_id":                  TELEGRAM_CHAT_ID,
            "text":                     text,
            "parse_mode":               "MarkdownV2",
            "disable_web_page_preview": True,
        }, timeout=10)
        if resp.status_code == 200:
            return

        print(f"  ⚠️  Telegram {resp.status_code}: {resp.text[:200]}")

        # Fallback: 400 = парсер MarkdownV2 не справился с разметкой.
        # Раздеваем текст до plain (убираем экранирование `\X` → `X`)
        # и шлём без parse_mode.
        if resp.status_code == 400:
            plain = re.sub(r"\\(.)", r"\1", text)
            resp2 = requests.post(api, json={
                "chat_id":                  TELEGRAM_CHAT_ID,
                "text":                     plain,
                "disable_web_page_preview": True,
            }, timeout=10)
            if resp2.status_code == 200:
                print("  ✅  Telegram fallback (plain text) — успешно")
            else:
                print(f"  ⚠️  Telegram fallback тоже упал: {resp2.status_code}: {resp2.text[:200]}")
    except Exception as e:
        print(f"  ⚠️  Telegram: {e}")


def notify_telegram(new_rows: list, cmap: dict):
    """Уведомление о новых вакансиях."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    if not new_rows:
        return

    title_idx    = cmap["title"] - 1
    company_idx  = cmap["company"] - 1
    location_idx = cmap["location"] - 1
    format_idx   = cmap["format"] - 1
    link_idx     = cmap["link"] - 1

    lines = [f"🔍 *Новые вакансии для Ерке* — {len(new_rows)} шт\\.\n"]
    for row in new_rows[:10]:
        # Все текстовые поля обязательно экранируем — иначе одиночный
        # '_' или '(' в названии вакансии/локации валит весь Telegram-запрос.
        title    = _tg_escape(row[title_idx])
        company  = _tg_escape(row[company_idx])
        location = _tg_escape(row[location_idx])
        fmt      = _tg_escape(row[format_idx]) if row[format_idx] else ""
        # В URL внутри [...](URL) экранируем только закрывающую скобку
        url      = (row[link_idx] or "").replace(")", "\\)")
        lines.append(
            f"💼 [{title}]({url})\n   _{company}_ · {location}" +
            (f" · {fmt}" if fmt else "")
        )
    if len(new_rows) > 10:
        lines.append(f"\n_\\.\\.\\. и ещё {_tg_escape(str(len(new_rows) - 10))}_")

    _tg_send("\n".join(lines))


def _probe_hh() -> dict:
    """
    Пробный запрос к hh.kz/search/vacancy. Раньше дёргали api.hh.ru,
    но он закрыт за DDoS-Guard с весны 2026. Веб-страница доступна.
    Возвращает {ok, code, detail}.
    """
    try:
        r = requests.get(
            "https://hh.kz/search/vacancy",
            params={"text": "Data Analyst", "area": 40, "items_on_page": 5},
            headers=HH_BROWSER_HEADERS, timeout=12, allow_redirects=True,
        )
    except Exception as e:
        return {"ok": False, "code": "NET", "detail": str(e)[:80]}
    if r.status_code != 200:
        server = r.headers.get("server", "")
        marker = f" via {server}" if server else ""
        return {"ok": False, "code": str(r.status_code), "detail": f"blocked{marker}"}
    # Считаем количество SERP-карточек, чтобы убедиться что страница рабочая, а не заглушка
    try:
        soup = BeautifulSoup(r.text, "html.parser")
        n = len(soup.select('a[data-qa="serp-item__title"]'))
    except Exception:
        n = -1
    return {"ok": True, "code": "200", "detail": f"items={n}"}


def _probe_gmail(creds) -> dict:
    """Проверка Gmail-токена + счётчик LinkedIn-алёртов за 48ч."""
    try:
        service = build("gmail", "v1", credentials=creds)
        service.users().getProfile(userId="me").execute()
    except Exception as e:
        msg = str(e)
        if "invalid_grant" in msg or "RefreshError" in msg:
            return {"ok": False, "code": "TOKEN", "detail": "истёк, нужен новый token.json", "linkedin_count": None}
        return {"ok": False, "code": "ERR", "detail": str(e)[:80], "linkedin_count": None}

    li_count = None
    try:
        result = service.users().messages().list(
            userId="me", q="from:linkedin.com newer_than:2d", maxResults=50,
        ).execute()
        li_count = len(result.get("messages", []))
    except Exception as e:
        return {"ok": True, "code": "200", "detail": "профиль ok, поиск писем упал",
                "linkedin_count": None, "li_error": str(e)[:60]}
    return {"ok": True, "code": "200", "detail": "ok", "linkedin_count": li_count}


def _last_sheet_date(ws) -> str:
    """Возвращает максимальную дату из колонки A (без заголовка)."""
    try:
        col_a = ws.col_values(1)[1:]  # без заголовка
        dates = [d for d in col_a if d and re.match(r"^\d{4}-\d{2}-\d{2}$", d)]
        return max(dates) if dates else "—"
    except Exception:
        return "?"


def status_telegram(total: int, sheet_url: str, hh: dict, gmail: dict, last_date: str):
    """
    Health-check статус: реально проверяет HH API, Gmail-токен,
    наличие LinkedIn-алёртов и свежесть таблицы.
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    e = _tg_escape
    ALMATY_TZ = timezone(timedelta(hours=5))
    now_str = e(datetime.now(ALMATY_TZ).strftime("%d.%m %H:%M"))
    base_link = f"[таблице]({sheet_url})" if sheet_url else "таблице"

    # ── HH строка
    if hh["ok"]:
        hh_line = f"HH API: ✅ 200 \\({e(hh['detail'])}\\)"
    else:
        hh_line = f"HH API: ❌ {e(hh['code'])} — {e(hh['detail'])}"

    # ── Gmail / LinkedIn строки
    if gmail["ok"]:
        gmail_line = "Gmail token: ✅"
        li_n = gmail.get("linkedin_count")
        if li_n is None:
            li_line = f"LinkedIn alerts \\(48ч\\): ⚠️ {e(gmail.get('li_error', 'ошибка поиска'))}"
        elif li_n == 0:
            li_line = "LinkedIn alerts \\(48ч\\): ⚠️ 0 писем \\(проверь подписку/спам\\)"
        else:
            li_line = f"LinkedIn alerts \\(48ч\\): ✅ {li_n} писем"
    else:
        gmail_line = f"Gmail token: ❌ {e(gmail['detail'])}"
        li_line = "LinkedIn alerts \\(48ч\\): ⏭ пропущено"

    # ── Sheet строка
    sheet_line = f"Таблица: *{e(str(total))}* вак\\., последняя {e(last_date)}"

    # ── Заголовок зависит от наличия проблем
    has_problem = (not hh["ok"]) or (not gmail["ok"]) or (gmail.get("linkedin_count") == 0)
    header = "⚠️ *Статус — есть проблемы*" if has_problem else "📊 *Статус*"

    text = (
        f"{header} — {now_str}\n"
        f"{hh_line}\n"
        f"{gmail_line}\n"
        f"{li_line}\n"
        f"{sheet_line}\n"
        f"📋 {base_link}"
    )
    _tg_send(text)

# ─── Основная функция ─────────────────────────────────────────────────────────

def main():
    print(f"\n{'─'*58}")
    print(f"  Job Search Fetcher — {datetime.now():%Y-%m-%d %H:%M}")
    if RESET_SHEET:
        print("  ⚠️  Режим сброса: таблица будет очищена")
    if STATUS_ONLY:
        print("  ℹ️  Режим: только статус-отчёт")
    print(f"{'─'*58}")

    print("  Подключение к Google...")
    gc, creds = authorize()
    sh, ws = get_sheet(gc)
    sheet_url = f"https://docs.google.com/spreadsheets/d/{sh.id}"

    # ── Режим только статуса (health-check) ──────────────────────
    if STATUS_ONLY:
        total = len(ws.get_all_values()) - 1
        print(f"  Всего строк: {total}")

        print("  Пробую HH API...")
        hh = _probe_hh()
        print(f"    HH: {hh}")

        print("  Проверяю Gmail-токен и LinkedIn-алёрты...")
        gmail = _probe_gmail(creds)
        print(f"    Gmail: {gmail}")

        last_date = _last_sheet_date(ws)
        print(f"  Последняя дата в таблице: {last_date}")

        status_telegram(total, sheet_url, hh, gmail, last_date)
        print(f"{'─'*58}\n")
        return

    # ── Обычный поиск ─────────────────────────────────────────────
    cmap = get_column_map(ws)

    print("  Загружаем список уже известных вакансий...")
    existing_ids = load_seen_ids(ws, cmap)
    existing_links = load_seen_links(ws, cmap)
    print(f"  Уже в базе: {len(existing_ids)} (по id), {len(existing_links)} (по ссылке)")

    print("  Поиск на HH.kz...")
    hh_rows = fetch_hh(existing_ids, existing_links, cmap)
    print(f"  HH.kz новых: {len(hh_rows)}")

    print("  LinkedIn (из Gmail)...")
    li_ok = True
    try:
        li_rows = fetch_linkedin_from_gmail(creds, existing_ids, existing_links, cmap)
    except Exception as e:
        print(f"  ⚠️  LinkedIn ошибка: {e}")
        li_rows = []
        li_ok = False
    print(f"  LinkedIn новых: {len(li_rows)}")

    all_new = hh_rows + li_rows
    print(f"  Итого новых вакансий: {len(all_new)}")

    if all_new:
        ws.append_rows(all_new, value_input_option="USER_ENTERED")
        print(f"  ✅ Добавлено в таблицу: {len(all_new)}")
        notify_telegram(all_new, cmap)

    save_seen_ids(existing_ids)

    total = len(ws.get_all_values()) - 1
    print(f"\n  📊 Таблица: {sheet_url}")
    print(f"  Всего строк: {total}")
    print(f"{'─'*58}\n")


if __name__ == "__main__":
    main()
