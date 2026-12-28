#!/usr/bin/env python3
"""The marketing team's "Media Plan 26- 27" sheet -> warehouse.pm_media_plan + pm_media_plan_month (Birbal migration 618).

One tab a month ("Dec 26 Per Vs AW"). From August a tab opens with a table of budget lines (Part / Platform / Budget split / Spend Type /
City) and then details each line by platform further down; July has a shorter form of it. April to June have no such table, so LEGACY
names the sections that make up their total. Rules:

  * The total at the top of the tab is the month's budget. Lines that do not add up to it are kept as they are and noted.
  * A quick-commerce line takes its platform split from the first unused split block, in sheet order, that adds up to it. With no such
    block the line is stored as "Not split".
  * A tab that cannot be read keeps the rows loaded before and fails the run, after the other tabs are written.

A new month needs no change here if its tab is named "<Month> <yy> Per Vs AW" and keeps the layout.

    python pm_budget_loader.py --dry-run     # read and print, write nothing
    python pm_budget_loader.py               # write the months that moved

Environment: SUPABASE_DB_URL (+ SUPABASE_DB_SSLMODE / SUPABASE_DB_SSLROOTCERT), GOOGLE_TOKEN_JSON, PM_BUDGET_SHEET_ID (next year's file).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys

SHEET_ID = os.environ.get('PM_BUDGET_SHEET_ID') or '1ymiTHdLs9ZP-oSKs1Ti6ZmMQScO8y_OzkFJZMtH4erc'
MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']
TAB = re.compile(r'^([a-z]{3})[a-z]*\.?\s*(\d{2})?\s+per vs aw$', re.I)
NAMED_TABS = {'april': dt.date(2026, 4, 1), 'may per vs aw': dt.date(2026, 5, 1)}   # the two tabs without a year
DEST = {'blinkit': 'Blinkit', 'instamart': 'Instamart', 'zepto': 'Zepto', 'flipkart': 'Flipkart',
        'bigbasket': 'Big Basket', 'big basket': 'Big Basket'}
QCOM = 'qcom'

# month -> (section label in the tab, line name, spend type)
LEGACY = {
    dt.date(2026, 4, 1): [('bau', 'Performance', 'BAU'), ('test', 'Performance', 'Test')],
    dt.date(2026, 5, 1): [('bau', 'Performance', 'BAU'), ('test', 'Performance', 'Test'),
                          ('awareness', 'Meta Ecom Platform Awareness', None)],
    dt.date(2026, 6, 1): [('bau', 'Performance', 'BAU'),
                          ('awareness with qcom 2 meta', 'Meta Ecom Platform Awareness', None),
                          ('meta awareness', 'TBD Awareness Meta', None),
                          ('google awareness', 'TBD Awareness Google', None)],
}
# June plans awareness two ways, each making the same total: the second is the one used (marketing team, 2026-12-28).
# August's detail has a Masthead its budget table does not list: it is inside the total (same answer), so it is not noted.
MASTHEAD_IN_TOTAL = {dt.date(2026, 8, 1)}


def text(v) -> str:
    return re.sub(r'\s+', ' ', str('' if v is None else v).replace('\xa0', ' ')).strip()


def norm(v) -> str:
    s = text(v).lower()
    for a, b in (('platfrom', 'platform'), ('awaerness', 'awareness')):
        s = s.replace(a, b)
    return s


def cell(row, j):
    return row[j] if 0 <= j < len(row) else None


def num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def lakh(v) -> str:
    return '₹' + f'{v / 1e5:.2f}'.rstrip('0').rstrip('.') + ' L'


def month_of(tab):
    name = text(tab).lower()
    if name in NAMED_TABS:
        return NAMED_TABS[name]
    m = TAB.match(name)
    if not m or not m.group(2) or m.group(1) not in MONTHS:
        return None
    return dt.date(2000 + int(m.group(2)), MONTHS.index(m.group(1)) + 1, 1)


def month_total(rows):
    for row in rows[:15]:
        for j, v in enumerate(row):
            if norm(v) == 'total budget' and num(cell(row, j + 1)) is not None:
                return num(cell(row, j + 1))
    return None


def sections(rows):
    """label -> amount, for every "<label> | Spend | <amount>" row; the first of a label wins."""
    out = {}
    for row in rows:
        amount = num(cell(row, 3))
        if norm(cell(row, 2)) == 'spend' and amount is not None and norm(cell(row, 1)):
            out.setdefault(norm(cell(row, 1)), amount)
    return out


def overview(rows):
    """The table of budget lines: [name, spend type, city, amount or None]; None when the tab has no such table."""
    for i, row in enumerate(rows):
        for j, v in enumerate(row):
            if j and norm(v) in ('budget split', 'budget') and norm(cell(row, j - 1)) == 'platform':
                out = []
                for r in rows[i + 1:]:
                    name = text(cell(r, j - 1))
                    if not name or norm(name) == 'total':
                        return out
                    extra = [text(x) if isinstance(x, str) and text(x) else None for x in (cell(r, j + 1), cell(r, j + 2))]
                    out.append([name, extra[0], extra[1], num(cell(r, j))])
                return out
    return None


def split_blocks(rows):
    """Every platform split in the tab, in order: {destination: amount}."""
    out = []
    for i, row in enumerate(rows):
        if norm(cell(row, 1)) == 'platform' and i + 1 < len(rows) and norm(cell(rows[i + 1], 1)) == 'total budget':
            block, j = {}, 2
            while norm(cell(row, j)) in DEST:
                block[DEST[norm(cell(row, j))]] = num(cell(rows[i + 1], j)) or 0.0
                j += 1
            if block:
                out.append(block)
            continue
        block = {}
        for j, v in enumerate(row):
            m = re.match(r'^(\w+) awareness$', norm(v))
            if m and m.group(1) in DEST and num(cell(row, j + 2)) is not None:
                block[DEST[m.group(1)]] = num(cell(row, j + 2))
        if block:
            out.append(block)
    return out


def classify(name):
    """A line's name -> (kind, destination); QCOM = split over the quick-commerce platforms."""
    s = norm(name)
    aware = bool(re.search(r'\baw\b|awareness|masthead|retarget', s))
    if 'masthead' in s:
        dest = 'YouTube Masthead'
    elif 'amazon' in s:
        dest = 'Amazon'
    elif re.search(r'google|youtube|\byt\b', s):
        dest = 'Brand (YouTube)'
    elif 'tbd' in s:
        dest = 'Brand (Instagram)'
    else:
        dest = QCOM
    return ('Awareness' if aware else 'Performance'), dest


