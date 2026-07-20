"""
app.py — Flask application entry point.
"""

import logging
import logging.handlers
import os
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()   # must run before any module reads GEMINI_API_KEY


from flask import Flask, jsonify, render_template, request, send_file, make_response
from werkzeug.utils import secure_filename

import config
import db
import pipeline
import tts as tts_module

# ── Logging ───────────────────────────────────────────────────────────────────
# Configured once here, at the top, before anything else runs.
# Every module that calls logging.getLogger(__name__) automatically routes here.

logging.basicConfig(
    level   = logging.INFO,
    format  = "%(asctime)s %(levelname)-8s %(name)s — %(message)s",
    handlers = [
        logging.FileHandler(config.BASE_DIR / "reader.log"),
        logging.StreamHandler(),          # also prints to console
    ]
)
log = logging.getLogger(__name__)

# ── App setup ─────────────────────────────────────────────────────────────────
app = Flask(__name__)

config.INBOX_DIR.mkdir(exist_ok=True)
(config.INBOX_DIR / "done").mkdir(exist_ok=True)
config.AUDIO_DIR.mkdir(exist_ok=True)

# init_db() runs at module load time — works with both `python app.py` AND
# WSGI servers (gunicorn, waitress) which import the module without running __main__.
db.init_db()


# ── Pages ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


# ── Books API ─────────────────────────────────────────────────────────────────

@app.route("/books")
def list_books():
    return jsonify(db.list_books())


@app.route("/books/<book_id>")
def get_book(book_id):
    book = db.get_book(book_id)
    if not book:
        return jsonify({"error": "Not found"}), 404
    return jsonify(book)


@app.route("/books/<book_id>", methods=["DELETE"])
def delete_book(book_id):
    if not db.get_book(book_id):
        return jsonify({"error": "Not found"}), 404
    db.delete_book(book_id)
    return jsonify({"ok": True})


# ── Pages API ─────────────────────────────────────────────────────────────────

@app.route("/books/<book_id>/pages/<int:page_num>")
def get_page(book_id, page_num):
    page     = db.get_page(book_id, page_num)
    bookmark = db.get_bookmark(book_id)
    if not page:
        return jsonify({"error": "Page not found"}), 404
    return jsonify({**page, "current_bookmark": bookmark})


@app.route("/books/<book_id>/pages/<int:page_num>/batch")
def get_page_batch(book_id, page_num):
    """
    Read-only batch membership for a page — used by the reader to render
    the two-leaf spread (partner page = next/prev page in the same batch).
    Does NOT assign batches or synthesize; a page with no batch yet just
    reports {"batch": None}.
    """
    page = db.get_page(book_id, page_num)
    if not page:
        return jsonify({"error": "Page not found"}), 404

    batch = db.get_batch_for_page(book_id, page_num)
    if not batch:
        return jsonify({"batch": None})

    pages = db.get_batch_pages(batch["id"])
    boundaries = [[p["page_number"], p["char_offset_start"], p["char_offset_end"]]
                  for p in pages]
    return jsonify({"batch": {
        "id":          batch["id"],
        "status":      batch["status"],
        "total_chars": batch["total_chars"],
        "pages":       boundaries,
        "last_page":   boundaries[-1][0] if boundaries else page_num,
    }})


# ── Bookmarks API ─────────────────────────────────────────────────────────────

@app.route("/books/<book_id>/bookmark", methods=["POST"])
def save_bookmark(book_id):
    data     = request.get_json() or {}
    page_num = data.get("page")
    if not page_num:
        return jsonify({"error": "Missing page"}), 400
    db.save_bookmark(book_id, page_num)
    return jsonify({"ok": True})


# ── Chapters API ──────────────────────────────────────────────────────────────

@app.route("/books/<book_id>/chapters")
def get_chapters(book_id):
    return jsonify(db.get_chapters(book_id))


@app.route("/books/<book_id>/chapters", methods=["POST"])
def add_chapter(book_id):
    data       = request.get_json() or {}
    title      = data.get("title")
    start_page = data.get("start_page")
    if not title or start_page is None:
        return jsonify({"error": "Missing required fields: title, start_page"}), 400
    try:
        start_page = int(start_page)
    except (TypeError, ValueError):
        return jsonify({"error": "start_page must be an integer"}), 400
    db.insert_chapter(book_id, title, start_page)
    return jsonify({"ok": True})


@app.route("/chapters/<int:chapter_id>", methods=["DELETE"])
def delete_chapter(chapter_id):
    db.delete_chapter(chapter_id)
    return jsonify({"ok": True})


# ── Upload ────────────────────────────────────────────────────────────────────

