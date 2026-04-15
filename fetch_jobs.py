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
from datetime import datetime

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
]

# ─── Регионы HH.kz ───────────────────────────────────────────────────────────
# remote_only=False → все форматы (для КЗ, где Ерке живёт)
# remote_only=True  → только удалёнка (для зарубежных регионов)

HH_AREAS = [
    {"id": 40,   "name": "Казахстан",   "priority": 1, "remote_only": False},
    {"id": 97,   "name": "Узбекистан",  "priority": 4, "remote_only": True},
    {"id": 28,   "name": "Грузия",      "priority": 5, "remote_only": True},
    {"id": 1563, "name": "Кипр",        "priority": 6, "remote_only": True},
    {"id": 1242, "name": "Испания",     "priority": 6, "remote_only": True},
    {"id": 1041, "name": "Сербия",      "priority": 6, "remote_only": True},
]

# ─── Приоритет городов ────────────────────────────────────────────────────────

def city_priority(location: str) -> int:
    loc = location.lower()
    if "алматы" in loc or "almaty" in loc:
        return 1
    if "астана" in loc or "astana" in loc or "нур-султан" in loc:
        return 2
    if any(x in loc for x in ["казахстан", "kazakhstan"]):
        return 3
    if any(x in loc for x in ["узбекистан", "ташкент", "tashkent"]):
        return 4
    if any(x in loc for x in ["грузия", "тбилиси", "tbilisi", "georgia"]):
        return 5
    return 6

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

# ─── Исключить iGaming ────────────────────────────────────────────────────────

IGAMING_KEYWORDS = [
    "casino", "казино", "gambling", "igaming", "i-gaming",
    "betting", "ставки", "букмекер", "bookie", "sportsbook",
    "slots", "poker", "покер", "лотере", "lottery",
    "1xbet", "mostbet", "betmaster", "betwinner", "melbet",
    "pin-up", "pinup", "1win", "fаvbet", "favbet",
]

# ─── Колонки таблицы ──────────────────────────────────────────────────────────

HEADERS = [
    "📅 Дата", "🌐 Источник", "💼 Должность", "🏢 Компания",
    "📍 Локация", "🔄 Формат", "💰 Зарплата", "🔖 Статус",
    "📨 Дата отклика", "📝 Заметки", "🔗 Ссылка", "_id",
]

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

    for kw in IGAMING_KEYWORDS:
        if kw in company_l or kw in snippet_l:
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
        ws.append_row(HEADERS[:11], value_input_option="RAW")
        ws.freeze(rows=1)
        _format_header(sh, ws)

    return sh, ws


def _format_header(sh, ws):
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
                          "startIndex": 11, "endIndex": 12},
                "properties": {"hiddenByUser": True},
                "fields": "hiddenByUser",
            }
        }]})
    except Exception:
        pass

# ─── Seen IDs ─────────────────────────────────────────────────────────────────

def load_seen_ids(ws) -> set:
    """Загружаем ID из локального кэша + из колонки K таблицы."""
    ids = set()
    if os.path.exists(IDS_FILE):
        with open(IDS_FILE) as f:
            ids.update(json.load(f))
    try:
        col_k = ws.col_values(12)
        ids.update(v for v in col_k[1:] if v)
    except Exception:
        pass
    return ids


def save_seen_ids(ids: set):
    with open(IDS_FILE, "w") as f:
        json.dump(list(ids), f)

# ─── Фильтр зарплаты ─────────────────────────────────────────────────────────

MIN_SALARY_KZT = 800_000
MIN_SALARY_USD = 1_600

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

def fetch_hh(existing_ids: set) -> list:
    headers_http = {"User-Agent": "JobTracker/1.0 (yerke.salmurza@gmail.com)"}
    new_rows = []
    today = datetime.now().strftime("%Y-%m-%d")

    for area in HH_AREAS:
        for query in SEARCH_QUERIES:
            for page in range(5):
                params = {
                    "text": query, "area": area["id"],
                    "per_page": 20, "page": page,
                    "search_field": "name", "order_by": "publication_time",
                }
                if area["remote_only"]:
                    params["schedule"] = "remote"

                try:
                    r = requests.get(
                        "https://api.hh.ru/vacancies",
                        params=params, headers=headers_http, timeout=12,
                    )
                    if r.status_code in (404, 400):
                        break
                    if r.status_code != 200:
                        break

                    items = r.json().get("items", [])
                    if not items:
                        break

                    for item in items:
                        jid = f"hh_{item['id']}"
                        if jid in existing_ids:
                            continue

                        title   = item.get("name", "")
                        company = item.get("employer", {}).get("name", "")
                        snippet_raw = item.get("snippet") or {}
                        snippet = re.sub(r"<[^>]+>", "", (
                            snippet_raw.get("requirement", "")
                            or snippet_raw.get("responsibility", "") or ""
                        ))

                        existing_ids.add(jid)
                        location = fmt_location(item)

                        if not is_relevant(title, company, snippet, location):
                            continue

                        if salary_too_low(item.get("salary")):
                            continue

                        new_rows.append({
                            "priority": city_priority(location),
                            "row": [
                                today, "HH.kz", title, company, location,
                                fmt_work_format(item), fmt_salary(item.get("salary")),
                                "🔵 Новая", "", "",
                                item.get("alternate_url", ""), jid,
                            ]
                        })

                    time.sleep(0.35)

                except Exception as e:
                    print(f"    ⚠️  HH ({query} / {area['name']} / стр.{page}): {e}")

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


