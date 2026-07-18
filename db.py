"""
db.py — SQLite schema + all database operations.
Single source of truth for everything persisted.

BATCH INVARIANT (decided 11 June 2026, design §8.9):
  tts_batches rows are NEVER deleted directly — only status-reset.
  pages.batch_id has no FK constraint (SQLite cannot ALTER TABLE ADD COLUMN
  with an FK), so orphan prevention is by construction: this module exposes
  no batch-delete function. Deleting a book cascades both pages and batches
  via the books FK, which is the only legitimate deletion path.
"""

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import config

log = logging.getLogger(__name__)


# ── Connection ────────────────────────────────────────────────────────────────

@contextmanager
def get_conn():
    """
    Context manager that yields an open SQLite connection.
    Commits on clean exit. Rolls back and re-raises on any exception.
    Always closes — no file handle leaks.

    Usage (unchanged from before):
        with get_conn() as conn:
            conn.execute(...)
    """
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")   # enforce ON DELETE CASCADE
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()                           # always closes — no leaks


# ── Schema ────────────────────────────────────────────────────────────────────

def init_db():
    # WAL mode is a persistent DB-level setting that must be set outside
    # a transaction. We use a raw connection for this one pragma only.
    _set_wal()

    # Schema creation + migration in a single atomic transaction.
    # If this is interrupted mid-way, the whole thing rolls back cleanly.
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                source_file TEXT,
                total_pages INTEGER DEFAULT 0,
                added_at    TEXT NOT NULL,
                ocr_engine  TEXT DEFAULT 'gemini'
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id     TEXT NOT NULL,
                page_number INTEGER NOT NULL,
                raw_text    TEXT NOT NULL,
                audio_path  TEXT,
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                UNIQUE (book_id, page_number)
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chapters (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id     TEXT NOT NULL,
                title       TEXT NOT NULL,
                start_page  INTEGER NOT NULL,
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                UNIQUE (book_id, title, start_page)
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bookmarks (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id      TEXT UNIQUE NOT NULL,
                current_page INTEGER DEFAULT 1,
                updated_at   TEXT NOT NULL,
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_log (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                service   TEXT NOT NULL,
                called_at TEXT NOT NULL,
                month     TEXT NOT NULL
            )""")

        # Trace events — the pipeline's decision log, per book (trace panel).
        # Append-only; deleted only via book-deletion FK cascade.
        # level: 'info' | 'ok' | 'warn' | 'error'
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trace_events (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id TEXT NOT NULL,
                ts      TEXT NOT NULL,
                stage   TEXT NOT NULL,
                level   TEXT NOT NULL DEFAULT 'info',
                message TEXT NOT NULL,
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
            )""")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_trace_book
            ON trace_events(book_id, id)""")

        # TTS batches — one row per TTS API call; the audio-storage unit.
        # Pages point into a batch via proportional char offsets (design §4).
        # status: 'pending' | 'processing' | 'done' | 'failed'
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tts_batches (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id          TEXT NOT NULL,
                batch_index      INTEGER NOT NULL,
                status           TEXT NOT NULL DEFAULT 'pending',
                model            TEXT,
                audio_path       TEXT,
                total_chars      INTEGER NOT NULL,
                duration_seconds REAL,
                created_at       TEXT NOT NULL,
                synthesized_at   TEXT,
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                UNIQUE (book_id, batch_index)
            )""")

        # Migrations: add columns if upgrading from an earlier schema version.
        # Safe to run every time — only fires if the column is missing.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pages)").fetchall()]
        if "audio_path" not in cols:
            conn.execute("ALTER TABLE pages ADD COLUMN audio_path TEXT")
            log.info("[db] Migrated: added audio_path column")
        # batch_id intentionally has no FK — SQLite cannot ADD COLUMN with an
        # FK constraint. Orphan prevention: see BATCH INVARIANT at top of file.
        if "batch_id" not in cols:
            conn.execute("ALTER TABLE pages ADD COLUMN batch_id INTEGER")
            conn.execute("ALTER TABLE pages ADD COLUMN char_offset_start INTEGER")
            conn.execute("ALTER TABLE pages ADD COLUMN char_offset_end INTEGER")
            log.info("[db] Migrated: added batch_id, char_offset_start, "
                     "char_offset_end columns")

        # Crash recovery: a batch stuck in 'processing' means the app died
        # mid-synthesis (power cut, Ctrl+C). Reset to 'pending' — the audio
        # was never confirmed written, so re-synthesis is the correct state.
        reset = conn.execute(
            "UPDATE tts_batches SET status = 'pending' WHERE status = 'processing'"
        ).rowcount
        if reset:
            log.warning("[db] Reset %d batch(es) stuck in 'processing' "
                        "(interrupted synthesis)", reset)

    log.info("[db] Initialised → %s", config.DB_PATH)


def _set_wal():
    """Set WAL journal mode. Persistent on the DB file. Called once at init."""
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()


# ── TTS batches ───────────────────────────────────────────────────────────────
#
# NOTE: no delete_batch() exists, by design. Reset status instead.
# Book deletion cascades batches via the books FK.

