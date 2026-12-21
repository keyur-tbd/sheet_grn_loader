#!/usr/bin/env python3
"""Load the plant HR team's "Shift Schedule" Google Sheet -- people required, asked for and present -- for Birbal's
Plant > Manpower (migration 560).

Three tabs, taken by their tab id, so renaming one does not matter:

  * "Manpower requirement": months side by side, days down. Each day is a stack of blocks titled Requirement Overall, Labour
    Requirement (Yash), Labour Requirement Paresh and Present, each with three shift rows by department; the company roll stands
    at the top of the month's columns. -> public.plant_manpower_req, plant_manpower_day.
      - The FIRST block of a kind counts for a date. Until July 2026 a second "Labour Requirement Paresh" block holds who came,
        and a few dates are typed twice; the number of requirement blocks is kept so the board can list those days.
      - Only a block titled exactly "Present" (December 2026 on) covers all staff. "Present Labour" is contractors only: not read.
      - The sheet's own labour figure is stored to compare, never used: several cells subtract the wrong row.
  * "Daily Attendance Injury record", columns A to E only: Date, Company, Yash, Prisha (= Paresh), Total under a month title.
    -> public.plant_manpower_attendance. The injury record beside it names people and is never requested.
  * "shift wise manpowar", columns A to G only: Yash and Prisha by shift. -> public.plant_manpower_shift. The team reuses this
    tab, so a month that has left it stays in the table.

A month found in the sheet replaces that month. A month that suddenly has fewer than half the days already held is left alone
and reported: somebody is probably rebuilding the tab.

This repository is public: the log says how many days, never how many people.

Environment: SUPABASE_DB_URL (+ SUPABASE_DB_SSLMODE / SUPABASE_DB_SSLROOTCERT), CWO_TOKEN_JSON (birbal@'s Drive token),
MANPOWER_SHEET_ID (default: the FY 27 file).

    python manpower_loader.py --dry-run     # read + check, write nothing
    python manpower_loader.py
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import sys

from psycopg2.extras import execute_values

from cwo_loader import connect, google, norm, num, with_retry

DEFAULT_SHEET = '1BsCzVad_9xBsjWAe1H3CH0nHGNDa9lN3HLvdYKDoa_w'
TABS = {'req': (0, ''), 'attendance': (2119261302, '!A:E'), 'shift': (742577597, '!A:G')}
START = dt.date(2026, 6, 1)                 # the attendance starts here; earlier requirements have nothing to be compared with
DEPTS = ['Production', 'Packing', 'Hygiene', 'QC', 'Store', 'Garden', 'Dispatch', 'Engineering']
HEADS = [('production',), ('packing',), ('hygine', 'hygiene'), ('qc',), ('store',), ('garden',), ('dispatch',), ('eng.', 'eng')]
MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}
MONTHS['otc'] = 10                          # as typed on the shift tab
DATE_RE = re.compile(r'^(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{4})$')
MONTH_RE = re.compile(r"^([A-Za-z]{3})[A-Za-z]*\W*(\d{4}|\d{2})$")
SHIFT_RE = re.compile(r'^([123])\s*(?:st|nd|rd)$', re.I)

log = logging.getLogger('manpower')


class Refused(Exception):
    """The sheet does not look as expected; nothing is written."""


def at(grid, r, c):
    return norm(grid[r][c]) if 0 <= r < len(grid) and 0 <= c < len(grid[r]) else ''


def day_of(text):
    m = DATE_RE.match(text)
    if not m:
        return None
    try:
        return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def month_of(text):
    m = MONTH_RE.match(text)
    k = m and MONTHS.get(m.group(1).lower())
    if not k:
        return None
    y = int(m.group(2))
    return dt.date(y + 2000 if y < 100 else y, k, 1)


def kind_of(title):
    t = title.lower()
    if t.startswith('requirement overall'):
        return None if t.endswith('company') else 'required'
    if t == 'present':
        return 'present'
    if t.startswith('labour requirement'):
        return 'paresh' if 'paresh' in t else 'labour'
    return None


def shift_rows(grid, r, c):
    """{shift: [8 numbers or None]} from the three rows under a header row at r, whose departments start at c + 1"""
    heads = [at(grid, r, c + 1 + j).lower() for j in range(len(DEPTS))]
    if not all(h in names for h, names in zip(heads, HEADS)):
        return None
    out = {}
    for i in range(1, 4):
        m = SHIFT_RE.match(at(grid, r + i, c))
        if not m:
            return None
        out[int(m.group(1))] = [num(at(grid, r + i, c + 1 + j)) for j in range(len(DEPTS))]
    return out if len(out) == 3 else None


def parse_requirement(grid):
    """({day: {'required'|'paresh'|'present': {shift: [..]}, 'roll':, 'labour': total, 'blocks': n}}, blocks not understood)"""
    days, odd = {}, 0
    width = max((len(r) for r in grid), default=0)
    for c in range(width):
        roll = None
        for r in range(5, len(grid)):
            day = day_of(at(grid, r, c))
            if not day or day < START:
                continue
            kind = kind_of(at(grid, r, c + 1))
            if not kind:
                continue
            rows = shift_rows(grid, r + 1, c)
            if rows is None:
                odd += 1
                continue
            if roll is None:
                roll = shift_rows(grid, 1, c)
                if roll is None:
                    raise Refused(f'no company roll over the block of {day}')
            d = days.setdefault(day, {'blocks': 0})
            if kind == 'required':
                d['blocks'] += 1
            if kind in d:
                continue
            if kind == 'labour':
                d[kind] = sum(v or 0 for s in rows.values() for v in s)
            else:
                d[kind] = rows
            if kind == 'required':
                d['roll'] = roll
    return {k: v for k, v in days.items() if 'required' in v}, odd


def requirement_rows(days):
    out = []
    for day, d in sorted(days.items()):
        paresh, present = d.get('paresh') or {}, d.get('present') or {}
        for s in (1, 2, 3):
            here = present.get(s) or [None] * len(DEPTS)
            filled = any(v is not None for v in here)        # a shift not filled in is unknown, not nobody
            for j, dept in enumerate(DEPTS):
                out.append((day, s, dept, d['required'][s][j] or 0, d['roll'][s][j] or 0, (paresh.get(s) or [0] * 8)[j] or 0,
                            (here[j] or 0) if filled else None))
    return out


def month_table(grid):
    """(month's first day, day number, row index) for every dated row under a month title"""
    month = None
    for r in range(len(grid)):
        titles = [m for m in (month_of(at(grid, r, c)) for c in range(2)) if m]
        if titles:
            month = titles[0]
            continue
        a = at(grid, r, 0)
        if month and re.fullmatch(r'\d{1,2}', a):
            try:
                yield month, month.replace(day=int(a)), r
            except ValueError:                               # the 31st of a 30-day month: the template's spare row
                continue


def parse_attendance(grid):
    heads = [r for r in range(len(grid)) if at(grid, r, 0).lower() == 'date']
    if not heads:
        raise Refused('no Date row on the attendance tab')
    for r in heads:
        if [at(grid, r, c).lower() for c in range(1, 4)] != ['company', 'yash', 'prisha']:
            raise Refused('the attendance columns are not Company, Yash, Prisha')
    out, half = {}, 0
    for _, day, r in month_table(grid):
        v = [num(at(grid, r, c)) for c in (1, 2, 3)]
        if day < START or all(x is None for x in v):
            continue
        if any(x is None for x in v):                        # one party not in yet: the day is not complete
            half += 1
            continue
        if day in out:
            raise Refused(f'{day} is on the attendance tab twice')
        out[day] = tuple(v)
    return out, half


def parse_shifts(grid):
    out = {}
    for _, day, r in month_table(grid):
        v = [num(at(grid, r, c)) for c in range(1, 7)]
        if day < START or all(x is None for x in v):
            continue
        for s in (1, 2, 3):
            out[(day, s)] = (v[2 * s - 2], v[2 * s - 1])
    return out


def check_shift_heads(grid):
    rows = [r for r in range(len(grid)) if at(grid, r, 1).lower().startswith('yash')]
    if not rows:
        raise Refused('no Yash / Prisha row on the shift tab')
    for r in rows:
        if [at(grid, r, c).lower()[:4] for c in range(1, 7)] != ['yash', 'pris'] * 3:
            raise Refused('the shift tab columns are not Yash, Prisha for three shifts')


def read(sheets, sheet_id):
    meta = with_retry(sheets.spreadsheets().get(spreadsheetId=sheet_id, fields='sheets(properties(sheetId,title))'), 'tab list')
    titles = {s['properties']['sheetId']: s['properties']['title'] for s in meta['sheets']}
    gone = [k for k, (gid, _) in TABS.items() if gid not in titles]
    if gone:
        raise Refused(f'tab not found: {", ".join(gone)}')
    # as shown on screen: the dates and month titles are a mix of text and real dates, and all read the same that way
    got = with_retry(sheets.spreadsheets().values().batchGet(
        spreadsheetId=sheet_id, valueRenderOption='FORMATTED_VALUE',
        ranges=["'" + titles[gid].replace("'", "''") + "'" + cols for gid, cols in TABS.values()]), 'tabs')
    return {k: v.get('values', []) for k, v in zip(TABS, got['valueRanges'])}


def parse(grids):
    days, odd = parse_requirement(grids['req'])
    attendance, half = parse_attendance(grids['attendance'])
    check_shift_heads(grids['shift'])
    shifts = parse_shifts(grids['shift'])
    if not days or not attendance:
        raise Refused('no requirement or no attendance found')
    log.info('%d days of requirement (%d typed more than once, %d blocks not understood), %d of attendance (%d half filled), %d of shifts',
             len(days), sum(d['blocks'] > 1 for d in days.values()), odd, len(attendance), half, len({d for d, _ in shifts}))
    return {
        'plant_manpower_req': ('day, shift, dept, required, roll, paresh, present', requirement_rows(days)),
        'plant_manpower_day': ('day, sheet_labour, blocks', [(k, d.get('labour'), d['blocks']) for k, d in sorted(days.items())]),
        'plant_manpower_attendance': ('day, company, yash, paresh', [(k, *v) for k, v in sorted(attendance.items())]),
        'plant_manpower_shift': ('day, shift, yash, paresh', [(*k, *v) for k, v in sorted(shifts.items())]),
    }


def by_month(rows):
    out = {}
    for row in rows:
        out.setdefault(row[0].replace(day=1), []).append(row)
    return out


def write(cur, tables):
    """rows written; months that shrank to under half are left as they were"""
    n, kept = 0, 0
    for name, (cols, rows) in tables.items():
        for month, part in by_month(rows).items():
            end = (month + dt.timedelta(days=32)).replace(day=1)
            cur.execute(f'select count(distinct day) from public.{name} where day >= %s and day < %s', (month, end))
            held = cur.fetchone()[0]
            if len({r[0] for r in part}) * 2 < held:
                kept += 1
                log.error('%s %s: under half the days already held are still in the sheet; left as it was', name, month.strftime('%b %Y'))
                continue
            cur.execute(f'delete from public.{name} where day >= %s and day < %s', (month, end))
            execute_values(cur, f'insert into public.{name} ({cols}) values %s', part, page_size=1000)
            n += len(part)
    return n, kept


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    _, sheets = google()
    try:
        tables = parse(read(sheets, os.environ.get('MANPOWER_SHEET_ID') or DEFAULT_SHEET))
    except Refused as e:
        log.error('refused: %s', e)
        return 1
    if args.dry_run:
        log.info('nothing written')
        return 0
    digest = hashlib.sha256(json.dumps(tables, default=str).encode()).hexdigest()

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("set statement_timeout = '120000'")
            cur.execute("select to_regclass('public.plant_manpower_meta')")
            if cur.fetchone()[0] is None:
                log.warning('Birbal migration 560 is not applied yet; nothing written')
                return 0
            cur.execute('select sheet_hash from public.plant_manpower_meta where id = 1 for update')
            if cur.fetchone()[0] == digest:
                cur.execute('update public.plant_manpower_meta set sheet_read_at = now() where id = 1')
                log.info('the sheet did not move')
            else:
                n, kept = write(cur, tables)
                cur.execute('update public.plant_manpower_meta set sheet_read_at = now(), sheet_moved_at = now(), sheet_hash = %s where id = 1',
                            (None if kept else digest,))
                cur.execute("""insert into public.workflow_logs (workflow, source, started_at, ended_at, status, details, rows_written, processed, created_at)
                               values (%s, %s, now(), now(), 'success', %s::jsonb, %s, %s, now())""",
                            ('sheet_grn_loader:plant_manpower', 'plant_manpower', json.dumps({'months_left_alone': kept}), n, n))
                log.info('%d rows written', n)
        conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
