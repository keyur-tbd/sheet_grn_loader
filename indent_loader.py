#!/usr/bin/env python3
"""Load the plant's Monthly Indent sheet for Birbal's PO to payment (migration 520).

Source: one Google Sheet, shared with birbal@. Per financial year from FY27:
  * "FY nn Opex" / "FY nn Capex": one row per indented line with its ERP PO number -> public.plant_indent_lines
  * "FY nn indent sheet": the engineering team's list of items asked for -> public.plant_indent_items
A new year's tabs are picked up by their names. Each tab is replaced whole, only when it changed, and never when it
suddenly holds less than half of what was loaded before (a cleared or half-filtered tab).

From the Opex tab of the year BEFORE the first one only the lines whose PO the ERP received or billed since that April are
taken: indented last year, booked this year (Birbal's Plant Costs shows them against the bill).

"Indent No." (IND27-0001, Birbal migration 624) is read when the tab has that column.

Only what the team indented is taken; receipt, bill and payment come from the ERP by PO number.

Environment: as cwo_loader.py (SUPABASE_DB_URL, CWO_TOKEN_JSON / RTV_SUPPORT_TOKEN_JSON), INDENT_SHEET_ID to override.

    python indent_loader.py --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
import sys

from psycopg2.extras import execute_values

from cwo_loader import MONTHS, as_date, connect, google, header_index, norm, num, read_tab, with_retry

DEFAULT_SHEET = '19JoOtQvsGvZ5Q8Ox8oi9Ae1nExnmhl6WMnTfkMffFbQ'
FIRST_FY = 27                               # the ERP's GRN-to-invoice links start in April 2026
CARRY_FY = FIRST_FY - 1                     # its Opex lines only where the PO was received or billed from FIRST_FY's April on
BUY_TAB = re.compile(r'^\s*FY\s*(\d{2})[\s_]*(opex|capex)\s*$', re.I)
ITEM_TAB = re.compile(r'^\s*FY\s*(\d{2})\s*indent\s*sheet\s*$', re.I)
PO_RE = re.compile(r'^PO(\d{2})-0*(\d{1,6})$')
IND_RE = re.compile(r'^IND(\d{2})-?0*(\d{1,6})$')
GRN_RE = re.compile(r'^(\d{2})(PR|RP)-0*(\d{1,6})$')

BUY_HEADERS = {
    'indent no.': 'indent', 'indent no': 'indent', 'indent number': 'indent',
    'po no': 'po', 'po date': 'po_date', 'indent date/po date': 'po_date', 'indent month': 'month',
    'vendor details': 'vendor', 'description': 'description', 'quantity': 'qty', 'uom': 'uom', 'grn no': 'grn', 'grn.no': 'grn',
    'bill amt excl tax': 'amount', 'bill amt': 'amount', 'type of main': 'head', 'bill date': 'bill_date', 'bill no': 'bill_no',
    'payment status': 'payment', 'remark': 'remark', 'remarks': 'remark',
}
ITEM_HEADERS = {'sr no': 'sr', 'item name': 'item', 'cost': 'cost', 'qty': 'qty', 'total value': 'total',
                'indent date': 'indent', 'received date': 'received', 'status': 'status', 'remark': 'remark'}

log = logging.getLogger('indent')


def text(v):
    """A cell as text: 4.0 -> '4'; blank, '.' and '-' -> None."""
    if isinstance(v, float) and v == int(v):
        v = int(v)
    s = norm(v)
    return None if s in ('', '.', '-') else s


def po_no(v):
    m = PO_RE.match(norm(v).upper().replace(' ', ''))
    return f'PO{m.group(1)}-{int(m.group(2)):06d}' if m else None


def indent_no(v):
    """IND27-0001, however it was typed ('ind27-1', 'IND 27-0001'). Anything else stays as typed."""
    s = norm(v).upper().replace(' ', '')
    m = IND_RE.match(s)
    return f'IND{m.group(1)}-{int(m.group(2)):04d}' if m else text(v)


def grn_no(v):
    """27PR-009303; the team sometimes types RP for PR. Anything else stays as typed."""
    s = norm(v).upper().replace(' ', '')
    m = GRN_RE.match(s)
    return f'{m.group(1)}PR-{int(m.group(3)):06d}' if m else text(v)


def month_of(v, fy: int):
    """'April', 'Sept', 'oct' or a month number -> the first of that month inside the financial year."""
    s = norm(v).lower()
    k = MONTHS.get(s[:3])
    if k is None and num(v) is not None and 1 <= num(v) <= 12:
        k = int(num(v))
    return dt.date(2000 + fy - (1 if k >= 4 else 0), k, 1) if k else None


def head_of(v):
    s = text(v)
    return None if s is None else 'HK' if s.lower() in ('hk', 'housekeeping') else s[:1].upper() + s[1:].lower()


def find_head(grid, headers, needed):
    for i, row in enumerate(grid[:15]):
        idx = header_index(row, headers)
        if needed <= set(idx):
            return i, idx
    return None, None


def parse_buys(grid, fy):
    h, idx = find_head(grid, BUY_HEADERS, {'month', 'vendor', 'description', 'amount'})
    if h is None:
        return None
    # the Capex tab leaves the PO column without a heading: the first blank one, wherever a new column has moved it
    idx.setdefault('po', next((i for i, v in enumerate(grid[h]) if not norm(v)), 0))
    out = []
    for n, row in enumerate(grid[h + 1:], h + 2):
        c = lambda k: row[idx[k]] if k in idx and idx[k] < len(row) else None   # noqa: E731,B023
        po, vendor, what, amount = po_no(c('po')), text(c('vendor')), text(c('description')), num(c('amount'))
        ind = indent_no(c('indent'))         # raised, so kept, even with no PO and no amount yet
        if not (vendor or what) or (po is None and amount is None and ind is None):
            continue
        m = month_of(c('month'), fy)
        near = m + dt.timedelta(days=14) if m else None
        out.append((n, po, as_date(c('po_date'), near), m, vendor, what, text(c('qty')), text(c('uom')), grn_no(c('grn')), amount,
                    head_of(c('head')), text(c('bill_no')), as_date(c('bill_date'), near), text(c('payment')), text(c('remark')), ind))
    return out


def parse_items(grid, fy):
    h, idx = find_head(grid, ITEM_HEADERS, {'sr', 'item', 'indent'})
    if h is None:
        return None
    out, seen = [], set()
    for row in grid[h + 1:]:
        c = lambda k: row[idx[k]] if k in idx and idx[k] < len(row) else None   # noqa: E731,B023
        sr, item = num(c('sr')), text(c('item'))
        if not item or sr is None or int(sr) in seen:
            continue
        seen.add(int(sr))
        out.append((int(sr), item, text(c('qty')), text(c('cost')), num(c('total')), as_date(c('indent')), as_date(c('received')),
                    text(c('status')), text(c('remark'))))
    return out


BUY_COLS = ['row_no', 'po_no', 'po_date', 'indent_month', 'vendor_name', 'description', 'qty_text', 'uom', 'grn_no', 'amount', 'head',
            'bill_no', 'bill_date', 'payment_status', 'remark', 'indent_no']
ITEM_COLS = ['sr_no', 'item_name', 'qty_text', 'cost_text', 'total_value', 'indent_date', 'received_date', 'status', 'remark']


def carried(cur, rows):
    """The lines of last year's tab whose PO has a receipt or a bill from 1 April of FIRST_FY on."""
    pos = sorted({r[1] for r in rows if r[1]})
    cur.execute('select distinct order_no from warehouse.purchase_p2p_lines where order_no = any(%s) '
                'and greatest(grn_date, invoice_date) >= %s', (pos, dt.date(2000 + FIRST_FY - 1, 4, 1)))
    live = {x[0] for x in cur.fetchall()}
    return [r for r in rows if r[1] in live]


