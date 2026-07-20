"""
tts.py — Text-to-speech with Gemini TTS + gTTS fallback.

Priority order is defined in config.GEMINI_TTS_MODELS (update there, not here).
Currently:
  1. gemini-2.5-flash-preview-tts  — primary (Kore voice preferred)
  2. gemini-3.1-flash-tts-preview  — fallback on quota hit
  3. gTTS via Google Translate      — free, unlimited, no API key

BATCHED SYNTHESIS (design 11 June 2026):
  The audio-storage unit is the BATCH (one TTS call = several pages packed
  by character budget). synthesize_batch() is the primary path for book
  audio. Pages resolve into their batch's audio file via proportional
  char offsets (handled in app.py / frontend).

  Resilience rules (design §3, fixing observed production failures):
    • Responses are POSITIVELY CONFIRMED before storage (_validate_audio):
      candidates present → audio part present → non-empty bytes. An HTTP-200
      response with candidates=None (silent quota exhaustion, seen at the
      2.5→3.1 handoff) raises EmptyResponseError and advances the cascade —
      it can no longer crash as a TypeError.
    • gTTS fires ONLY on true daily exhaustion of every Gemini model
      (or explicit engine='gtts'). RPM and transient errors retry with
      backoff and then RAISE — they never silently downgrade voice quality,
      and they never cascade into doomed same-minute calls to the next
      model (the "2 burned 3.1 calls" failure, design §8.1).
    • A per-batch lock + in-lock status re-check prevents the duplicate-
      synthesis race (play + prefetch generating the same audio twice).

Per-book TTS engine override:
  Set config.DEFAULT_TTS_ENGINE = "gtts" when ingesting books that don't
  benefit from Gemini quality (text-native PDFs, simple reads).

Cached files:
  Batched Gemini → audio/<book_folder>/batch_NNNN.wav  (audio/wav)
  Batched gTTS   → audio/<book_folder>/batch_NNNN.mp3  (audio/mpeg)
  Legacy per-page files (page_NNNN.*) remain readable; new audio is
  batch-only.

To upgrade a gTTS batch to Gemini quality later:
  Delete the batch_NNNN.mp3 file from the book's audio folder and play any
  page of that batch again. The serving layer detects the missing file,
  resets the batch, and re-synthesizes with Gemini first (design §8.1).
"""

import base64
import io
import logging
import re
import threading
import time
import wave
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types
from gtts import gTTS

import config
import db
from pipeline import (
    classify_api_error,
    _retry_delay_from_error,
    QuotaExhaustedError,
)

log = logging.getLogger(__name__)

# True constants — audio format, never changes, not in config
SAMPLE_RATE  = 24000
CHANNELS     = 1
SAMPLE_WIDTH = 2   # 16-bit PCM

_client = None
_gemini_exhausted_at: datetime | None = None   # set when all TTS models hit daily quota

# Per-batch synthesis locks — prevents the duplicate-synthesis race
# (two requests generating the same batch concurrently, design §8.1).
# In-process is sufficient: single-user app, one Flask process.
_batch_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


class EmptyResponseError(Exception):
    """
    Gemini returned HTTP 200 but no usable audio (candidates=None, missing
    parts, or empty bytes). Observed as silent quota exhaustion at the
    2.5→3.1 handoff. Treated like a quota hit for THAT model: advance the
    cascade.
    """


def _get_batch_lock(batch_id: int) -> threading.Lock:
    with _locks_guard:
        if batch_id not in _batch_locks:
            _batch_locks[batch_id] = threading.Lock()
        return _batch_locks[batch_id]


def _gemini():
    global _client
    if _client is None:
        _client = genai.Client(
            http_options=types.HttpOptions(
                client_args={'timeout': config.API_TIMEOUT_SECONDS}
            )
        )
    return _client


