#!/usr/bin/env python3
"""Load the size of the truck behind each plant dispatch, for the lead time on Birbal's Plant > Dispatch & Stock
(migration 577, ticket T-0019).

Source: the logistics team's "Intercity Logistics Tracker" (shared with birbal@). The ERP keeps the LR and vehicle number of
a transfer shipment but not the truck's size; the tracker keeps all three. Tabs read:

  * "Mumbai / Bangalore / Hyderabad / Kolkata / Delhi Warehouse": one row per truck, filled in when it leaves
  * "Intercity Bills/LR-2026-27": one row per LR billed, a second reading of the size

Columns are found by their headers. LR numbers repeat across carriers and years, so each row keeps its warehouse and date and
Birbal matches on all three (app.plant_order_truck). The dates are typed by hand, day first in some rows and month first in
others: of the two readings the one nearer the row above is taken, since the tabs run in date order.

The table is replaced whole, and only when something changed. This repository is public: the log says how many rows, nothing else.

Environment: SUPABASE_DB_URL (+ SUPABASE_DB_SSLMODE / SUPABASE_DB_SSLROOTCERT), CWO_TOKEN_JSON (birbal@'s token).

    python truck_log_loader.py --dry-run     # read + check, write nothing
    python truck_log_loader.py
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import re
import sys

from psycopg2.extras import execute_values

from cwo_loader import MONTHS, connect, google, norm, with_retry

SHEET_ID = '1jMW9R_y21ytPlnCpXwcRbzjIaqzcZtH61aVQtephci8'
START = dt.date(2026, 4, 1)                  # the ERP's transfer shipments in Birbal begin here
TABS = {'Mumbai Warehouse': 'WH/0002', 'Hyderabad Warehouse': 'WH/0003', 'Bangalore Warehouse': 'WH/0004',
        'Delhi Warehouse': 'WH/0005', 'Kolkata Warehouse': 'WH/0006'}
BILLS_RE = re.compile(r'^Intercity Bills/LR-(\d{4})-\d{2}\s*$', re.I)
CITIES = [(('mum',), 'WH/0002'), (('hyd', 'hbad'), 'WH/0003'), (('ban', 'ben', 'blr'), 'WH/0004'),
          (('del', 'gur'), 'WH/0005'), (('kol',), 'WH/0006')]
SIZES = range(7, 41)                         # feet
MIN_ROWS = 200                               # fewer means a tab was moved or emptied: keep what we have

log = logging.getLogger('truck_log')


def lr_key(v):
    return re.sub(r'\D', '', norm(v)).lstrip('0') or None


def vehicle_key(v):
    k = re.sub(r'[^A-Z0-9]', '', norm(v).upper())
    return k if len(k) >= 7 else None


def size_ft(v):
    m = re.search(r'\d+', norm(v))
    return int(m.group()) if m and int(m.group()) in SIZES else None


def readings(v):
    """every date the text can mean"""
    s, out = norm(v), []
    m = re.match(r'(\d{1,2})[-/ ]([A-Za-z]{3})[a-z]*[-/ ](\d{4})', s)
    if m and m.group(2).lower() in MONTHS:
        tries = [(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))]
    else:
        m = re.match(r'(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})', s)
        if not m:
            return out
        a, b, y = map(int, m.groups())
        tries = [(y, b, a), (y, a, b)]
    for t in tries:
        try:
            out.append(dt.date(*t))
        except ValueError:
            pass
    return out


def nearest(v, ref, limit):
    c = [d for d in readings(v) if abs((d - ref).days) <= limit]
    return min(c, key=lambda d: abs((d - ref).days)) if c else None


def columns(head, **wanted):
    cells = [norm(c).lower() for c in head]
    out = {}
    for key, starts in wanted.items():
        hit = [i for i, c in enumerate(cells) if c.startswith(starts)]
        if not hit:
            raise ValueError(f'no column "{starts}"')
        out[key] = hit[0]
    return out


def at(row, i):
    return row[i] if i < len(row) else ''


def parse_tab(grid, wh, tab):
    c = columns(grid[0], sent='vehicle dispatch date', reached='vehicle reach date', vehicle='vehicle no', lr='lr no', size='truck size')
    out, prev = [], None
    for n, row in enumerate(grid[1:], 2):
        lr, veh = lr_key(at(row, c['lr'])), vehicle_key(at(row, c['vehicle']))
        if prev is None:                                     # start at the first date of the year that reads one way only
            r = {d for d in readings(at(row, c['sent'])) if d.year >= START.year}
            prev = r.pop() if len(r) == 1 else None
        sent = nearest(at(row, c['sent']), prev, 90) if prev else None
        prev = sent or prev
        if not prev or prev < START or not (lr or veh):
            continue
        reached = nearest(at(row, c['reached']), prev, 30)
        # an unreadable date (12/111/2026) takes the row above's: good enough to match on, never shown as the departure
        out.append((tab, n, wh, lr, veh, size_ft(at(row, c['size'])), prev, sent is not None,
                    reached if sent and reached and reached >= sent else None))
    return out


def parse_bills(grid, tab):
    c = columns(grid[0], city='city', size='size', lr='lr no', date='lr date', month='month')
    first_year = int(BILLS_RE.match(tab).group(1))
    out = []
    for n, row in enumerate(grid[1:], 2):
        lr, city = lr_key(at(row, c['lr'])), norm(at(row, c['city'])).lower()
        wh = next((w for starts, w in CITIES if city.startswith(starts)), None)
        month = MONTHS.get(norm(at(row, c['month']))[:3].lower())
        if not lr or not wh or not month:
            continue
        middle = dt.date(first_year + (month < 4), month, 15)
        out.append((tab, n, wh, lr, None, size_ft(at(row, c['size'])), nearest(at(row, c['date']), middle, 25) or middle, False, None))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--out', help='with --dry-run: write the rows to this JSON file')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    _, sheets = google()
    meta = with_retry(sheets.spreadsheets().get(spreadsheetId=SHEET_ID, fields='sheets(properties(title))'), 'tabs')
    titles = [s['properties']['title'] for s in meta['sheets']]
    missing = [t for t in TABS if t not in titles]
    if missing:
        log.error('%d warehouse tabs are missing; nothing written', len(missing))
        return 1
    want = list(TABS) + [t for t in titles if BILLS_RE.match(t)]
    got = with_retry(sheets.spreadsheets().values().batchGet(
        spreadsheetId=SHEET_ID, ranges=["'" + t.replace("'", "''") + "'!A:L" for t in want]), 'values')['valueRanges']
    rows = []
    for t, v in zip(want, got):
        grid = v.get('values') or [[]]
        part = parse_tab(grid, TABS[t], t) if t in TABS else parse_bills(grid, t)
        log.info('%s: %d rows', t, len(part))
        rows += part
    if len(rows) < MIN_ROWS:
        log.error('only %d rows read; nothing written', len(rows))
        return 1
    if args.dry_run:
        if args.out:
            with open(args.out, 'w') as f:
                json.dump(rows, f, default=str)
        log.info('%d rows, nothing written', len(rows))
        return 0

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("select to_regclass('public.plant_truck_log')")
            if cur.fetchone()[0] is None:
                log.warning('Birbal migration 577 is not applied yet; nothing written')
                return 0
            cur.execute('select tab, row_no, wh_code, lr_key, vehicle_key, size_ft, sent_on, sent_read, reached_on from public.plant_truck_log')
            if set(cur.fetchall()) == set(rows):
                log.info('nothing changed')
                return 0
            cur.execute("set local statement_timeout = '60000'")
            cur.execute('delete from public.plant_truck_log where true')
            execute_values(cur, 'insert into public.plant_truck_log (tab, row_no, wh_code, lr_key, vehicle_key, size_ft, sent_on, sent_read, reached_on) values %s', rows)
        conn.commit()
        log.info('%d rows written', len(rows))               # the board picks them up when it next refreshes, after an ERP sync
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