def create_batch_with_pages(book_id: str, batch_index: int,
                            page_offsets: list, total_chars: int) -> int:
    """
    Create one batch row and assign its member pages, atomically.

    page_offsets: list of (page_number, char_offset_start, char_offset_end)
                  in reading order, offsets cumulative within the batch.

    One transaction — a crash cannot leave a batch row without page
    assignments, or pages pointing at a batch that was never created.
    Returns the new batch id.
    """
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO tts_batches
               (book_id, batch_index, status, total_chars, created_at)
               VALUES (?, ?, 'pending', ?, ?)""",
            (book_id, batch_index, total_chars,
             datetime.now(timezone.utc).isoformat())
        )
        batch_id = cur.lastrowid
        conn.executemany(
            """UPDATE pages
               SET batch_id = ?, char_offset_start = ?, char_offset_end = ?
               WHERE book_id = ? AND page_number = ?""",
            [(batch_id, start, end, book_id, page_num)
             for page_num, start, end in page_offsets]
        )
    return batch_id


def get_batch(batch_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM tts_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    return dict(row) if row else None


def get_batch_for_page(book_id: str, page_number: int):
    """Return the batch dict for a page, or None if the page is unbatched."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT tb.* FROM tts_batches tb
               JOIN pages p ON p.batch_id = tb.id
               WHERE p.book_id = ? AND p.page_number = ?""",
            (book_id, page_number)
        ).fetchone()
    return dict(row) if row else None


def get_batch_pages(batch_id: int):
    """
    Member pages of a batch in reading order, with offsets.
    Used for batch-text assembly at synthesis time and for the
    frontend page-sync map (design §6.1).
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT page_number, raw_text, char_offset_start, char_offset_end
               FROM pages WHERE batch_id = ? ORDER BY page_number""",
            (batch_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_next_batch(book_id: str, batch_index: int):
    """The batch after batch_index in reading order, or None. For prefetch."""
    with get_conn() as conn:
        row = conn.execute(
            """SELECT * FROM tts_batches
               WHERE book_id = ? AND batch_index > ?
               ORDER BY batch_index LIMIT 1""",
            (book_id, batch_index)
        ).fetchone()
    return dict(row) if row else None


def get_unbatched_pages(book_id: str):
    """Pages not yet assigned to any batch, in reading order. Resume-safe:
    re-running batch assembly only ever touches these."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT page_number, raw_text FROM pages
               WHERE book_id = ? AND batch_id IS NULL
               ORDER BY page_number""",
            (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def get_max_batch_index(book_id: str) -> int:
    """Highest batch_index for a book, or -1 if no batches exist yet."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(batch_index) AS mx FROM tts_batches WHERE book_id = ?",
            (book_id,)
        ).fetchone()
    return row["mx"] if row and row["mx"] is not None else -1


def set_batch_processing(batch_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE tts_batches SET status = 'processing' WHERE id = ?",
            (batch_id,)
        )


def set_batch_done(batch_id: int, model: str, audio_path: str,
                   duration_seconds: float | None):
    with get_conn() as conn:
        conn.execute(
            """UPDATE tts_batches
               SET status = 'done', model = ?, audio_path = ?,
                   duration_seconds = ?, synthesized_at = ?
               WHERE id = ?""",
            (model, audio_path, duration_seconds,
             datetime.now(timezone.utc).isoformat(), batch_id)
        )


def set_batch_failed(batch_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE tts_batches SET status = 'failed' WHERE id = ?",
            (batch_id,)
        )


def reset_batch(batch_id: int):
    """
    Reset a batch for re-synthesis: status → 'pending', audio fields cleared.
    This is the upgrade path (design §8.1): delete the batch's audio file
    from disk, play any member page — the serving layer detects the missing
    file, calls this, and re-synthesizes with normal engine priority
    (Gemini first).
    """
    with get_conn() as conn:
        conn.execute(
            """UPDATE tts_batches
               SET status = 'pending', model = NULL, audio_path = NULL,
                   duration_seconds = NULL, synthesized_at = NULL
               WHERE id = ?""",
            (batch_id,)
        )


# ── Audio cache (legacy per-page; kept for pre-batching audio) ───────────────

def get_audio_path(book_id: str, page_number: int):
    """Return cached audio path string if the file exists on disk, else None."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT audio_path FROM pages WHERE book_id = ? AND page_number = ?",
            (book_id, page_number)
        ).fetchone()
    if row and row["audio_path"]:
        from pathlib import Path
        path = Path(row["audio_path"])
        return str(path) if path.exists() else None
    return None


def save_audio_path(book_id: str, page_number: int, audio_path: str):
    """Store the path to a cached audio file for a page."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE pages SET audio_path = ? WHERE book_id = ? AND page_number = ?",
            (audio_path, book_id, page_number)
        )


# ── Books ─────────────────────────────────────────────────────────────────────

