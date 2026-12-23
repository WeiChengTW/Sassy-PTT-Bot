"""每日備份 chat.db：SQLite 線上備份（WAL 下直接 cp 會拿到不完整的檔）→ 檢查 → gzip → 輪替。

還原：停掉 bot，gunzip -c data/backups/chat-YYYYMMDD.db.gz > data/chat.db，
刪掉 data/chat.db-wal 與 data/chat.db-shm，再啟動。
"""
import gzip
import logging
import os
import shutil
import sqlite3
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)
KEEP = 14


def backup_db(dest_dir: Path | None = None, today: date | None = None, keep: int = KEEP) -> Path:
    from travel.db import DB_PATH
    src_path = Path(os.getenv("DB_PATH", DB_PATH))
    dest_dir = dest_dir or src_path.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)   # 內含全部聊天紀錄
    final = dest_dir / f"chat-{(today or date.today()):%Y%m%d}.db.gz"
    raw = dest_dir / ".chat-backup.tmp"
    packed = dest_dir / ".chat-backup.tmp.gz"
    try:
        src, dst = sqlite3.connect(src_path, timeout=30), sqlite3.connect(raw)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if check != "ok":
            raise RuntimeError(f"備份檔檢查失敗: {check}")
        with open(raw, "rb") as f, gzip.open(packed, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g)
        os.chmod(packed, 0o600)
        packed.replace(final)
    finally:
        for p in (raw, packed):
            p.unlink(missing_ok=True)
    for old in sorted(dest_dir.glob("chat-*.db.gz"))[:-keep]:
        old.unlink()
    return final


def run_daily_backup() -> None:
    try:
        path = backup_db()
        logger.info(f"[BACKUP] 完成 {path.name}（{path.stat().st_size / 1e6:.1f} MB）")
    except Exception as e:
        logger.error(f"[BACKUP] 失敗: {e}")
