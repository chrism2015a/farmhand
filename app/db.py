"""SQLite storage. One connection, used only from the event loop thread.

Code between two awaits is atomic, and every multi-statement change runs inside
``tx()``. Never await inside a ``tx()`` block.
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.environ.get("FARMHAND_DATA", "./data"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS shops (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, ck TEXT NOT NULL, cs TEXT NOT NULL,
  auth_mode TEXT NOT NULL DEFAULT 'basic', enabled INTEGER NOT NULL DEFAULT 1,
  import_statuses TEXT NOT NULL DEFAULT '["processing"]', done_status TEXT NOT NULL DEFAULT 'completed',
  tracking_plugin TEXT, cursor TEXT, product_cursor TEXT, swept_at TEXT, products_at TEXT,
  last_ok TEXT, last_error TEXT, alerted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY, shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
  woo_pid INTEGER NOT NULL, woo_vid INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL, variant TEXT NOT NULL DEFAULT '',
  sku TEXT NOT NULL DEFAULT '', image TEXT, digital INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
  attrs TEXT NOT NULL DEFAULT '[]', mode TEXT, ignore_options INTEGER NOT NULL DEFAULT 0,
  UNIQUE (shop_id, woo_pid, woo_vid));
CREATE INDEX IF NOT EXISTS ix_products_sku ON products(sku COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS parts (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, file_id INTEGER, file_name TEXT, plate_id INTEGER, plate_name TEXT,
  per_plate INTEGER NOT NULL DEFAULT 1, target_model TEXT, printer_id INTEGER, colors TEXT NOT NULL DEFAULT '[]',
  print_seconds INTEGER, grams REAL, on_shelf INTEGER NOT NULL DEFAULT 0, keep_min INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS product_parts (
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
  part_id INTEGER NOT NULL REFERENCES parts(id), qty INTEGER NOT NULL, PRIMARY KEY (product_id, part_id));
CREATE TABLE IF NOT EXISTS stock_log (
  id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE, at TEXT NOT NULL,
  delta INTEGER NOT NULL, balance INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, shop_id INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE, woo_id INTEGER NOT NULL,
  number TEXT NOT NULL, woo_status TEXT NOT NULL, country TEXT, total TEXT, currency TEXT, shipping TEXT,
  has_note INTEGER NOT NULL DEFAULT 0, placed_at TEXT NOT NULL, ship_by TEXT, state TEXT NOT NULL DEFAULT 'todo',
  approved INTEGER NOT NULL DEFAULT 0, set_aside INTEGER NOT NULL DEFAULT 0, released_at TEXT, pending_items TEXT,
  leftover INTEGER NOT NULL DEFAULT 0, error TEXT, carrier TEXT, tracking TEXT, tracking_url TEXT,
  tracking_posted INTEGER NOT NULL DEFAULT 0, closed_at TEXT, archived INTEGER NOT NULL DEFAULT 0,
  UNIQUE (shop_id, woo_id));
CREATE INDEX IF NOT EXISTS ix_orders_state ON orders(state, archived);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, line_id INTEGER NOT NULL,
  product_id INTEGER REFERENCES products(id) ON DELETE SET NULL, name TEXT NOT NULL, sku TEXT NOT NULL DEFAULT '',
  qty INTEGER NOT NULL, options TEXT NOT NULL DEFAULT '[]', skip INTEGER NOT NULL DEFAULT 0, UNIQUE (order_id, line_id));
CREATE TABLE IF NOT EXISTS designs (
  order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, line_id INTEGER NOT NULL,
  mode TEXT NOT NULL, w REAL NOT NULL, h REAL NOT NULL, state TEXT NOT NULL DEFAULT 'fetch', error TEXT,
  tries INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0, preview TEXT, source_id INTEGER, source_name TEXT,
  part_id INTEGER REFERENCES parts(id), filaments INTEGER, picked INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (order_id, line_id));
CREATE TABLE IF NOT EXISTS needs (
  order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, part_id INTEGER NOT NULL REFERENCES parts(id),
  qty INTEGER NOT NULL, allocated INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (order_id, part_id));
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id), order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,
  name TEXT NOT NULL, label TEXT, bb_id INTEGER, target INTEGER NOT NULL, per_plate INTEGER NOT NULL, spec TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'sending', credited INTEGER NOT NULL DEFAULT 0, last_completed INTEGER NOT NULL DEFAULT 0,
  pending INTEGER NOT NULL DEFAULT 0, printing INTEGER NOT NULL DEFAULT 0, error TEXT, close_remote INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_batches_state ON batches(state);
CREATE TABLE IF NOT EXISTS plate_log (
  id INTEGER PRIMARY KEY, part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE, at TEXT NOT NULL,
  good INTEGER NOT NULL, failed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS printed (
  order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, line_id INTEGER NOT NULL,
  told INTEGER NOT NULL, PRIMARY KEY (order_id, line_id));
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, at TEXT NOT NULL, text TEXT NOT NULL);
"""

