#!/usr/bin/env python3
"""
Сверка таблицы "Вакансии" — без браузера, напрямую через Google Sheets API.

Делает два дела:
1. Находит и убирает дубликаты вакансий (по hh-ID в скрытой колонке "Ссылка"/J).
   Если у вакансии несколько строк — оставляет ту, где заполнено больше
   колонок отклика/собеседования (K-O), остальные удаляет.
2. Если вакансия отслеживается (K "Отлик" = "Да"), но "Результат" (N) пустой,
   а с даты отклика (H, либо A если H пусто) прошло больше 7 дней —
   ставит в "Результат" значение "Отклик не просмотрен" (тот же лейбл,
   что уже считает формула на вкладке "Конверсия", так что отчёт не ломается).

Запуск:
    python3 reconcile_sheet.py            # dry-run — только показать, что найдено
    python3 reconcile_sheet.py --apply    # применить изменения
"""
import os
import sys
from datetime import datetime, timedelta

import gspread
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

APPLY = "--apply" in sys.argv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
SPREADSHEET_NAME = "Job Search — Yerke 2026"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/gmail.readonly",
]

STALE_DAYS = 7
STALE_LABEL = "Отклик не просмотрен"


def authorize():
    creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return gspread.authorize(creds)


def parse_date(s: str):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def main():
    gc = authorize()
    sh = gc.open(SPREADSHEET_NAME)
    ws = sh.worksheet("Вакансии")

    rows = ws.get_all_values()
    if len(rows) < 2:
        print("Таблица пустая.")
        return

    header = rows[0]
    print(f"Заголовок ({len(header)} колонок): {header}")

    # Индексы колонок по текущей живой структуре листа "Вакансии":
    # A Дата, B Источник, C Должность, D Компания, E Локация, F Формат,
    # G Зарплата, H Дата отклика, I Ссылка(видимая), J Ссылка(скрытая=ID),
    # K Отлик, L Собеседование с HR, M Тех.задание, N Результат, O Заметки
    IDX_DATE, IDX_APPLY_DATE, IDX_ID, IDX_OTKLIK, IDX_RESULT = 0, 7, 9, 10, 13

    data = rows[1:]
    n_cols = max(len(header), 15)

    def cell(r, i):
        return r[i] if i < len(r) else ""

    # ─── 1. Поиск дубликатов по ID (колонка J) ──────────────────────────────
    groups = {}
    for idx, r in enumerate(data):
        jid = cell(r, IDX_ID).strip()
        if not jid:
            continue
        groups.setdefault(jid, []).append(idx)

    dup_groups = {jid: idxs for jid, idxs in groups.items() if len(idxs) > 1}

    to_delete_rownums = []  # 1-индексированные номера строк листа (с учётом заголовка)
    print(f"\n=== Дубликаты ===")
    if not dup_groups:
        print("Дубликатов по ID не найдено.")
    for jid, idxs in dup_groups.items():
        # "богатство" строки = кол-во непустых ячеек в K..O
        def richness(i):
            r = data[i]
            return sum(1 for c in range(IDX_OTKLIK, IDX_OTKLIK + 5) if cell(r, c).strip())

        idxs_sorted = sorted(idxs, key=richness, reverse=True)
        keep = idxs_sorted[0]
        drop = idxs_sorted[1:]
        title = cell(data[keep], 2)
        company = cell(data[keep], 3)
        print(f"  ID={jid} | {title} | {company} — строк: {len(idxs)}, оставляем строку листа {keep+2}, удаляем {[d+2 for d in drop]}")
        for d in drop:
            to_delete_rownums.append(d + 2)  # +2: +1 на заголовок, +1 на 1-индексацию

    # ─── 2. Просроченные отклики без результата ─────────────────────────────
    today = datetime.now()
    to_update = []  # (row_number, value)
    print(f"\n=== Просроченные отклики (>{STALE_DAYS} дней без результата) ===")
    found_stale = 0
    deleted_set = set(to_delete_rownums)
    for idx, r in enumerate(data):
        rownum = idx + 2
        if rownum in deleted_set:
            continue  # эту строку всё равно удалим как дубликат
        otklik = cell(r, IDX_OTKLIK).strip()
        result = cell(r, IDX_RESULT).strip()
        if otklik != "Да" or result:
            continue
        d = parse_date(cell(r, IDX_APPLY_DATE)) or parse_date(cell(r, IDX_DATE))
        if not d:
            continue
        if (today - d).days > STALE_DAYS:
            found_stale += 1
            title = cell(r, 2)
            company = cell(r, 3)
            print(f"  Строка {rownum}: {title} | {company} — отклик {d.date()}, {(today-d).days} дней без результата → '{STALE_LABEL}'")
            to_update.append((rownum, STALE_LABEL))
    if not found_stale:
        print("Таких не найдено.")

    # ─── Применение ──────────────────────────────────────────────────────────
    print(f"\n=== Итог ===")
    print(f"Дублирующих строк к удалению: {len(to_delete_rownums)}")
    print(f"Строк к обновлению статуса: {len(to_update)}")

    if not APPLY:
        print("\nDry-run. Чтобы применить изменения, запусти с флагом --apply")
        return

    # Удаляем дубликаты — от больших номеров строк к меньшим, чтобы не сбить индексы
    for rownum in sorted(set(to_delete_rownums), reverse=True):
        ws.delete_rows(rownum)
        print(f"  ❌ Удалена строка {rownum}")

    # Обновляем статус (колонка N = 14-я)
    if to_update:
        col_letter = "N"
        requests_batch = [
            {"range": f"{col_letter}{rownum}", "values": [[value]]}
            for rownum, value in to_update
        ]
        ws.batch_update(requests_batch, value_input_option="RAW")
        print(f"  ✏️  Обновлено {len(to_update)} строк в колонке {col_letter}")

    print("\n✅ Готово.")


if __name__ == "__main__":
    main()