def _gemini_available() -> bool:
    """
    Returns True if Gemini TTS quota may be available for this session.

    Gemini free-tier quota resets at midnight Pacific Time.
    Once all models return daily quota errors, Gemini is skipped for the
    remainder of the session — no wasted API calls, no latency on retries.
    If midnight PT has passed since exhaustion, the flag resets automatically.

    No API polling needed — purely time-based calculation using zoneinfo.
    zoneinfo is stdlib in Python 3.9+ — no pip install required.
    """
    global _gemini_exhausted_at
    if _gemini_exhausted_at is None:
        return True
    pt = ZoneInfo("America/Los_Angeles")
    now_pt       = datetime.now(pt)
    exhausted_pt = _gemini_exhausted_at.astimezone(pt)
    if now_pt.date() > exhausted_pt.date():
        log.info("[tts] Midnight PT passed — Gemini quota may have reset")
        _gemini_exhausted_at = None   # new day, new quota
        return True
    return False


# ── Gemini TTS ────────────────────────────────────────────────────────────────

def _validate_audio(response) -> bytes:
    """
    Positively confirm the response carries usable audio; return raw PCM.

    Confirm-good, don't catch-each-known-bad-shape (design §3 / 7a):
    the ONLY way bytes leave this function is by passing every check.
    Anything else — candidates=None, empty candidates, missing parts,
    empty payload — raises EmptyResponseError.
    """
    cands = getattr(response, "candidates", None)
    if not cands:                                   # None OR empty list
        raise EmptyResponseError("response has no candidates")
    try:
        raw = cands[0].content.parts[0].inline_data.data
    except (AttributeError, IndexError, TypeError) as e:
        raise EmptyResponseError(f"no inline audio data in response: {e}")
    if raw is None:
        raise EmptyResponseError("inline_data.data is None")

    if isinstance(raw, (bytes, bytearray)):
        pcm = bytes(raw)
    else:
        padding = (4 - len(raw) % 4) % 4
        pcm = base64.b64decode(raw + '=' * padding)

    if not pcm:
        raise EmptyResponseError("audio payload is empty")
    return pcm


def _call_gemini(model: str, text: str, voice: str) -> bytes:
    """One Gemini TTS call. Returns validated raw PCM bytes. Raises on any error."""
    response = _gemini().models.generate_content(
        model=model,
        contents=text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=voice
                    )
                )
            )
        )
    )
    pcm = _validate_audio(response)

    # TPM self-calibration (design §8.2): log actual token usage so the
    # 10K TPM question answers itself from real data. Log-only, no logic.
    usage = getattr(response, "usage_metadata", None)
    if usage is not None:
        log.info("[tts] usage %s: prompt_tokens=%s total_tokens=%s chars=%d",
                 model,
                 getattr(usage, "prompt_token_count", "?"),
                 getattr(usage, "total_token_count", "?"),
                 len(text))
    return pcm