def parse(month, rows):
    total = month_total(rows)
    if total is None:
        raise ValueError('no "Total Budget" at the top of the tab')
    secs = sections(rows)
    notes = []
    lines = overview(rows)
    if lines is None:
        if month not in LEGACY:
            raise ValueError('no table of budget lines (Platform / Budget split)')
        missing = [s for s, _, _ in LEGACY[month] if s not in secs]
        if missing:
            raise ValueError('sections not found: ' + ', '.join(missing))
        lines = [[name, kind, None, secs[s]] for s, name, kind in LEGACY[month]]
    if not lines:
        raise ValueError('the table of budget lines is empty')

    blocks, out, dests = split_blocks(rows), [], set()
    for n, (name, spend_type, city, amount) in enumerate(lines, 1):
        shown = name.replace('Platfrom', 'Platform')
        kind, dest = classify(name)
        dests.add(dest)
        if amount is None:
            notes.append(f'"{shown}" has no amount in the sheet.')
            continue
        split = {dest: amount}
        if dest == QCOM:
            hit = next((b for b in blocks if amount and abs(sum(b.values()) - amount) < 1), None)
            if hit is None:
                split = {'Not split': amount}
                notes.append(f'"{shown}" ({lakh(amount)}) is not split by platform in the sheet.')
            else:
                blocks.remove(hit)
                split = {d: v for d, v in hit.items() if v}
        out += [(month, n, shown, spend_type, city, kind, d, round(v, 2)) for d, v in split.items()]

    planned = sum(r[7] for r in out)
    if abs(planned - total) >= 1:
        notes.append(f'The lines add up to {lakh(planned)}, the total at the top is {lakh(total)}.')
    for label, dest in (('meta awareness', 'Brand (Instagram)'), ('google awareness', 'Brand (YouTube)')):
        have = sum(r[7] for r in out if r[6] == dest and 'retarget' not in norm(r[2]))
        if label in secs and have and abs(secs[label] - have) >= 1:
            notes.append(f'{label.capitalize()} is {lakh(have)} in the budget table and {lakh(secs[label])} in the detail below it.')
    if 'youtube masthead' in secs and 'YouTube Masthead' not in dests and month not in MASTHEAD_IN_TOTAL:
        notes.append(f'The detail has a YouTube Masthead of {lakh(secs["youtube masthead"])} that the budget table does not list.')
    extra = secs.get('awareness plan ( new product )')
    if extra:
        notes.append(f'A new-product awareness plan of {lakh(extra)} sits outside the total.')
    return total, notes, out


