"""SQLite: ảnh, tài khoản, thiết bị, cài đặt."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

PROVIDERS = ("google", "dropbox")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE,
  asset_key TEXT,
  filename TEXT NOT NULL,
  size INTEGER NOT NULL,
  mime TEXT NOT NULL,
  taken_at INTEGER,
  device_id INTEGER,
  local_path TEXT,
  created_at INTEGER NOT NULL,
  done_at INTEGER,
  google_status TEXT NOT NULL DEFAULT 'pending',
  google_error TEXT,
  google_attempts INTEGER NOT NULL DEFAULT 0,
  google_next_at INTEGER NOT NULL DEFAULT 0,
  google_ref TEXT,
  google_done_at INTEGER,
  dropbox_status TEXT NOT NULL DEFAULT 'pending',
  dropbox_error TEXT,
  dropbox_attempts INTEGER NOT NULL DEFAULT 0,
  dropbox_next_at INTEGER NOT NULL DEFAULT 0,
  dropbox_ref TEXT,
  dropbox_done_at INTEGER
);
CREATE INDEX IF NOT EXISTS items_created ON items(created_at);
CREATE INDEX IF NOT EXISTS items_key ON items(asset_key);
CREATE TABLE IF NOT EXISTS accounts (
  provider TEXT PRIMARY KEY,
  data TEXT NOT NULL,
  connected_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  created_at INTEGER NOT NULL,
  last_seen INTEGER,
  uploads INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS oauth_states (
  state TEXT PRIMARY KEY, provider TEXT NOT NULL, created_at INTEGER NOT NULL
);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()

    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        r = self.q(sql, args)
        return r[0] if r else None

    def x(self, sql: str, args=()) -> int:
        """UPDATE/DELETE: trả số dòng bị đổi."""
        with self.lock:
            return self.conn.execute(sql, args).rowcount

    def ins(self, sql: str, args=()) -> int:
        """INSERT: trả id mới."""
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    # settings
    def get(self, k: str, default: str | None = None) -> str | None:
        r = self.one("SELECT v FROM settings WHERE k=?", (k,))
        return r["v"] if r else default

    def set(self, k: str, v: str) -> None:
        self.x("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    # accounts
    def account(self, provider: str) -> dict | None:
        r = self.one("SELECT data FROM accounts WHERE provider=?", (provider,))
        return json.loads(r["data"]) if r else None

    def save_account(self, provider: str, data: dict) -> None:
        with self.lock:
            r = self.one("SELECT connected_at FROM accounts WHERE provider=?", (provider,))
            ts = r["connected_at"] if r else int(time.time())
            self.x(
                "INSERT INTO accounts(provider,data,connected_at) VALUES(?,?,?) "
                "ON CONFLICT(provider) DO UPDATE SET data=excluded.data",
                (provider, json.dumps(data), ts),
            )

    def drop_account(self, provider: str) -> None:
        self.x("DELETE FROM accounts WHERE provider=?", (provider,))