@app.route("/upload", methods=["POST"])
def upload():
    """
    POST multipart/form-data, field "file" → drop it into inbox/ for the
    existing watcher to pick up. No pipeline/watcher logic here — this
    route only validates and places the file; ingestion is unchanged.

    Atomic appear: save to inbox_tmp/ then os.replace() into inbox/ (same
    filesystem) so the watcher never sees a half-written file.
    """
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify({"error": "No file provided"}), 400

    name = secure_filename(file.filename)
    suffix = Path(name).suffix.lower()
    if not name or suffix not in pipeline.SUPPORTED:
        supported = ", ".join(sorted(pipeline.SUPPORTED))
        return jsonify({"error": f"Unsupported file type — allowed: {supported}"}), 400

    if (config.INBOX_DIR / name).exists() or (config.INBOX_DIR / "done" / name).exists():
        return jsonify({
            "error": "already in the inbox — rename the file if it's a different document"
        }), 409

    tmp_dir = config.BASE_DIR / "inbox_tmp"
    tmp_dir.mkdir(exist_ok=True)
    tmp_path = tmp_dir / name
    file.save(tmp_path)
    os.replace(tmp_path, config.INBOX_DIR / name)

    log.info("[upload] %s → inbox/", name)
    return jsonify({"ok": True, "name": name})


# ── Manual ingest (debug mode only) ──────────────────────────────────────────

@app.route("/ingest", methods=["POST"])
def manual_ingest():
    """
    POST {"path": "/absolute/path/to/file.jpg", "engine": "gemini"}
    Only available when Flask is running in debug mode.
    Useful for testing a specific file without dropping it into inbox.
    """
    if not app.debug:
        return jsonify({"error": "This endpoint is only available in debug mode"}), 403

    data      = request.get_json() or {}
    file_path = Path(data.get("path", ""))
    engine    = data.get("engine", config.DEFAULT_OCR_ENGINE)

    if not file_path.exists():
        return jsonify({"error": f"File not found: {file_path}"}), 404

    try:
        result = pipeline.ingest(file_path, engine=engine)
        return jsonify(result)
    except pipeline.QuotaExhaustedError as e:
        return jsonify({"error": str(e), "quota_exhausted": True}), 503
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        log.error("[ingest] Unexpected error: %s", e)
        return jsonify({"error": "Internal error — check reader.log"}), 500


# ── TTS API ───────────────────────────────────────────────────────────────────

@app.route("/books/<book_id>/pages/<int:page_num>/audio")
def page_audio(book_id, page_num):
    """
    Primary audio endpoint (design §5). The server owns batch contents —
    the client no longer sends text for book pages.

    Resolution order:
      1. Legacy per-page audio file (pre-batching) → serve as-is.
      2. Page has a batch → synthesize if needed, serve batch audio.
      3. Page unbatched (pre-batching book with no audio) → assign batches
         lazily, then synthesize. This is also how partially-ingested books
         heal themselves.

    Offset metadata rides in headers (same-origin fetch reads them freely):
      X-Seek-Fraction   char_offset_start / total_chars for THIS page
      X-Batch-Id        batch row id
      X-Batch-Last-Page last page_number in the batch (prefetch trigger)
      X-Batch-Pages     JSON [[page_number, start, end], …] for page sync
      X-Batch-Total-Chars  denominator for the frontend's reverse mapping
    """
    import json as _json

    page = db.get_page(book_id, page_num)
    if not page:
        return jsonify({"error": "Page not found"}), 404

    # 1. Legacy per-page audio
    legacy = db.get_audio_path(book_id, page_num)
    if legacy:
        mimetype = "audio/mpeg" if legacy.endswith(".mp3") else "audio/wav"
        resp = send_file(legacy, mimetype=mimetype)
        resp.headers["X-Seek-Fraction"] = "0"
        return resp

    # 2/3. Batched path (lazy assignment heals unbatched books)
    batch = db.get_batch_for_page(book_id, page_num)
    if not batch:
        pipeline.assign_batches(book_id)
        batch = db.get_batch_for_page(book_id, page_num)
        if not batch:
            return jsonify({"error": "Page could not be batched"}), 500

    if batch["total_chars"] == 0:
        return jsonify({"error": "Page has no text to speak"}), 422

    try:
        audio_path, mimetype = tts_module.synthesize_batch(batch["id"])
    except pipeline.QuotaExhaustedError as e:
        return jsonify({"error": str(e), "quota_exhausted": True}), 503
    except tts_module.TransientExhaustedError as e:
        return jsonify({"error": str(e), "transient": True}), 503
    except ValueError as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:
        log.error("[audio] Batch %s synthesis failed: %s", batch["id"], e)
        return jsonify({"error": str(e)}), 500

    batch = db.get_batch(batch["id"])      # refresh after synthesis
    pages = db.get_batch_pages(batch["id"])
    boundaries = [[p["page_number"], p["char_offset_start"], p["char_offset_end"]]
                  for p in pages]
    this = next(p for p in pages if p["page_number"] == page_num)
    fraction = (this["char_offset_start"] / batch["total_chars"]
                if batch["total_chars"] else 0)

    resp = send_file(str(audio_path), mimetype=mimetype)
    resp.headers["X-Seek-Fraction"]     = f"{fraction:.6f}"
    resp.headers["X-Batch-Id"]          = str(batch["id"])
    resp.headers["X-Batch-Last-Page"]   = str(boundaries[-1][0])
    resp.headers["X-Batch-Pages"]       = _json.dumps(boundaries)
    resp.headers["X-Batch-Total-Chars"] = str(batch["total_chars"])
    return resp


