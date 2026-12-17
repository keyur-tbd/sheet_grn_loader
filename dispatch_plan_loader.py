#!/usr/bin/env python3
"""Load the plant's Demand & Supply sheets -- the allocation per warehouse and the demand of each consignment -- for
Birbal's Plant > Dispatch & Stock (migration 529).

Source: one Google Sheet per consignment, "C-104 27.11.2026 Demand & Supply Details sheet", in monthly folders under the
Drive folder "FY 27" (shared with birbal@). C-104 of FY 27 is the ERP's production order RPO27-00104. Two tabs, taken by
name among the VISIBLE ones (old files carry hidden earlier copies) and read by their headers:

  * "Dispatch plan": a row of warehouse names over pairs of "Allo. Cartons" / "Allo Qty", one line per product.
    -> public.plant_consignment_alloc. Columns right of "FG" are the planner's working (stock, splits per truck), not read.
    The tab called ALLOCATION is NOT the allocation (about a day's sales per warehouse).
  * "Production plan": Item code ... Total Demand ... Batch Size, and the dispatch date above -> public.plant_consignment_item.

A file is read when it is new or its Drive modified time moved, so the first run reads every consignment and later runs only
what the team touched. A consignment is replaced whole. A file is refused when its number and date differ from those inside it, or
when its warehouse columns do not add up to its own "Total Allocated Qty". After a change Birbal's snapshots are rebuilt.

This repository is public: the log says how many files and lines, never quantities.

Environment: SUPABASE_DB_URL (+ SUPABASE_DB_SSLMODE / SUPABASE_DB_SSLROOTCERT), CWO_TOKEN_JSON (birbal@'s Drive token),
DISPATCH_PLAN_FOLDER_IDS (comma-separated year folders; default FY 27 -- add next year's here).

    python dispatch_plan_loader.py --dry-run     # read + check, write nothing
    python dispatch_plan_loader.py               # files that are new or changed
    python dispatch_plan_loader.py --all         # every file again
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import sys
import time

from psycopg2.extras import execute_values

from cwo_loader import ITEM_RE, SHEET_MIME, as_date, connect, google, norm, num, read_tab, rpo_no, with_retry

DEFAULT_FOLDERS = '1hNDiQg_38_e5hehPKKD03ls500OQI5F7'        # FY 27
FOLDER_MIME = 'application/vnd.google-apps.folder'
NAME_RE = re.compile(r'^\s*C\s*-\s*0*(\d{1,4})\s+(\d{1,2})\.?(\d{1,2})\.(\d{4})\b', re.I)   # C-037 is '2406.2026'
PAUSE = 1.2                                 # two reads a file against a quota of 60 a minute
WAREHOUSES = [                              # how a column title starts -> the ERP's location
    (('mum',), 'WH/0002'), (('hbad', 'hyd'), 'WH/0003'), (('bang', 'beng', 'blr'), 'WH/0004'),
    (('delhi', 'gur', 'ncr'), 'WH/0005'), (('kol',), 'WH/0006'), (('abad', 'ahm', 'ahd', "a'bad"), 'WH/0007')]

log = logging.getLogger('dispatch_plan')


class Refused(Exception):
    """This file cannot be trusted; the others still load."""


def children(drive, folder, mime):
    out, token = [], None
    while True:
        r = with_retry(drive.files().list(
            q=f"'{folder}' in parents and trashed=false and mimeType='{mime}'", pageSize=200, pageToken=token,
            fields='nextPageToken, files(id,name,modifiedTime)', supportsAllDrives=True, includeItemsFromAllDrives=True), 'list folder')
        out += r.get('files', [])
        token = r.get('nextPageToken')
        if not token:
            return out


def list_files(drive, folder_ids):
    """{rpo_no: file}; of two files for one consignment the last modified wins."""
    found = {}
    for top in folder_ids:
        sheets = children(drive, top, SHEET_MIME)
        for sub in children(drive, top, FOLDER_MIME):
            sheets += children(drive, sub['id'], SHEET_MIME)
        for f in sheets:
            m = NAME_RE.match(f['name'])
            if not m:
                log.info('%s: not a consignment sheet, left out', f['name'])
                continue
            try:
                day = dt.date(int(m.group(4)), int(m.group(3)), int(m.group(2)))
            except ValueError:
                log.warning('%s: the date in the name is not a date, left out', f['name'])
                continue
            f.update(cons=int(m.group(1)), day=day, rpo=rpo_no(int(m.group(1)), day))
            old = found.get(f['rpo'])
            if old:
                log.warning('%s: two files for one consignment, the last modified is used', f['rpo'])
            if not old or f['modifiedTime'] > old['modifiedTime']:
                found[f['rpo']] = f
    return found


def warehouse_of(title):
    t = norm(title).lower()
    for starts, code in WAREHOUSES:
        if t.startswith(starts):
            return code
    return None


def pick_tab(titles, name):
    exact = [t for t in titles if norm(t).lower() == name]
    if len(exact) != 1:
        raise Refused(f'{len(exact)} visible tabs called "{name}"')
    return exact[0]


def header_row(grid, *needed):
    for i, row in enumerate(grid):                           # June 2026: a stock cover block sits above the plan
        cells = [norm(c).lower() for c in row]
        if all(n in cells for n in needed):
            return i, cells
    raise Refused(f'no header row with {" / ".join(needed)}')


def at(row, i):
    return row[i] if i is not None and i < len(row) else None


def parse_plan(grid):
    """[(wh_code, item_no, item_name, cartons, qty)]; empty when the team has not filled the plan in"""
    h, cells = header_row(grid, 'item code', 'total allocated qty')
    if h == 0:
        raise Refused('no warehouse names over the dispatch plan')
    ic, tot = cells.index('item code'), cells.index('total allocated qty')
    nm = cells.index('item name') if 'item name' in cells else None
    end = next((i for i in range(tot + 1, len(cells)) if cells[i].startswith('fg')), len(cells))   # 'FG', 'FG old Mrp'
    cols, wh = [], None
    for c in range(tot + 1, end):
        title = norm(at(grid[h - 1], c))
        if title:                                            # merged over its two columns: the text sits on the first
            wh = warehouse_of(title)
            if wh is None:
                raise Refused(f'unknown warehouse name over column {c + 1}')
        if cells[c] == 'allo qty':
            if wh is None:
                raise Refused('a quantity column without a warehouse name')
            cols.append((wh, c, c - 1 if cells[c - 1].startswith('allo. cart') else None))
    if len({w for w, _, _ in cols}) != len(WAREHOUSES) or len(cols) != len(WAREHOUSES):
        raise Refused(f'{len(cols)} warehouse columns, expected {len(WAREHOUSES)}')
    out, total, parts = {}, 0.0, 0.0
    for row in grid[h + 1:]:
        item = norm(at(row, ic)).upper()
        if not ITEM_RE.match(item):
            continue
        total += num(at(row, tot)) or 0
        for w, qc, cc in cols:
            q = num(at(row, qc)) or 0
            parts += q
            if q > 0:
                old = out.get((w, item), (None, 0, 0))
                out[(w, item)] = (norm(at(row, nm)) or None, old[1] + (num(at(row, cc)) or 0), old[2] + q)
            elif q < 0 and w != 'WH/0007':                   # Ahmedabad takes what is left at the plant, below 0 when stock is
                raise Refused('a negative allocation')
    if abs(total - parts) > 1:
        raise Refused('the warehouse columns do not add up to Total Allocated Qty')
    # the totals two rows up, under the same headers
    avail = after = None
    for label in ('total qty for all', 'stock after'):
        if label in cells:
            v = num(at(grid[max(h - 2, 0)], cells.index(label)))
            avail, after = (v, after) if label == 'total qty for all' else (avail, v)
    return [(w, i, n, c, q) for (w, i), (n, c, q) in out.items()], avail, after


def parse_demand(grid, f):
    """([(item_no, item_name, batch_size, demand)], dispatch date)"""
    h, cells = header_row(grid, 'item code', 'total demand')
    ic, dc = cells.index('item code'), cells.index('total demand')
    nm = cells.index('item') if 'item' in cells else None
    bc = cells.index('batch size') if 'batch size' in cells else None
    cons, dispatch, dated = None, None, False
    for row in grid[:h]:
        for c, v in enumerate(row):
            label = norm(v).lower()
            dated = dated or (isinstance(v, (int, float)) and as_date(v, f['day']) == f['day'])
            if label.startswith('cons'):
                cons = num(at(row, c + 1))
            elif label == 'dispatch date':
                dispatch = as_date(at(row, c + 1), f['day'])
                if dispatch is None:                         # typed text, "28-Nov-26"
                    for fmt in ('%d-%b-%y', '%d-%b-%Y', '%d %b %Y'):
                        try:
                            dispatch = dt.datetime.strptime(norm(at(row, c + 1)), fmt).date()
                            break
                        except ValueError:
                            pass
    if cons is None or int(cons) != f['cons']:
        # a sheet copied from the last one can keep its number (C-036 says 035): the production date then has to agree
        if not dated or cons is None or abs(int(cons) - f['cons']) != 1:
            raise Refused('the consignment number inside differs from the file name')
        log.warning('%s: the number inside is the neighbouring one, its date matches the file name', f['rpo'])
    if dispatch is None or not 0 <= (dispatch - f['day']).days <= 10:
        log.warning('%s: no usable dispatch date, the day after the file date is used', f['rpo'])
        dispatch = f['day'] + dt.timedelta(days=1)
    items = {}
    for row in grid[h + 1:]:
        item, q = norm(at(row, ic)).upper(), num(at(row, dc)) or 0
        if not ITEM_RE.match(item) or q <= 0:
            continue
        size = num(at(row, bc))
        old = items.get(item)
        items[item] = (norm(at(row, nm)) or None, size if size and size > 1 else (old[1] if old else None), q + (old[2] if old else 0))
    return [(i, n, s, q) for i, (n, s, q) in items.items()], dispatch


def read_file(sheets, f):
    meta = with_retry(sheets.spreadsheets().get(spreadsheetId=f['id'], fields='sheets(properties(title,hidden))'), f['rpo'])
    titles = [s['properties']['title'] for s in meta['sheets'] if not s['properties'].get('hidden')]
    plan_tab, demand_tab = pick_tab(titles, 'dispatch plan'), pick_tab(titles, 'production plan')
    demand, dispatch = parse_demand(read_tab(sheets, f, demand_tab), f)
    alloc, avail, after = parse_plan(read_tab(sheets, f, plan_tab))
    if not demand and not alloc:
        raise Refused('neither demand nor allocation in it')
    return {'demand': demand, 'alloc': alloc, 'avail': avail, 'after': after, 'dispatch': dispatch}


def write(cur, f, d):
    cur.execute('delete from public.plant_consignment where rpo_no = %s', (f['rpo'],))        # its lines go with it
    cur.execute("""insert into public.plant_consignment (rpo_no, cons_no, cons_date, dispatch_date, demand_qty, allocated_qty,
                     available_qty, stock_after_qty, source_file, source_file_id, file_modified)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (f['rpo'], f['cons'], f['day'], d['dispatch'], sum(r[3] for r in d['demand']), sum(r[4] for r in d['alloc']),
                 d['avail'], d['after'], norm(f['name']), f['id'], f['modifiedTime']))
    execute_values(cur, 'insert into public.plant_consignment_item (rpo_no, item_no, item_name, batch_size, demand_qty) values %s',
                   [(f['rpo'], *r) for r in d['demand']])
    execute_values(cur, 'insert into public.plant_consignment_alloc (rpo_no, wh_code, item_no, item_name, cartons, qty) values %s',
                   [(f['rpo'], *r) for r in d['alloc']])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--all', action='store_true', help='read every file, changed or not')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    drive, sheets = google()
    folders = [x.strip() for x in (os.environ.get('DISPATCH_PLAN_FOLDER_IDS') or DEFAULT_FOLDERS).split(',') if x.strip()]
    files = list_files(drive, folders)
    conn = connect()
    with conn.cursor() as cur:
        cur.execute("select to_regclass('public.plant_consignment')")
        ready = cur.fetchone()[0] is not None
        held = {}
        if ready:
            cur.execute('select rpo_no, source_file_id, file_modified from public.plant_consignment')
            held = {r: (i, m) for r, i, m in cur.fetchall()}
    conn.close()                                             # the reading takes minutes: no idle session meanwhile
    if not ready and not args.dry_run:
        log.warning('Birbal migration 529 is not applied yet; nothing read')
        return 0

    stamp = lambda s: dt.datetime.fromisoformat(s.replace('Z', '+00:00'))   # noqa: E731
    todo = [f for k, f in sorted(files.items()) if args.all or held.get(k) != (f['id'], stamp(f['modifiedTime']))]
    log.info('%d consignment sheets, %d new or changed', len(files), len(todo))
    good, refused, empty = [], 0, 0
    for f in todo:
        try:
            d = read_file(sheets, f)
        except Refused as e:
            refused += 1
            log.error('%s refused: %s', f['rpo'], e)
            continue
        empty += not d['alloc']
        good.append((f, d))
        time.sleep(PAUSE)
    log.info('%d read (%d with an empty dispatch plan), %d refused', len(good), empty, refused)
    if args.dry_run or not good:
        log.info('nothing written')
        return 0

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("set statement_timeout = '300000'")
            for f, d in good:
                write(cur, f, d)
            cur.execute("""insert into public.workflow_logs (workflow, source, started_at, ended_at, status, details, rows_written, processed, created_at)
                           values (%s, %s, now(), now(), 'success', %s::jsonb, %s, %s, now())""",
                        ('sheet_grn_loader:dispatch_plan', 'dispatch_plan', json.dumps({'consignments': [f['rpo'] for f, _ in good], 'refused': refused}),
                         sum(len(d['alloc']) + len(d['demand']) for _, d in good), len(good)))
        conn.commit()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("set statement_timeout = '600000'")
            for fn in ('app.refresh_plant_consignment()', 'app.refresh_plant_production()'):
                cur.execute(f'select {fn}')
                log.info('%s done', fn)
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