def _gemini_cascade(text: str, voice: str = None,
                    trace_ctx: tuple = None) -> tuple[bytes, str]:
    """
    Try each model in config.GEMINI_TTS_MODELS with per-model resilience.
    Returns (pcm_bytes, model_name).

    trace_ctx: optional (book_id, batch_label) — when present, cascade
    decisions are recorded as trace events for the book's trace panel.

    Per model (design §3):
      rpm        → sleep Gemini's suggested retry delay, retry SAME model
      transient  → exponential backoff, retry SAME model
      (either exhausting its retries → RAISE. Never cascade: RPM is global
       across models, so an immediate next-model call lands in the same
       blocked minute and burns its RPD for nothing — design §8.1.)
      quota / EmptyResponseError → advance to next model
      unknown    → raise immediately

    All models quota/empty-exhausted → set the Pacific-midnight flag and
    raise QuotaExhaustedError (caller decides on gTTS).
    """
    voice = voice or config.TTS_VOICE
    if not config.GEMINI_TTS_MODELS:
        raise RuntimeError(
            "No TTS models configured. Add model names to config.GEMINI_TTS_MODELS."
        )

    def _trace(message: str, level: str = "info"):
        if trace_ctx:
            db.add_trace(trace_ctx[0], "tts",
                         f"{trace_ctx[1]}: {message}", level)

    attempts_per_model = 1 + config.TRANSIENT_RETRY_COUNT
    last_quota_err = None

    for model in config.GEMINI_TTS_MODELS:
        _trace(f"Trying {model} (voice: {voice})")
        for attempt in range(attempts_per_model):
            try:
                pcm = _call_gemini(model, text, voice)
                db.log_api_call(model)   # per-model — 1 call = 1 batch
                log.info("[tts] Gemini ok (%s)", model)
                _trace(f"{model} responded — audio positively confirmed "
                       f"(candidates → parts → non-empty bytes)", "ok")
                return pcm, model

            except EmptyResponseError as e:
                # Silent quota exhaustion — the failure mode that used to
                # crash as a TypeError at the 2.5→3.1 handoff.
                db.log_api_call(model)   # the call DID reach Google
                log.warning(
                    "[tts] %s returned 200 with no audio (%s) — likely "
                    "silent quota exhaustion, advancing cascade", model, e
                )
                _trace(f"{model} returned 200 but no audio — silent quota "
                       f"exhaustion detected, advancing to next model",
                       "warn")
                last_quota_err = e
                break                     # next model

            except Exception as e:
                kind = classify_api_error(e)

                if kind == "quota":
                    log.warning("[tts] %s daily quota hit — trying next model…",
                                model)
                    _trace(f"{model} daily quota hit — advancing to next "
                           f"model in cascade", "warn")
                    last_quota_err = e
                    break                 # next model

                if kind == "rpm":
                    delay = _retry_delay_from_error(e)
                    log.warning("[tts] RPM limit on %s — waiting %ds "
                                "(attempt %d/%d)", model, delay,
                                attempt + 1, attempts_per_model)
                    _trace(f"Rate limit on {model} — waiting {delay}s "
                           f"(server-suggested), retrying same model "
                           f"(never cascading on a rate limit)", "warn")
                    time.sleep(delay)
                    continue              # retry same model

                if kind == "transient" or "timed out" in str(e).lower():
                    backoff = config.TRANSIENT_BACKOFF_BASE * (2 ** attempt)
                    log.warning("[tts] Transient error on %s — retrying in "
                                "%ds (attempt %d/%d): %s", model, backoff,
                                attempt + 1, attempts_per_model, e)
                    _trace(f"Transient error on {model} — classified as "
                           f"network blip, retrying in {backoff}s", "warn")
                    time.sleep(backoff)
                    continue              # retry same model

                raise                     # unknown — fail fast
        else:
            # rpm/transient retries exhausted for this model: RAISE, don't
            # cascade and don't fall to gTTS (design §3 / 7b / §8.1).
            _trace(f"{model} still failing after {attempts_per_model} "
                   f"attempts (transient/rate-limit) — raising, NOT "
                   f"downgrading to gTTS on a blip", "error")
            raise TransientExhaustedError(
                f"Gemini TTS ({model}) still failing after "
                f"{attempts_per_model} attempts — transient/RPM errors. "
                f"Wait a minute and try again."
            )

    # Every model exhausted via quota or silent-empty — true daily exhaustion
    global _gemini_exhausted_at
    _gemini_exhausted_at = datetime.now(timezone.utc)
    log.warning("[tts] All Gemini TTS models quota-exhausted. "
                "Gemini skipped for remainder of session. "
                "Quota resets at midnight Pacific Time.")
    _trace("Every Gemini TTS model confirmed quota-exhausted for today — "
           "Gemini paused until midnight Pacific", "error")
    raise QuotaExhaustedError(
        "All Gemini TTS models daily-quota exhausted"
    ) from last_quota_err


class TransientExhaustedError(Exception):
    """Transient/RPM retries exhausted. Try again shortly — NOT a quota event."""


# ── gTTS fallback ─────────────────────────────────────────────────────────────