@app.route("/tts", methods=["POST"])
def tts():
    """
    POST {"book_id": "...", "page": 1, "text": "..."}
    Cache-first: serves existing audio file if already generated.
    Generates + caches on first request for each page.
    """
    data    = request.get_json() or {}
    text    = (data.get("text") or "").strip()
    book_id = data.get("book_id", "")

    try:
        page = int(data.get("page", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "page must be an integer"}), 400

    if not text:
        return jsonify({"error": "No text provided"}), 400

    try:
        # Cache-first path: book_id + page known
        if book_id and page:
            cached = db.get_audio_path(book_id, page)
            if cached:
                mimetype = "audio/mpeg" if cached.endswith(".mp3") else "audio/wav"
                return send_file(cached, mimetype=mimetype)

            # DB tracking (audio_path, api_log) handled inside synthesize_cached
            audio_path, mimetype = tts_module.synthesize_cached(book_id, page, text)
            return send_file(str(audio_path), mimetype=mimetype)

        # Fallback: no book context — generate in memory, no caching
        # api_log written inside synthesize() via _synthesize_gemini on success
        audio_bytes, mimetype = tts_module.synthesize(text)
        resp = make_response(audio_bytes)
        resp.headers["Content-Type"]   = mimetype
        resp.headers["Content-Length"] = str(len(audio_bytes))
        resp.headers["Cache-Control"]  = "no-cache"
        return resp

    except Exception as e:
        log.error("[tts] Error: %s", e)
        return jsonify({"error": str(e)}), 500


# ── Trace API (pipeline decision log — trace panel) ──────────────────────────

@app.route("/books/<book_id>/trace")
def book_trace(book_id):
    """
    The book's pipeline decision log, oldest first.

    Books ingested before trace_events existed get a synthesized history
    from what the DB already knows (book row + batches) — read-only, no
    events are written for them.

    Merge rule (review finding, 2026-07-19): a pre-trace book that later
    gains live events (a replayed batch, an upgrade re-synthesis) must NOT
    lose its reconstructed history — if the live events don't include the
    book's ingest, prepend the reconstructed prefix that predates them.
    """
    book = db.get_book(book_id)
    if not book:
        return jsonify({"error": "Not found"}), 404
    events = db.get_trace(book_id)
    if not events:
        events = _backfill_trace(book)
    elif not any(e["stage"] == "ingest" for e in events):
        first_live = events[0]["ts"]
        prefix = [e for e in _backfill_trace(book)
                  if (e["ts"] or "") < first_live]
        events = prefix + events
    return jsonify(events)


def _backfill_trace(book: dict) -> list:
    """Reconstruct a trace for a pre-trace-table book from existing rows."""
    engine_desc = {
        "pdfplumber": "classified text-native — extracted locally, zero API calls",
        "gemini":     "scanned/image — extracted with Gemini OCR",
        "tesseract":  "extracted with Tesseract OCR (offline)",
    }.get(book.get("ocr_engine"), f"extracted with {book.get('ocr_engine')}")
    events = [{
        "ts": book["added_at"], "stage": "ingest", "level": "ok",
        "message": (f"Ingested ({book['total_pages']} pages) — {engine_desc}. "
                    f"[reconstructed — book predates the trace log]"),
    }]
    for b in db.get_batches(book["id"]):
        n = b["batch_index"] + 1
        events.append({
            "ts": b["created_at"], "stage": "batch", "level": "info",
            "message": f"Batch {n} assembled — {b['total_chars']} chars, "
                       f"one TTS call",
        })
        if b["status"] == "done":
            dur = (f" | {b['duration_seconds']:.0f}s of audio"
                   if b["duration_seconds"] else "")
            events.append({
                "ts": b["synthesized_at"] or b["created_at"],
                "stage": "tts", "level": "ok",
                "message": f"Batch {n}: audio confirmed and stored — "
                           f"{b['model']}{dur}",
            })
        elif b["status"] == "failed":
            events.append({
                "ts": b["created_at"], "stage": "tts", "level": "error",
                "message": f"Batch {n}: synthesis failed — will retry on "
                           f"next play",
            })
    events.sort(key=lambda e: e["ts"] or "")
    return events


# ── Usage API ─────────────────────────────────────────────────────────────────

@app.route("/api/usage")
def api_usage():
    return jsonify(db.get_daily_usage())


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from watcher import start_watcher
    start_watcher(config.INBOX_DIR)
    log.info("[app] Running → http://localhost:5003")
    app.run(debug=True, host="0.0.0.0", port=5003, use_reloader=False)
