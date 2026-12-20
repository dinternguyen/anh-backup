"""Hàng đợi: mỗi ảnh được đẩy lên Google Photos và Dropbox song song, độc lập nhau."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from pathlib import Path

from .config import Config
from .db import DB, PROVIDERS
from .providers import AuthError, Provider, UploadError

log = logging.getLogger("anh.worker")

# pending   : chờ tải (kể cả đang đợi tới lượt thử lại)
# uploading : đang tải
# done      : xong
# failed    : hỏng hẳn (lỗi vĩnh viễn hoặc hết số lần thử) -> bấm Thử lại trên dashboard
# skipped   : bỏ qua theo yêu cầu


def backoff(attempts: int) -> int:
    base = min(30 * 2 ** max(attempts - 1, 0), 6 * 3600)
    return int(base * random.uniform(1.0, 1.5))


class Worker:
    def __init__(self, cfg: Config, db: DB, providers: dict[str, Provider]):
        self.cfg, self.db, self.providers = cfg, db, providers
        self.sem = {p: asyncio.Semaphore(self.limit(p)) for p in PROVIDERS}
        self.active: set[tuple[str, int]] = set()
        self.wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    def limit(self, p: str) -> int:
        return max(1, getattr(self.cfg, f"{p}_workers", 0) or self.cfg.workers_per_provider)

    def start(self) -> None:
        # ảnh đang tải dở khi server tắt -> đưa lại vào hàng đợi
        for p in PROVIDERS:
            self.db.x(f"UPDATE items SET {p}_status='pending' WHERE {p}_status='uploading'")
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def kick(self) -> None:
        self.wake.set()

    async def _loop(self) -> None:
        last_clean = 0.0
        while True:
            if time.time() - last_clean > 3600:
                last_clean = time.time()
                self.clean_tmp()
            try:
                self.tick()
            except Exception:  # không để vòng lặp chết
                log.exception("tick")
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    def clean_tmp(self, max_age: int = 3600) -> int:
        """Xóa file tạm của các lần tải bị đứt giữa chừng (iPhone mất mạng, hết giờ...)."""
        n = 0
        d = self.cfg.inbox / ".tmp"
        try:
            for f in d.iterdir():
                try:
                    if f.is_file() and time.time() - f.stat().st_mtime > max_age:
                        f.unlink()
                        n += 1
                except OSError:
                    pass
        except OSError:
            pass
        if n:
            log.info("đã dọn %s file tạm", n)
        return n

    def tick(self) -> None:
        now = int(time.time())
        for p, prov in self.providers.items():
            if not prov.ready:
                continue
            free = self.limit(p) - sum(1 for a in self.active if a[0] == p)
            if free <= 0:
                continue
            rows = self.db.q(
                f"SELECT * FROM items WHERE {p}_status='pending' AND {p}_next_at<=? "
                f"ORDER BY {p}_next_at, id LIMIT ?", (now, free + len(self.active)))
            for r in rows:
                if free <= 0:
                    break
                if (p, r["id"]) in self.active:
                    continue
                self.active.add((p, r["id"]))
                free -= 1
                asyncio.create_task(self._run(p, dict(r)))

    async def _run(self, p: str, item: dict) -> None:
        iid = item["id"]
        try:
            async with self.sem[p]:
                self.db.x(f"UPDATE items SET {p}_status='uploading', {p}_attempts={p}_attempts+1 WHERE id=?", (iid,))
                attempts = item[f"{p}_attempts"] + 1
                path = Path(item["local_path"] or "")
                try:
                    if not item["local_path"] or not path.exists():
                        raise UploadError("File trên VPS không còn, cần gửi lại từ iPhone", permanent=True)
                    ref = await self.providers[p].upload(path, item)
                except AuthError as e:
                    # tài khoản có vấn đề: giữ pending, không tính lượt thử
                    self.db.x(f"UPDATE items SET {p}_status='pending', {p}_attempts={p}_attempts-1, "
                              f"{p}_error=?, {p}_next_at=? WHERE id=?",
                              (str(e)[:500], int(time.time()) + 60, iid))
                    return
                except UploadError as e:
                    self._fail(p, iid, attempts, str(e), e.permanent, e.retry_after)
                    return
                except Exception as e:  # mạng, timeout...
                    self._fail(p, iid, attempts, f"{type(e).__name__}: {e}", False, None)
                    return
                self.db.x(f"UPDATE items SET {p}_status='done', {p}_error=NULL, {p}_ref=?, "
                          f"{p}_done_at=? WHERE id=?", (ref[:500], int(time.time()), iid))
                self._maybe_finish(iid)
        finally:
            self.active.discard((p, iid))
            self.kick()

    def _fail(self, p: str, iid: int, attempts: int, msg: str, permanent: bool, retry_after: int | None) -> None:
        log.warning("%s #%s lần %s: %s", p, iid, attempts, msg)
        if permanent or attempts >= self.cfg.max_attempts:
            self.db.x(f"UPDATE items SET {p}_status='failed', {p}_error=? WHERE id=?", (msg[:500], iid))
        else:
            wait = max(backoff(attempts), retry_after or 0)
            self.db.x(f"UPDATE items SET {p}_status='pending', {p}_error=?, {p}_next_at=? WHERE id=?",
                      (msg[:500], int(time.time()) + wait, iid))

    def _maybe_finish(self, iid: int) -> None:
        r = self.db.one("SELECT * FROM items WHERE id=?", (iid,))
        if not r:
            return
        if all(r[f"{p}_status"] in ("done", "skipped") for p in PROVIDERS):
            self.db.x("UPDATE items SET done_at=? WHERE id=?", (int(time.time()), iid))
            if not self.cfg.keep_local and r["local_path"]:
                try:
                    Path(r["local_path"]).unlink(missing_ok=True)
                except OSError:
                    log.exception("xóa %s", r["local_path"])
                self.db.x("UPDATE items SET local_path=NULL WHERE id=?", (iid,))
