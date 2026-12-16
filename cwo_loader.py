#!/usr/bin/env python3
"""Load the plant's consignment work orders (CWO) -- the demand behind each production order -- for Birbal's
Plant > Demand vs Production (migration 512).

Source: the plant team's monthly Google Sheets "N. cwo <Month>'<yy>" in the Drive folder cwo_2026
(1GN6msUo_w-6Vs8YTRl4qlULHw8HEc78R, shared with birbal@), and any file of that name shared with birbal@ on its own by
someone at the company (December 2026 came that way, outside the folder). Two tabs are read from each file, found by their
HEADERS, not their names:

  * "RPO Output ILE": the team's export of the ERP's production order lines -- Item No. | Description |
    Starting Date-Time | ... | Quantity | ... | Lot No. | ... | Finished Quantity | ... | Due Date | ... | RPO.
    Quantity is the demand; RPO is the order's running number (104 = RPO27-00104). -> public.plant_rpo_demand.
    The ERP holds these lines too, but its production order pages are not readable by the ERP sync (no permission
    on tables 5405 / 5406); when that is granted this loader can retire.
  * "Final Summary": ITEM CODE ... batch size -> public.ref_plant_batch_size (a row marked source = 'manual' in the
    table is never overwritten).

The order number: the ERP restarts the series every April (RPO27-00001 on 1 Apr 2026), so the financial year comes
from the line's start date. Before a file is written, its order numbers are checked against the ERP's own Output
entries: a file where fewer than half are known to the ERP is refused (a wrong year would otherwise attach the
demand to another year's production).

All lines of an order are replaced together; files are read oldest first, so a newer file wins. Nothing is written
when the sheets did not move. After a change the board's snapshot is rebuilt (app.refresh_plant_production()).

Environment: SUPABASE_DB_URL (+ SUPABASE_DB_SSLMODE / SUPABASE_DB_SSLROOTCERT), CWO_TOKEN_JSON or
RTV_SUPPORT_TOKEN_JSON (birbal@'s Drive token, scope drive.readonly), CWO_FOLDER_IDS (comma-separated; default the
2026 folder -- add next year's folder here).

    python cwo_loader.py --dry-run          # read + compare, write nothing
    python cwo_loader.py                    # files changed in the last 45 days
    python cwo_loader.py --all              # every file in the folder(s): the first load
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

import psycopg2
from psycopg2.extras import execute_values
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:                                            # noqa: BLE001
    pass

DEFAULT_FOLDERS = '1GN6msUo_w-6Vs8YTRl4qlULHw8HEc78R'        # cwo_2026
DEFAULT_TOKEN = r'D:\Python\Birbal\salary_loader\token_birbal_drive.json'
SHEET_MIME = 'application/vnd.google-apps.spreadsheet'
SHEETS_EPOCH = dt.date(1899, 12, 30)
RECENT_DAYS = 45
ITEM_RE = re.compile(r'^[A-Z]{2,3}/\d+$')
RPO_RE = re.compile(r'^RPO(\d{2})-0*(\d+)$')
SHARED_NAME_RE = re.compile(r"^\s*\d{1,2}\s*\.\s*cwo\b", re.I)   # "12. cwo Dec'26"
OWNER_DOMAIN = '@thebakersdozen.in'         # a file shared on its own counts only when a colleague owns it
HEAD_ROWS = 15                              # the header row sits inside the first rows of a tab

DEMAND_HEADERS = {
    'item no.': 'item_no', 'item no': 'item_no', 'description': 'item_name',
    'starting date-time': 'start', 'due date': 'due', 'quantity': 'quantity',
    'finished quantity': 'finished', 'lot no.': 'lot', 'lot no': 'lot', 'rpo': 'rpo',
}
DEMAND_NEEDED = {'item_no', 'start', 'quantity', 'rpo'}

log = logging.getLogger('cwo')


def google():
    path = os.environ.get('CWO_TOKEN_JSON') or os.environ.get('RTV_SUPPORT_TOKEN_JSON') or DEFAULT_TOKEN
    creds = Credentials.from_authorized_user_file(path)
    if not creds.valid:
        creds.refresh(Request())
    return (build('drive', 'v3', credentials=creds, cache_discovery=False),
            build('sheets', 'v4', credentials=creds, cache_discovery=False))


def with_retry(call, what):
    """The Sheets read quota is per minute per user: wait a 429 / 5xx out instead of dropping the file."""
    for attempt in range(5):
        try:
            return call.execute()
        except HttpError as e:
            if e.resp.status not in (429, 500, 502, 503) or attempt == 4:
                raise
            wait = 20 * (attempt + 1)
            log.warning('%s: HTTP %s, waiting %ss', what, e.resp.status, wait)
            time.sleep(wait)


def norm(s) -> str:
    return re.sub(r'\s+', ' ', str(s if s is not None else '')).strip()


def num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = norm(v).replace(',', '')
    try:
        return float(s) if s else None
    except ValueError:
        return None


MONTHS = {m: i for i, m in enumerate(
    ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}


def file_month(name: str):
    """The middle of the month a file is named after ("11. cwo Nov'26", "6. cwo June' 26", "9.cwo Sept'26")."""
    for m in re.finditer(r"([A-Za-z]{3,9})\s*'?\s*(\d{2})\b", name):
        k = m.group(1)[:3].lower()
        if k in MONTHS:
            return dt.date(2000 + int(m.group(2)), MONTHS[k], 15)
    return None


def as_date(v, ref=None):
    """A sheet date: text typed day first (02-11-26 17:00:00, 6-11-2026, 02/11/2026), or a serial number.

    The ERP export is pasted as day-month-year text into sheets that read dates month first. A day above 12 stays
    text; a day up to 12 silently becomes a real date with day and month SWAPPED (2 Nov is stored as 11 Feb). So a
    serial is read both ways and the reading nearer `ref` (the middle of the file's month) is taken; without a ref
    it is taken as stored."""
    if isinstance(v, bool) or v is None or v == '':
        return None
    if isinstance(v, (int, float)):
        if not 30000 < v < 80000:
            return None
        d = SHEETS_EPOCH + dt.timedelta(days=int(v))
        if ref is None or d.day > 12:
            return d
        swapped = dt.date(d.year, d.day, d.month)
        return swapped if abs((swapped - ref).days) < abs((d - ref).days) else d
    m = re.match(r'^\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})\b', str(v))
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return dt.date(y + 2000 if y < 100 else y, mo, d)
    except ValueError:
        return None


def rpo_no(number: int, start: dt.date) -> str:
    fy = start.year + 1 if start.month >= 4 else start.year
    return f'RPO{fy % 100:02d}-{number:05d}'


def list_shared(drive):
    """CWO files shared with birbal@ directly, not through the folder. Anyone can share a file with an address, so
    only a file named like the team's AND owned by a colleague is taken (its order numbers are still checked)."""
    out, token = [], None
    while True:
        r = with_retry(drive.files().list(
            q=f"sharedWithMe and trashed=false and name contains 'cwo' and mimeType='{SHEET_MIME}'", pageSize=200,
            pageToken=token, fields='nextPageToken, files(id,name,modifiedTime,owners(emailAddress))'), 'list shared')
        for f in r.get('files', []):
            owners = [o.get('emailAddress', '').lower() for o in f.pop('owners', [])]
            if not SHARED_NAME_RE.match(f['name']) or file_month(f['name']) is None:
                continue
            if not owners or not all(o.endswith(OWNER_DOMAIN) for o in owners):
                log.warning('%s: shared by someone outside the company; skipped', f['name'])
                continue
            out.append(f)
        token = r.get('nextPageToken')
        if not token:
            return out


def list_files(drive, folder_ids):
    out = []
    for fid in folder_ids:
        token = None
        while True:
            r = with_retry(drive.files().list(
                q=f"'{fid}' in parents and trashed=false and mimeType='{SHEET_MIME}'", pageSize=200, pageToken=token,
                fields='nextPageToken, files(id,name,modifiedTime)', supportsAllDrives=True,
                includeItemsFromAllDrives=True), 'list folder')
            out += r.get('files', [])
            token = r.get('nextPageToken')
            if not token:
                break
    have = {f['id'] for f in out}
    out += [f for f in list_shared(drive) if f['id'] not in have]
    return sorted(out, key=lambda f: f['modifiedTime'])       # oldest first: a newer file wins


def header_index(row, wanted):
    idx = {}
    for i, h in enumerate(row):
        k = norm(h).lower()
        if k in wanted and wanted[k] not in idx:
            idx[wanted[k]] = i
    return idx


def find_tabs(sheets, f):
    """(demand tab, its header row, batch tab, its header row) by looking at the top of every non-numeric tab."""
    meta = with_retry(sheets.spreadsheets().get(spreadsheetId=f['id'], fields='sheets(properties(title,hidden))'), f['name'])
    titles = [s['properties']['title'] for s in meta['sheets'] if not re.fullmatch(r'\s*\d+\s*', s['properties']['title'])]
    if not titles:
        return None, None, None, None
    quoted = [f"'{t.replace(chr(39), chr(39) * 2)}'!A1:AZ{HEAD_ROWS}" for t in titles]
    r = with_retry(sheets.spreadsheets().values().batchGet(spreadsheetId=f['id'], ranges=quoted,
                                                         valueRenderOption='UNFORMATTED_VALUE'), f['name'])
    demand = batch = None
    dh = bh = None
    for t, vr in zip(titles, r.get('valueRanges', [])):
        for i, row in enumerate(vr.get('values', [])):
            cells = [norm(c).lower() for c in row]
            if demand is None and DEMAND_NEEDED <= set(header_index(row, DEMAND_HEADERS)):
                demand, dh = t, i
            if 'item code' in cells and 'batch size' in cells and (batch is None or norm(t).lower() == 'final summary'):
                batch, bh = t, i
    return demand, dh, batch, bh


def read_tab(sheets, f, title):
    rng = f"'{title.replace(chr(39), chr(39) * 2)}'"
    return with_retry(sheets.spreadsheets().values().get(
        spreadsheetId=f['id'], range=rng, valueRenderOption='UNFORMATTED_VALUE',
        dateTimeRenderOption='SERIAL_NUMBER'), f'{f["name"]} / {title}').get('values', [])


def parse_demand(grid, head, ref=None):
    idx = header_index(grid[head], DEMAND_HEADERS)
    cell = lambda row, k: row[idx[k]] if k in idx and idx[k] < len(row) else None   # noqa: E731
    raw, skipped = [], {}
    for row in grid[head + 1:]:
        item = norm(cell(row, 'item_no')).upper()
        if not ITEM_RE.match(item):
            if item:
                skipped['not an item code'] = skipped.get('not an item code', 0) + 1
            continue
        # the RPO column: the order's running number (104), or in the early-2026 files the whole number (RPO26-00120)
        rc, qty = cell(row, 'rpo'), num(cell(row, 'quantity'))
        full = RPO_RE.match(norm(rc).upper())
        n = f'RPO{full.group(1)}-{int(full.group(2)):05d}' if full else num(rc)
        if qty is None or n is None or (not full and (n <= 0 or n != int(n))):
            skipped['no RPO number or quantity'] = skipped.get('no RPO number or quantity', 0) + 1
            continue
        raw.append({'n': n if full else int(n), 'item_no': item, 'item_name': norm(cell(row, 'item_name')) or None,
                    'start': as_date(cell(row, 'start'), ref), 'due': as_date(cell(row, 'due'), ref), 'quantity': qty,
                    'finished': num(cell(row, 'finished')), 'lot': norm(cell(row, 'lot')) or None})
    # an order's lines share one start date; a line with an unreadable date takes its order's
    starts = {}
    for r in raw:
        if r['start'] and (r['n'] not in starts or r['start'] < starts[r['n']]):
            starts[r['n']] = r['start']
    orders = {}
    for r in raw:
        s = starts.get(r['n'])
        if not s:
            skipped['order without a start date'] = skipped.get('order without a start date', 0) + 1
            continue
        orders.setdefault(r['n'] if isinstance(r['n'], str) else rpo_no(r['n'], s), []).append(dict(r, start=r['start'] or s))
    return orders, skipped


def parse_batch(grid, head):
    cells = [norm(c).lower() for c in grid[head]]
    ci, bi = cells.index('item code'), cells.index('batch size')
    out = {}
    for row in grid[head + 1:]:
        item = norm(row[ci] if ci < len(row) else '').upper()
        size = num(row[bi] if bi < len(row) else None)
        # a size of 1 is the sheet's placeholder for a product not set up yet (July 2026: FG/0151, FG/0152); left out, so
        # the product takes the size a later file gives it
        if ITEM_RE.match(item) and size and size > 1:
            out[item] = size
    return out


def connect():
    dsn = os.environ['SUPABASE_DB_URL']
    kw = dict(sslmode=os.environ.get('SUPABASE_DB_SSLMODE', 'require'))
    if os.environ.get('SUPABASE_DB_SSLROOTCERT'):
        kw['sslrootcert'] = os.environ['SUPABASE_DB_SSLROOTCERT']
    return psycopg2.connect(dsn, keepalives=1, keepalives_idle=30, keepalives_interval=10, **kw)


def key_of(rows):
    return sorted((r[0], r[1], round(float(r[2]), 4), str(r[3] or '')) for r in rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--all', action='store_true', help='every file, not only those changed in the last 45 days')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    drive, sheets = google()
    folders = [x.strip() for x in (os.environ.get('CWO_FOLDER_IDS') or DEFAULT_FOLDERS).split(',') if x.strip()]
    files = list_files(drive, folders)
    if not args.all:
        cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=RECENT_DAYS)).strftime('%Y-%m-%dT%H:%M:%S')
        files = [f for f in files if f['modifiedTime'] >= cut]
    log.info('%d file(s) to read', len(files))

    per_file, batch = [], {}                # [(file, {rpo_no: lines})]; item -> (size, file)
    batch_month = {}                        # item -> month of the file its global batch size came from
    for f in files:
        dtab, dh, btab, bh = find_tabs(sheets, f)
        # batch sizes first: every order line carries the batch size of ITS OWN file (they change over time)
        sizes = parse_batch(read_tab(sheets, f, btab), bh) if btab is not None else {}
        fm = file_month(f['name']) or dt.date(2000, 1, 1)
        for item, size in sizes.items():
            if item not in batch or fm >= batch_month[item]:        # the fallback table: the latest MONTH's file wins
                batch[item], batch_month[item] = (size, f['name']), fm
        if dtab is None:
            log.warning('%s: no tab with the production order lines (Item No. / Starting Date-Time / Quantity / RPO); skipped', f['name'])
        else:
            orders, skipped = parse_demand(read_tab(sheets, f, dtab), dh, file_month(f['name']))
            log.info('%s / %s: %d orders, %d lines%s', f['name'], dtab, len(orders), sum(map(len, orders.values())),
                     f'; skipped {skipped}' if skipped else '')
            for lines in orders.values():
                for r in lines:
                    r['batch'] = sizes.get(r['item_no'])
            per_file.append((f, orders))
    if not per_file and not batch:
        log.info('nothing to load')
        return 0

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("set statement_timeout = '300000'")
            cur.execute("""select to_regclass('public.plant_rpo_demand'), to_regclass('public.ref_plant_batch_size'),
                                  (select 1 from information_schema.columns where table_schema = 'public'
                                    and table_name = 'plant_rpo_demand' and column_name = 'batch_size')""")
            if None in cur.fetchone():
                log.warning('Birbal migrations 512 / 513 are not applied yet; nothing written')
                return 0

            # refuse a file whose order numbers the ERP does not know (a wrong financial year, an RPO column holding
            # something else) BEFORE it is merged with the others, so its numbers cannot displace a good file's orders
            every = sorted({k for _, orders in per_file for k in orders})
            cur.execute("""select distinct "Order_No" from public.bc_item_ledger_entries
                            where "Entry_Type" = 'Output' and "Order_No" = any(%s)""", (every,))
            known = {r[0] for r in cur.fetchall()}
            demand, read_ids = {}, []       # rpo_no -> (file, lines); files accepted this run
            for f, orders in per_file:
                hit = sum(1 for k in orders if k in known)
                if not orders or hit * 2 < len(orders):
                    log.error('%s: only %d of its %d production orders have output in the ERP; file refused', f['name'], hit, len(orders))
                    continue
                read_ids.append(f['id'])
                for k, lines in orders.items():
                    demand[k] = (f, lines)

            # an order a file used to give and no longer does (the team removed it, or an earlier run numbered it
            # wrongly): drop it, but only for files read in full this run and never an order another file now gives
            gone = []
            if read_ids:
                cur.execute('select distinct rpo_no from public.plant_rpo_demand where source_file_id = any(%s)', (read_ids,))
                gone = [r[0] for r in cur.fetchall() if r[0] not in demand]
                if gone:
                    log.info('demand: %d order(s) no longer in their file, removed: %s', len(gone), ', '.join(sorted(gone)[:20]))
                    if not args.dry_run:
                        cur.execute('delete from public.plant_rpo_demand where rpo_no = any(%s)', (gone,))

            changed_orders = 0
            if demand:
                cur.execute("""select rpo_no, item_no, quantity, start_date, batch_size from public.plant_rpo_demand
                                where rpo_no = any(%s)""", (list(demand),))
                held = {}
                for rpo, item, qty, start, size in cur.fetchall():
                    held.setdefault(rpo, []).append((item, '', qty, f'{start}|{float(size) if size is not None else None}'))
                rows, replace = [], []
                for rpo, (f, lines) in demand.items():
                    new = key_of([(r['item_no'], '', r['quantity'], f"{r['start']}|{r['batch']}") for r in lines])
                    if new == key_of(held.get(rpo, [])):
                        continue
                    replace.append(rpo)
                    rows += [(rpo, i, r['item_no'], r['item_name'], r['start'], r['due'], r['quantity'], r['finished'],
                              r['lot'], f['name'], f['id'], r['batch']) for i, r in enumerate(lines, 1)]
                changed_orders = len(replace)
                log.info('demand: %d of %d orders new or changed (%d lines)', changed_orders, len(demand), len(rows))
                if replace and not args.dry_run:
                    cur.execute('delete from public.plant_rpo_demand where rpo_no = any(%s)', (replace,))
                    execute_values(cur, """insert into public.plant_rpo_demand
                        (rpo_no, line_no, item_no, item_name, start_date, due_date, quantity, finished_qty, lot_no,
                         source_file, source_file_id, batch_size) values %s""", rows, page_size=1000)

            changed_sizes = 0
            if batch:
                cur.execute('select item_no, batch_size::float8, source from public.ref_plant_batch_size')
                have = {i: (s, src) for i, s, src in cur.fetchall()}
                rows = [(i, s, fn) for i, (s, fn) in batch.items()
                        if have.get(i, (None, ''))[1] != 'manual' and (i not in have or abs(have[i][0] - s) > 1e-6)]
                changed_sizes = len(rows)
                log.info('batch size: %d of %d products new or changed', changed_sizes, len(batch))
                if rows and not args.dry_run:
                    execute_values(cur, """insert into public.ref_plant_batch_size (item_no, batch_size, source_file)
                        values %s on conflict (item_no) do update
                        set batch_size = excluded.batch_size, source_file = excluded.source_file, updated_at = now()
                        where public.ref_plant_batch_size.source <> 'manual'""", rows, page_size=500)

            if args.dry_run:
                conn.rollback()
                log.info('dry run: nothing written')
                return 0
            if changed_orders or changed_sizes or gone:
                try:
                    cur.execute("select 1 from information_schema.tables where table_schema='public' and table_name='workflow_logs'")
                    if cur.fetchone():
                        cur.execute("insert into public.workflow_logs (workflow, source, started_at, ended_at, status, details, rows_written, processed, created_at) "
                                    "values (%s, %s, now(), now(), 'success', %s::jsonb, %s, %s, now())",
                                    ('sheet_grn_loader:cwo', 'cwo',
                                     json.dumps({'files': [f['name'] for f in files], 'orders': changed_orders, 'batch_sizes': changed_sizes}),
                                     changed_orders, len(demand)))
                except Exception as e:                        # noqa: BLE001
                    log.warning('workflow_logs not written: %s', str(e)[:100])
        conn.commit()
        if changed_orders or changed_sizes or gone:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("select to_regprocedure('app.refresh_plant_production()')")
                if cur.fetchone()[0]:
                    cur.execute("set statement_timeout = '600000'")
                    cur.execute('select app.refresh_plant_production()')
                    log.info('refresh_plant_production: %s', cur.fetchone()[0])
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