def _synthesize_gtts(text: str) -> bytes:
    """Google Translate TTS. Returns MP3 bytes. Free, no API key required."""
    buf = io.BytesIO()
    try:
        gTTS(text=text, lang='en', slow=False).write_to_fp(buf)
    except Exception as e:
        raise RuntimeError(f"gTTS fallback also failed: {e}") from e
    buf.seek(0)
    return buf.read()


# ── Public: synthesize in memory (legacy / no-book-context path) ─────────────

def synthesize(text: str, voice: str = None, engine: str = None) -> tuple[bytes, str]:
    """
    Generate audio. Returns (audio_bytes, mimetype).

    engine: 'gemini' | 'gtts' | None (defaults to config.DEFAULT_TTS_ENGINE)

    gTTS is reached ONLY when: explicitly requested, Gemini already known
    exhausted for today, or the full cascade confirms daily exhaustion.
    Transient/RPM failures raise after retries (7b fix) — voice quality is
    never silently downgraded by a network blip.
    """
    engine = engine or config.DEFAULT_TTS_ENGINE

    if engine == "gtts":
        return _synthesize_gtts(text), "audio/mpeg"

    if not _gemini_available():
        log.info("[tts] Gemini quota exhausted for today → gTTS directly")
        return _synthesize_gtts(text), "audio/mpeg"

    try:
        pcm, _model = _gemini_cascade(text, voice)
        return _pcm_to_wav(pcm), "audio/wav"
    except QuotaExhaustedError:
        log.warning("[tts] Gemini daily quota exhausted → gTTS fallback")
        return _synthesize_gtts(text), "audio/mpeg"


# ── Public: batched synthesis (primary path for book audio) ──────────────────

def synthesize_batch(batch_id: int) -> tuple[object, str]:
    """
    Synthesize one batch (= one TTS API call) and persist it.
    Returns (path, mimetype). Idempotent: a 'done' batch with its file on
    disk returns immediately.

    Upgrade path: 'done' but file missing on disk → batch is reset and
    re-synthesized with normal engine priority (Gemini first).

    Thread-safe: per-batch lock + in-lock status re-check ensures a batch
    is synthesized at most once even if play and prefetch race (§8.1).
    """
    from pathlib import Path

    batch = db.get_batch(batch_id)
    if not batch:
        raise ValueError(f"No such batch: {batch_id}")

    lock = _get_batch_lock(batch_id)
    with lock:
        # Re-check inside the lock — another thread may have finished it.
        batch = db.get_batch(batch_id)
        batch_label = f"Batch {batch['batch_index'] + 1}"

        if batch["status"] == "done" and batch["audio_path"]:
            path = Path(batch["audio_path"])
            if path.exists():
                mimetype = "audio/mpeg" if path.suffix == ".mp3" else "audio/wav"
                return path, mimetype
            # File deleted by user → upgrade path (design §8.1)
            log.info("[tts] Batch %d audio missing on disk — resetting for "
                     "re-synthesis", batch_id)
            db.add_trace(batch["book_id"], "tts",
                         f"{batch_label}: audio file missing on disk — "
                         f"status reset, re-synthesizing with normal "
                         f"engine priority", "warn")
            db.reset_batch(batch_id)
            batch = db.get_batch(batch_id)

        pages = db.get_batch_pages(batch_id)
        text  = "\n\n".join(
            p["raw_text"] for p in pages if p["raw_text"].strip()
        )
        if not text.strip():
            raise ValueError(f"Batch {batch_id} has no speakable text")

        out_dir = config.AUDIO_DIR / _book_folder(batch["book_id"])
        out_dir.mkdir(parents=True, exist_ok=True)
        base = out_dir / f"batch_{batch['batch_index']:04d}"

        db.set_batch_processing(batch_id)
        db.add_trace(batch["book_id"], "tts",
                     f"{batch_label}: no cached audio — synthesizing "
                     f"{batch['total_chars']} chars "
                     f"({len(pages)} page{'s' if len(pages) != 1 else ''}) "
                     f"in one API call", "info")
        try:
            engine = config.DEFAULT_TTS_ENGINE
            audio_bytes = model = duration = None

            if engine != "gtts" and _gemini_available():
                try:
                    pcm, model  = _gemini_cascade(
                        text, trace_ctx=(batch["book_id"], batch_label))
                    audio_bytes = _pcm_to_wav(pcm)
                    duration    = _pcm_duration(pcm)
                    ext, mimetype = ".wav", "audio/wav"
                except QuotaExhaustedError:
                    log.warning("[tts] Batch %d: all Gemini models "
                                "exhausted → gTTS for this batch", batch_id)
                    db.add_trace(batch["book_id"], "tts",
                                 f"{batch_label}: falling back to gTTS — "
                                 f"only because daily exhaustion of every "
                                 f"Gemini model is confirmed", "warn")
            elif engine != "gtts":
                db.add_trace(batch["book_id"], "tts",
                             f"{batch_label}: Gemini known exhausted until "
                             f"midnight Pacific — using gTTS, no wasted "
                             f"API calls", "info")

            if audio_bytes is None:           # gtts engine, known-exhausted,
                audio_bytes = _synthesize_gtts(text)   # or cascade-exhausted
                model, duration = "gtts", None
                ext, mimetype   = ".mp3", "audio/mpeg"

            path = base.with_suffix(ext)
            path.write_bytes(audio_bytes)
            db.set_batch_done(batch_id, model, str(path), duration)
            db.add_trace(batch["book_id"], "tts",
                         f"{batch_label}: audio stored — {path.name} | "
                         f"{model}"
                         + (f" | {duration:.0f}s of audio" if duration
                            else ""), "ok")
            log.info("[tts] Batch %d done: %s | model=%s | chars=%d | "
                     "duration=%s s", batch_id, path.name, model,
                     batch["total_chars"],
                     f"{duration:.1f}" if duration else "n/a")
            return path, mimetype

        except Exception:
            db.set_batch_failed(batch_id)
            raise