def plain(rows):
    return sorted(tuple(round(float(v), 4) if isinstance(v, (int, float)) or type(v).__name__ == 'Decimal' else v for v in r) for r in rows)


def replace_tab(cur, table, cols, scope, rows, sheet_id, dry):
    """scope = {'fy': 'FY27', 'kind': 'Opex'}: those rows become `rows`. Returns the number written (0 = unchanged)."""
    where = ' and '.join(f'{k} = %s' for k in scope)
    cur.execute(f'select {", ".join(cols)} from public.{table} where {where}', list(scope.values()))
    held = cur.fetchall()
    label = ' '.join(scope.values())
    if held and len(rows) * 2 < len(held):
        raise RuntimeError(f'{label}: the tab holds {len(rows)} rows against {len(held)} loaded before; not replaced')
    key = lambda rs: sorted(map(repr, plain(rs)))        # noqa: E731
    if key(held) == key(rows):
        log.info('%s: unchanged (%d rows)', label, len(rows))
        return 0
    log.info('%s: %d rows (%d before)', label, len(rows), len(held))
    if dry:
        return 0
    cur.execute(f'delete from public.{table} where {where}', list(scope.values()))
    execute_values(cur, f'insert into public.{table} ({", ".join(scope)}, {", ".join(cols)}, source_file_id) values %s',
                   [(*scope.values(), *r, sheet_id) for r in rows], page_size=500)
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    _, sheets = google()
    f = {'id': os.environ.get('INDENT_SHEET_ID') or DEFAULT_SHEET, 'name': 'Monthly Indent'}
    meta = with_retry(sheets.spreadsheets().get(spreadsheetId=f['id'], fields='sheets(properties(title))'), f['name'])

    jobs, last_year = [], None
    for t in (s['properties']['title'] for s in meta['sheets']):
        b, i = BUY_TAB.match(t), ITEM_TAB.match(t)
        m = b or i
        if b and int(b.group(1)) == CARRY_FY and b.group(2).lower() == 'opex':
            last_year = parse_buys(read_tab(sheets, f, t), CARRY_FY)
            if last_year is None:
                raise RuntimeError(f'{t}: the header row was not found')
            continue
        if not m or int(m.group(1)) < FIRST_FY:
            continue
        fy = int(m.group(1))
        rows = (parse_buys if b else parse_items)(read_tab(sheets, f, t), fy)
        if rows is None:
            raise RuntimeError(f'{t}: the header row was not found')
        if b:
            log.info('%s: %d lines, %d with a PO, %d without a month', t, len(rows), sum(1 for r in rows if r[1]), sum(1 for r in rows if not r[3]))
            jobs.append(('plant_indent_lines', BUY_COLS, {'fy': f'FY{fy}', 'kind': b.group(2).capitalize()}, rows))
        else:
            jobs.append(('plant_indent_items', ITEM_COLS, {'fy': f'FY{fy}'}, rows))
    if not jobs:
        raise RuntimeError('no "FY nn Opex / Capex / indent sheet" tab found')

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("set statement_timeout = '120000'")
            cur.execute("select to_regclass('public.plant_indent_lines'), to_regclass('public.plant_indent_items')")
            if None in cur.fetchone():
                log.warning('Birbal migration 520 is not applied yet; nothing written')
                return 0
            for table, cols, scope, rows in jobs:
                replace_tab(cur, table, cols, scope, rows, f['id'], args.dry_run)
            if last_year:
                rows = carried(cur, last_year)
                if rows:                         # none = the ERP table is being rebuilt; keep what is there
                    replace_tab(cur, 'plant_indent_lines', BUY_COLS, {'fy': f'FY{CARRY_FY}', 'kind': 'Opex'}, rows, f['id'], args.dry_run)
                else:
                    log.warning('FY%d Opex: no line with a PO received or billed since April; left as it was', CARRY_FY)
        conn.rollback() if args.dry_run else conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