def fetch_linkedin_from_gmail(creds, existing_ids: set) -> list:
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
        if jid in existing_ids:
            already_seen += 1
            continue
        if not is_relevant(job["title"], job["company"], "", job["location"]):
            filtered_out += 1
            existing_ids.add(jid)
            continue
        existing_ids.add(jid)
        new_rows.append({
            "priority": city_priority(job["location"]),
            "row": [
                today, "LinkedIn", job["title"], job["company"],
                job["location"], "Удалённо", "",
                "🔵 Новая", "", "", job["url"], jid,
            ]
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
    """Отправляет сообщение в Telegram."""
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id":                  TELEGRAM_CHAT_ID,
                "text":                     text,
                "parse_mode":               "MarkdownV2",
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if resp.status_code != 200:
            print(f"  ⚠️  Telegram {resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        print(f"  ⚠️  Telegram: {e}")


def notify_telegram(new_rows: list):
    """Уведомление о новых вакансиях."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    if not new_rows:
        return

    lines = [f"🔍 *Новые вакансии для Ерке* — {len(new_rows)} шт\\.\n"]
    for row in new_rows[:10]:
        title    = _tg_escape(row[2])
        company  = _tg_escape(row[3])
        location = row[4]
        fmt      = row[5]
        url      = row[10]
        lines.append(
            f"💼 [{title}]({url})\n   _{company}_ · {location}" +
            (f" · {fmt}" if fmt else "")
        )
    if len(new_rows) > 10:
        lines.append(f"\n_\\.\\.\\. и ещё {len(new_rows) - 10}_")

    _tg_send("\n".join(lines))


def status_telegram(total: int, hh_new: int, li_new: int, li_ok: bool, sheet_url: str = ""):
    """
    Статус-отчёт каждые 6 часов — даже если новых вакансий нет.
    Отправляется когда текущий час кратен 6 (0:00, 6:00, 12:00, 18:00).
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return

    now = datetime.now()

    hh_str = _tg_escape(str(hh_new))
    li_str = _tg_escape(str(li_new))
    total_str = _tg_escape(str(total))
    time_str = _tg_escape(now.strftime("%d.%m %H:%M"))
    li_status = "✅" if li_ok else "⚠️ недоступен"

    # Ссылка на таблицу — вшита в слово "базе"
    if sheet_url:
        base_link = f"[базе]({sheet_url})"
    else:
        base_link = "базе"

    if hh_new == 0 and li_new == 0:
        text = (
            f"📊 *Статус* — {time_str}\n"
            f"Новых вакансий нет\\.\n"
            f"В {base_link}: *{total_str}* вак\\. \\| "
            f"LinkedIn: {li_status}"
        )
    else:
        text = (
            f"📊 *Статус* — {time_str}\n"
            f"HH\\.kz: \\+{hh_str} \\| LinkedIn: \\+{li_str}\n"
            f"Всего в {base_link}: *{total_str}* вак\\. \\| "
            f"LinkedIn API: {li_status}"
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

    # ── Режим только статуса ──────────────────────────────────────
    if STATUS_ONLY:
        total = len(ws.get_all_values()) - 1
        print(f"  Всего строк: {total}")
        status_telegram(total, 0, 0, True, sheet_url)
        print(f"{'─'*58}\n")
        return

    # ── Обычный поиск ─────────────────────────────────────────────
    print("  Загружаем список уже известных вакансий...")
    existing_ids = load_seen_ids(ws)
    print(f"  Уже в базе: {len(existing_ids)}")

    print("  Поиск на HH.kz...")
    hh_rows = fetch_hh(existing_ids)
    print(f"  HH.kz новых: {len(hh_rows)}")

    print("  LinkedIn (из Gmail)...")
    li_ok = True
    try:
        li_rows = fetch_linkedin_from_gmail(creds, existing_ids)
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
        notify_telegram(all_new)

    save_seen_ids(existing_ids)

    total = len(ws.get_all_values()) - 1
    print(f"\n  📊 Таблица: {sheet_url}")
    print(f"  Всего строк: {total}")
    print(f"{'─'*58}\n")


if __name__ == "__main__":
    main()