# ── Public: synthesize + cache to disk (LEGACY per-page; pre-batching) ───────

def synthesize_cached(
    book_id: str,
    page_num: int,
    text: str,
    engine: str = None,
) -> tuple[object, str]:
    """
    DEPRECATED for book pages — batched synthesis (synthesize_batch) is the
    primary path. Kept so legacy per-page audio files and the no-batch /tts
    POST route keep working. Will be removed once legacy audio ages out.
    """
    out_dir = config.AUDIO_DIR / _book_folder(book_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"page_{page_num:04d}"

    # Cache hit — check both formats
    if base.with_suffix(".wav").exists():
        return base.with_suffix(".wav"), "audio/wav"
    if base.with_suffix(".mp3").exists():
        return base.with_suffix(".mp3"), "audio/mpeg"

    # Generate and cache
    audio_bytes, mimetype = synthesize(text, engine=engine)
    ext  = ".wav" if mimetype == "audio/wav" else ".mp3"
    path = base.with_suffix(ext)
    path.write_bytes(audio_bytes)
    db.save_audio_path(book_id, page_num, str(path))  # DB tracks what's on disk
    log.info("[tts] Cached → %s (%s)", path.name, mimetype)
    return path, mimetype


# ── Internal ──────────────────────────────────────────────────────────────────

def _book_folder(book_id: str) -> str:
    """
    Human-readable audio folder name: <slug>_<first8-of-uuid>.
    Example: the-stranger_a3f9bc12. Falls back to bare UUID if the book
    record is missing (should not happen in practice).
    """
    book = db.get_book(book_id)
    if book and book.get("title"):
        slug = re.sub(r"[^a-z0-9]+", "-", book["title"].lower()).strip("-")[:40]
        return f"{slug}_{book_id[:8]}"
    return book_id


def _pcm_duration(pcm: bytes) -> float:
    """Duration in seconds of raw 16-bit mono 24kHz PCM. Exact, free."""
    return len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)


def _pcm_to_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)
    return buf.getvalue()