def read_sheet():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    c = Credentials.from_authorized_user_file(os.environ.get('GOOGLE_TOKEN_JSON', 'token.json'))
    if not c.valid:
        c.refresh(Request())
    svc = build('sheets', 'v4', credentials=c, cache_discovery=False).spreadsheets()
    meta = svc.get(spreadsheetId=SHEET_ID, fields='sheets.properties(title,hidden)').execute(num_retries=5)
    tabs = {}
    for s in meta['sheets']:
        title, month = s['properties']['title'], month_of(s['properties']['title'])
        if month and not s['properties'].get('hidden'):
            if month in tabs:
                raise SystemExit(f'two tabs for {month:%b %Y}: "{tabs[month]}" and "{title}"')
            tabs[month] = title
    if not tabs:
        raise SystemExit('no monthly budget tab found')
    order = sorted(tabs)
    got = svc.values().batchGet(spreadsheetId=SHEET_ID, valueRenderOption='UNFORMATTED_VALUE',
                                ranges=["'" + tabs[m].replace("'", "''") + "'!A1:Z200" for m in order]).execute(num_retries=5)
    return [(m, tabs[m], v.get('values', [])) for m, v in zip(order, got['valueRanges'])]


def write(plans):
    import psycopg2
    from psycopg2.extras import execute_values
    kw = dict(sslmode=os.environ.get('SUPABASE_DB_SSLMODE', 'require'))
    if os.environ.get('SUPABASE_DB_SSLROOTCERT'):
        kw['sslrootcert'] = os.environ['SUPABASE_DB_SSLROOTCERT']
    conn = psycopg2.connect(os.environ['SUPABASE_DB_URL'], **kw)
    changed = 0
    try:
        for month, tab, total, notes, lines in plans:
            with conn, conn.cursor() as cur:
                cur.execute('select total::float8, notes, source_tab from warehouse.pm_media_plan_month where month = %s', (month,))
                head = cur.fetchone()
                cur.execute('select month, line_no, line_name, spend_type, city, kind, destination, amount::float8 '
                            'from warehouse.pm_media_plan where month = %s', (month,))
                if head == (total, notes, tab) and set(cur.fetchall()) == set(lines):
                    continue
                cur.execute('delete from warehouse.pm_media_plan where month = %s', (month,))
                execute_values(cur, 'insert into warehouse.pm_media_plan (month, line_no, line_name, spend_type, city, kind, '
                                    'destination, amount) values %s', lines)
                cur.execute('insert into warehouse.pm_media_plan_month (month, total, notes, source_tab) values (%s, %s, %s, %s) '
                            'on conflict (month) do update set total = excluded.total, notes = excluded.notes, '
                            'source_tab = excluded.source_tab, loaded_at = now()', (month, total, notes, tab))
                changed += 1
    finally:
        conn.close()
    print(f'{changed} month(s) written, {len(plans) - changed} unchanged')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--json', help='also write what was read to this file (for the page preview)')
    a = ap.parse_args()
    plans, failed = [], []
    for month, tab, rows in read_sheet():
        try:
            total, notes, lines = parse(month, rows)
        except ValueError as err:
            failed.append(f'{tab}: {err}')
            continue
        plans.append((month, tab, total, notes, lines))
        print(f'{month:%b %Y}  total {total:>12,.0f}  lines {sum(r[7] for r in lines):>12,.0f}  ({len(lines)} rows)')
        for n in notes:
            print('    note:', n)
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(plans, f, default=str)
    if a.dry_run:
        print('[dry run] nothing written')
    elif plans:
        write(plans)
    if failed:
        sys.exit('could not read: ' + '; '.join(failed))


if __name__ == '__main__':
    main()