# Columns added since the first version; older databases get them on start.
ADDED = {
    "needs": {"own": "INTEGER NOT NULL DEFAULT 0", "choice": "TEXT"},
    "parts": {"printer_name": "TEXT", "one_off": "INTEGER NOT NULL DEFAULT 0"},
    "shops": {"product_run": "TEXT", "filament_stock": "INTEGER NOT NULL DEFAULT 0"},
    "products": {"stamp": "TEXT", "seen_run": "TEXT", "own_files": "INTEGER NOT NULL DEFAULT 0"},
    "orders": {"pickup": "INTEGER NOT NULL DEFAULT 0"},
    "batches": {"last_failed": "INTEGER NOT NULL DEFAULT 0", "reprint": "INTEGER NOT NULL DEFAULT 0",
                "to_count": "INTEGER NOT NULL DEFAULT 0", "own": "INTEGER NOT NULL DEFAULT 0"},
}

_conn: sqlite3.Connection | None = None


def connect(path: str | None = None) -> sqlite3.Connection:
    global _conn
    if path is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = str(DATA_DIR / "farmhand.db")
    _conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.execute("PRAGMA foreign_keys=ON")
    _conn.execute("PRAGMA busy_timeout=5000")
    _conn.executescript(SCHEMA)
    for table, columns in ADDED.items():
        have = {r["name"] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    return _conn


def run(sql: str, *args) -> sqlite3.Cursor:
    assert _conn is not None, "database not open"
    return _conn.execute(sql, args)


def rows(sql: str, *args) -> list[dict]:
    return [dict(r) for r in run(sql, *args).fetchall()]


def one(sql: str, *args) -> dict | None:
    r = run(sql, *args).fetchone()
    return dict(r) if r else None


def val(sql: str, *args):
    r = run(sql, *args).fetchone()
    return r[0] if r else None


@contextmanager
def tx():
    """A transaction. Nested use joins the outer one."""
    assert _conn is not None
    if _conn.in_transaction:
        yield
        return
    _conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        _conn.execute("ROLLBACK")
        raise
    _conn.execute("COMMIT")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


DEFAULTS = {
    "auto_send": False,
    "manual_start": False,
    "ask_at_send": False,
    "handling_days": 3,
    "poll_minutes": 2,
    "bb_url": "",
    "bb_key": "",
    "fm_url": "",
    "fm_key": "",
    "fm_printers": {},
    "notify_filament": True,
    "public_url": "",
    "frame_urls": [],
    "notify_todo": True,
    "notify_new": False,
    "notify_pack": False,
    "notify_down": True,
    "badge": True,
    "biz_name": "",
    "biz_line": "",
    "carriers": [
        {"name": "Royal Mail", "url": "https://www.royalmail.com/track-your-item#/tracking-results/{n}"},
        {"name": "Evri", "url": "https://www.evri.com/track/parcel/{n}/details"},
        {"name": "DPD", "url": "https://www.dpd.co.uk/apps/tracking/?reference={n}"},
        {"name": "Parcelforce", "url": "https://www.parcelforce.com/track-trace?trackNumber={n}"},
        {"name": "DHL", "url": "https://www.dhl.com/gb-en/home/tracking.html?tracking-id={n}"},
        {"name": "UPS", "url": "https://www.ups.com/track?tracknum={n}"},
        {"name": "FedEx", "url": "https://www.fedex.com/fedextrack/?trknbr={n}"},
    ],
}


def get(k: str):
    v = val("SELECT v FROM settings WHERE k=?", k)
    return json.loads(v) if v is not None else DEFAULTS.get(k)


def put(k: str, v) -> None:
    run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, json.dumps(v))
