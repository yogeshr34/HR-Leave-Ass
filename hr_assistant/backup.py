"""Consistent copies of the SQLite databases, safe while the app is running.

    python -m hr_assistant.backup                  # into HR_BACKUP_DIR, keeping the newest HR_BACKUP_KEEP
    python -m hr_assistant.backup --out D:/backups --keep 14

Uses SQLite's online backup API, so a copy is never half-written even while
requests are writing. Each run writes ``hr-<timestamp>.db`` (and
``chat-<timestamp>.db`` when chat sessions are stored in a file), then deletes
the oldest copies beyond ``--keep``. To restore, stop the app and copy a backup
over the database file.
"""

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import make_url

from .config import Settings


def sqlite_path(database_url: str) -> Path | None:
    """The file behind a sqlite:/// URL, or None for in-memory and other databases."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return Path(url.database)


def copy_database(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    src, dst = sqlite3.connect(source), sqlite3.connect(partial)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    partial.replace(target)


def backup(settings: Settings, out: Path | None = None, keep: int | None = None,
           now: datetime | None = None) -> list[Path]:
    out = Path(out or settings.backup_dir)
    keep = settings.backup_keep if keep is None else keep
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    written = []
    for prefix, source in (("hr", sqlite_path(settings.database_url)), ("chat", settings.chat_state_path)):
        if source is None or not Path(source).exists():
            continue
        target = out / f"{prefix}-{stamp}.db"
        copy_database(Path(source), target)
        written.append(target)
        for old in sorted(out.glob(f"{prefix}-*.db"))[:-keep] if keep > 0 else []:
            old.unlink()
    return written


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("--out", type=Path, help="Backup folder (default: HR_BACKUP_DIR)")
    cli.add_argument("--keep", type=int, help="How many copies of each database to keep (default: HR_BACKUP_KEEP)")
    args = cli.parse_args(argv)
    written = backup(Settings.from_env(), args.out, args.keep)
    for path in written:
        print(f"Wrote {path}")
    if not written:
        print("Nothing to back up: no SQLite database file is configured.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
