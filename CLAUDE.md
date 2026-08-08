# Noëtone — project rules for AI assistants

Local Flask app: drop a PDF/image/text file in `inbox/`, get an audiobook.
Free-tier Gemini API (OCR + TTS) with heavy rate limits — the resilience layer
(retry/backoff/circuit-breaker/batching) is the heart of the project. Single
user, local machine, not a hosted service.

## Read only what you need (module registry)

Do NOT read the whole codebase for a task. Route by this table, read only the
listed file(s), and follow each file's own header docstring — every module
declares what it OWNS and what it does NOT own.

| Task touches… | Read/edit | Never put this logic elsewhere |
|---|---|---|
| Tuneable values, model names, limits, prompts | `config.py` | Tuneables live ONLY here; secrets only in `.env` |
| Gemini error meaning (quota vs RPM vs transient) | `pipeline.py` → `classify_api_error()` | The single point of truth for error classification |
| Ingestion flow, retries, circuit breaker, batch assembly | `pipeline.py` | |
| Text extraction (pdfplumber / Gemini OCR / Tesseract) | `ocr.py` | |
| Speech synthesis, model cascade, audio caching | `tts.py` | |
| SQLite schema, migrations, all queries | `db.py` | No SQL outside db.py |
| HTTP routes, logging setup, startup | `app.py` | |
| Inbox folder watching | `watcher.py` | No OCR/DB/retry logic here |
| UI (single-page player) | `templates/index.html` | |
| Current state, known issues, doc debt | `docs/STATUS.md` | |
| Past bugs + why fixes look the way they do | `docs/FIXES.md` | Check before "fixing" resilience code |
| Project history, old folders, why it exists | `docs/PROVENANCE.md` | |

**Source of truth:** THIS folder (`noetone-batch`) — the only Noëtone folder
on disk. The two older folders (`~/dev/noetone-old`, `~/research/P-noetone_old`)
were trashed 2026-07-05 after salvage and are gone (Trash since emptied —
confirmed 2026-07-20). What remains elsewhere: the stale pre-batching GitHub
repo `odas/noetone` and the clean public snapshot `odas/noetone-batch`
(pushed 2026-07-19). Never treat old-repo code or status claims as current,
even if a file there says it's recent — see `docs/PROVENANCE.md`.

**Decisions made in chat must land on disk — in `docs/`, not loose files.**
Any design note, decision record, or status assessment produced during a
session gets written into this repo's `docs/` before the session ends.
(`DESIGN_tts_batching.md` spent a month lost because it was saved loose in
`~/research/`; `POSITIONING.md` spent a month "lost" because its name didn't
say what it was — it's `docs/HONEST-PITCH.md` now. Name docs by contents.)

## Start of session — check for stale workarounds

Before starting new work, run **both** of these — `docs/` is a separate nested
repo, so the root `git status` cannot see it:

```
git status --short
git -C docs status --short
```

If anything is uncommitted in either:
- Check whether `docs/STATUS.md` or `docs/FIXES.md` describes it as temporary
  ("restore after", "workaround", "uncommitted demo state", etc.) — if so, tell
  OD what's still outstanding before doing anything else. Don't silently
  restore it and don't silently leave it either; she decides.
- If it's uncommitted and NOT documented as temporary anywhere, say so too —
  an undocumented uncommitted change is its own flag, not a fine default.
(Added 2026-08-08: a `GEMINI_TTS_MODELS`/`DEFAULT_OCR_PROMPT` demo-night flip
sat uncommitted in `config.py` for 18 days, correctly documented as temporary
in STATUS.md the day it happened, never checked again by any later session.)

## Invariants — do not break these

- **Circuit breaker is quota-only.** Transient/network errors must never open it.
- **gTTS never fires on transient/RPM errors.** Only on explicit request or
  confirmed daily exhaustion of every Gemini model. A blip must not silently
  downgrade voice quality.
- **Batches are never deleted, only status-reset** (`db.reset_batch`). The only
  batch-deletion path is book deletion cascading via FK.
- **One batch = one TTS call.** `assign_batches()` only touches pages with
  `batch_id IS NULL` — that's what makes resume-after-quota safe. Keep it so.
- **TTS responses are positively confirmed** (`_validate_audio`) before storage.
  Don't replace confirm-good with catch-known-bad-shapes.
- Gemini model names and free-tier limits change often. Before suggesting a
  model or limit change, check the current date and verify against current
  Google docs — then update `config.py` (and `classify_api_error` if error
  formats changed), nowhere else. Per-model limits are per-model: never sum
  them into one bigger number.

## Environment & dependencies

- Python venv is project-local `.venv`. Never global/system pip.
- Any new dependency goes into `requirements.txt` with a one-line comment,
  same style as the existing entries.
- Use `google-genai` (NOT the deprecated `google-generativeai`).

## Definition of done — docs (OD forgets this; you must not)

Before declaring any feature or fix complete:

1. **`docs/STATUS.md`** — always update: what changed, new known issues,
   bump the "Last updated" date.
2. **`docs/FIXES.md`** — add an entry for any bug fixed (what broke, why, the fix).
3. **`README.md`** — only if setup steps, features, or limits changed.
4. **`HOW_TO_USE.md`** — only if the day-to-day workflow changed.
5. **Commit** the change (see below).

If you changed code and none of 1–4 needed an edit, say so explicitly — don't
just skip silently.

## How to verify a change (proven 2026-07-05)

1. `pgrep -f app.py` — make sure no instance is already running.
2. `.venv/bin/python app.py` (background), wait ~4s, open localhost:5003.
3. Exercise the changed path. Useful probes:
   - `curl -s localhost:5003/books` — library JSON
   - `curl -s -D - -o /dev/null localhost:5003/books/<id>/pages/<n>/audio`
     — expect 200 + audio/wav|mpeg; legacy/cached audio must NOT increment
     usage
   - `curl -s localhost:5003/api/usage` — Gemini call counts (quota guard:
     confirm cached paths show 0 new calls)
4. Check `reader.log` for new WARNINGs/ERRORs, then kill the app process.
5. Never verify against the free-tier API more than necessary — every real
   TTS call burns 1/10 of a model's daily quota.

## Git discipline

- One commit per working change, made after verifying the app still runs.
- Message: short imperative summary line; body only if the "why" isn't obvious.
- Never commit `.env`, `reader.db`, `reader.log`, `audio/`, `inbox/`
  (`.gitignore` enforces this — don't weaken it).
- Don't push or add remotes unless OD asks.

## Working with OD on this repo

- README.md, HOW_TO_USE.md, and the long notes in `config.py`'s docstring are
  OD's voice. Propose prose edits and let OD decide — never silently rewrite.
  Factual corrections (a wrong port, a dead link) are fine; say what you changed.
- For small code changes, point to specific file:line locations rather than
  regenerating whole files.
- Prefer simple, rugged, functional over clever. This app's scale is one user,
  one machine — don't add infrastructure it doesn't need.