def insert_book(book_id, title, source_file, ocr_engine="gemini"):
    with get_conn() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO books (id, title, source_file, added_at, ocr_engine)
               VALUES (?, ?, ?, ?, ?)""",
            (book_id, title, str(source_file),
             datetime.now(timezone.utc).isoformat(), ocr_engine)
        )


def update_book_page_count(book_id):
    with get_conn() as conn:
        conn.execute(
            """UPDATE books SET total_pages =
               (SELECT COUNT(*) FROM pages WHERE book_id = ?) WHERE id = ?""",
            (book_id, book_id)
        )


def list_books():
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT b.*, bm.current_page
               FROM books b
               LEFT JOIN bookmarks bm ON bm.book_id = b.id
               ORDER BY b.added_at DESC"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_book(book_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM books WHERE id = ?", (book_id,)
        ).fetchone()
    return dict(row) if row else None


def delete_book(book_id):
    # Cascades pages AND tts_batches via FK — the only legitimate path
    # by which batch rows are ever deleted (see BATCH INVARIANT).
    with get_conn() as conn:
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))


# ── Pages ─────────────────────────────────────────────────────────────────────

def insert_page(book_id, page_number, raw_text):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO pages (book_id, page_number, raw_text)
               VALUES (?, ?, ?)
               ON CONFLICT (book_id, page_number) DO UPDATE
               SET raw_text = excluded.raw_text""",
            (book_id, page_number, raw_text)
        )


def get_page(book_id, page_number):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM pages WHERE book_id = ? AND page_number = ?",
            (book_id, page_number)
        ).fetchone()
    return dict(row) if row else None


# ── Bookmarks ─────────────────────────────────────────────────────────────────

def save_bookmark(book_id, page_number):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO bookmarks (book_id, current_page, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT (book_id) DO UPDATE
               SET current_page = excluded.current_page,
                   updated_at   = excluded.updated_at""",
            (book_id, page_number, datetime.now(timezone.utc).isoformat())
        )


def get_bookmark(book_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT current_page FROM bookmarks WHERE book_id = ?", (book_id,)
        ).fetchone()
    return row["current_page"] if row else 1


# ── Chapters ──────────────────────────────────────────────────────────────────

def insert_chapter(book_id, title, start_page):
    with get_conn() as conn:
        # OR IGNORE: calling this twice with the same args is safe
        conn.execute(
            "INSERT OR IGNORE INTO chapters (book_id, title, start_page) VALUES (?, ?, ?)",
            (book_id, title, start_page)
        )


def get_chapters(book_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chapters WHERE book_id = ? ORDER BY start_page",
            (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_chapter(chapter_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM chapters WHERE id = ?", (chapter_id,))


# ── Trace events (pipeline decision log — trace panel) ───────────────────────

def add_trace(book_id: str, stage: str, message: str, level: str = "info"):
    """
    Append one pipeline-decision event for a book.

    MUST NEVER break the pipeline: any DB error here is logged and swallowed.
    Tracing is observability, not state — a failed trace write must not fail
    an ingest or a synthesis.
    """
    try:
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO trace_events (book_id, ts, stage, level, message)
                   VALUES (?, ?, ?, ?, ?)""",
                (book_id, datetime.now(timezone.utc).isoformat(),
                 stage, level, message)
            )
    except Exception as e:
        log.warning("[trace] event write failed (ignored): %s", e)


def get_trace(book_id: str, limit: int = None):
    """
    Trace events for a book, oldest first (execution-log order).
    When a book has more events than the limit, the NEWEST are kept —
    the panel follows live processing, so dropping the tail would freeze
    it exactly when a big book needs it (review finding, 2026-07-19).
    """
    limit = limit or config.TRACE_EVENT_LIMIT
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT ts, stage, level, message FROM (
                   SELECT id, ts, stage, level, message FROM trace_events
                   WHERE book_id = ? ORDER BY id DESC LIMIT ?
               ) ORDER BY id""",
            (book_id, limit)
        ).fetchall()
    return [dict(r) for r in rows]


def get_batches(book_id: str):
    """All batches for a book in reading order. Used for trace backfill."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT * FROM tts_batches WHERE book_id = ?
               ORDER BY batch_index""",
            (book_id,)
        ).fetchall()
    return [dict(r) for r in rows]


# ── API Usage ─────────────────────────────────────────────────────────────────

def log_api_call(service: str):
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO api_log (service, called_at, month) VALUES (?, ?, ?)",
            (service, datetime.now(timezone.utc).isoformat(), month)
        )


def get_daily_usage():
    """
    Return API call counts for today, reset at midnight Pacific Time.
    Matches Gemini's actual quota reset schedule.
    zoneinfo is stdlib in Python 3.9+ — no pip install required.
    """
    from zoneinfo import ZoneInfo
    pt = ZoneInfo("America/Los_Angeles")
    now_pt = datetime.now(pt)
    start_of_day_pt = now_pt.replace(hour=0, minute=0, second=0, microsecond=0)
    start_of_day_utc = start_of_day_pt.astimezone(timezone.utc).isoformat()

    with get_conn() as conn:
        rows = conn.execute(
            """SELECT service, COUNT(*) as count FROM api_log
               WHERE called_at >= ? GROUP BY service""",
            (start_of_day_utc,)
        ).fetchall()
    usage = {"gemini_ocr": 0, "gemini_tts": 0}
    for r in rows:
        usage[r["service"]] = r["count"]
    return usage
