# Fixes & Improvements Backlog

Last updated: 20 July 2026
Rule: Understand the system fully before changing anything. Fix real issues, not symptoms.

---

## Session 20 July 2026 — Real-usage review re-prioritized three existing items (no code)

OD's honest read of daily use ("am I actually improving my reading
experience?") promoted three backlog items already tracked below — friction
has moved from "facing the document" to inside the app. Post-Kanz build queue:

1. **In-browser upload button** — tracked below under "Explicitly NOT touched"
   and the Phase 2 Upload UI note (OCR-toggle resolution). Design intent: the
   button just drops the file into `inbox/`, so the watcher pipeline stays
   untouched.
2. **±15s skip + visible scrubber** — the Priority 0 "replay/scrubber" entry
   below; batching (11 June) already did the hard part (fraction seek exists).
3. **Library grouping for jpg-per-page scans** — the "JPG batch input — each
   file becomes a separate book" entry below (ZIP approach recommended there).

No bugs fixed this session; positioning/docs work recorded in
`docs/STATUS.md` 07-20 entry.

---

## Session 19 July 2026 — 8-angle code review before the public GitHub push
*(entry added 2026-07-20 — these fixes were recorded only in STATUS at the
time, but they're real bug history and belong here. Commit `5b27a7b`.)*

**Trace panel froze on big books** — `get_trace` kept the OLDEST 500 events,
so a long ingest pinned the panel to ancient history. ✅ FIXED — keeps the
newest; limit lives in `config.TRACE_EVENT_LIMIT`.

**Backfill was all-or-nothing** — a single live event erased a legacy book's
reconstructed history. ✅ FIXED — prefix-merge when live events lack an
ingest stage.

**Trace-panel JS races** — stale-book render race, overlapping 3s polls
(slow `/trace` fetch), full DOM rebuild every poll, forced scroll-to-bottom
while reading. ✅ FIXED — poll-busy guard, current-book check, incremental
render, scroll position preserved.

Smaller, same night: "pages 1–0 saved" quota wording · index added on
`trace_events(book_id, id)` · `batch_label` built once. Invariants
re-verified clean by the review: circuit breaker quota-only, no gTTS on
blips, no SQL outside db.py, batch rules intact.

---

## Session 18 July 2026 — Text contrast floor (Kanz media prep)

**Unreadable tertiary text** — `--text-mute: #333` on the `#0c0c0c` background
was ~1.5:1 contrast (readable floor is ~4.5:1, secondary 3:1); book metadata,
page indicators, empty states, and disabled controls were legible only to
someone who already knew what they said. `--text-dim`/`--gold-dim` sat at a
borderline ~3:1. ✅ FIXED — three CSS variables lifted (`templates/index.html:17-20`):
dim `#6b6560→#948d84`, mute `#333→#5c574f`, gold-dim `#6b5535→#8a7147`.
Palette character (muted/dark/warm, text-brightest) deliberately unchanged —
OD's calm-by-design aesthetic is a feature; the floor-raise only makes it
readable to people without her memory of the UI. Verified against the live
running instance (200s, no log errors, zero API calls).

---

## Session 5 July 2026 — Legacy audio rescue (scripts/rescue_legacy_audio.py)

One-off migration of cached Gemini TTS audio from the old folders into this
library via the legacy per-page path (no app changes). Full record:
`docs/legacy-audio-map.md`.

**Variant-alignment sampling bug** — the report's stitch/separate check
sampled a variant's *earliest* audio-bearing shared pages, which for books is
front matter (covers, TOC, near-blank pages) that OCRs inconsistently between
runs. The 299p Sphere ingest scored 0.00 against the 388p base despite
identical body text (p.17+ near-identical) and was wrongly imported as a
separate book. ✅ FIXED — sampling now prefers pages where both sides have
≥400 chars; the mis-split book was merged by per-page text comparison
(attach only at sim ≥0.9, 8 pages gained) and the duplicate row deleted.

---

## Session 11 June 2026 — TTS Batching Rearchitecture

Full design + decision record: `DESIGN_tts_batching.md` (that file is the detailed
source of truth for this work; entries below are the summary).

**The change:** one TTS API call now carries a variable number of pages packed by
character budget (`SAFE_BATCH_CHARS = 3500`, ~3–4 min audio). RPD (call count) was
the binding free-tier resource; expected throughput ~40–80 pages/day vs ~20.
Pages remain the navigation/bookmark unit; the batch is the audio-storage unit;
pages resolve into batch audio via proportional char offsets (approximate by design).
New: `tts_batches` table + 3 columns on `pages` (auto-migration), `assign_batches()`
in pipeline (all ingest paths incl. quota-exhaustion partial save), `synthesize_batch()`
in tts, `GET /books/<id>/pages/<n>/audio` endpoint, frontend fraction seek + page
sync during continuous playback + in-batch instant navigation.

### Fixed this session (inside the rewrite)

**TTS `candidates = None` crash at the 2.5→3.1 handoff (7a)**
HTTP 200 with `candidates=None` (silent quota exhaustion) raised a TypeError that
bypassed both the `(IndexError, AttributeError)` catch and `classify_api_error`
(it was never an APIError). ✅ FIXED — `_validate_audio()` positively confirms
candidates → audio part → non-empty bytes before anything is stored; failures
raise `EmptyResponseError` and advance the model cascade with a loud log line.
Confirm-good, don't catch-each-known-bad-shape.

**gTTS fallback fired on transient/RPM errors (7b)**
A network blip or RPM hit silently downgraded voice quality. ✅ FIXED — gTTS now
fires ONLY on explicit `engine='gtts'`, known daily exhaustion, or full-cascade
quota/silent-empty exhaustion. RPM/transient retry the SAME model with
backoff and then raise (`TransientExhaustedError` — UI says "try again shortly").

**Duplicate-synthesis race (diagnosed this session — the "exactly 2 calls to 3.1"
mystery).** Quota exhaustion made synthesis slow; page N's audio ended before the
N+1 prefetch completed; `nextPage` fired a second `/tts` POST for the same page;
threaded Flask ran both syntheses concurrently → two 2.5→3.1 cascades → 2× 3.1
calls in one minute against the 3 RPM global limit → 503s, repeated per page,
draining 3.1's RPD with zero audio. ✅ FIXED by three independent mechanisms:
per-batch lock + in-lock status re-check (at most one synthesis per batch, ever),
batch-level prefetch (≤1 in-flight synthesis), and the 7b reclassification.
Verified under real threads in testing: 2 concurrent requests → 1 synthesis.

**Resume-from-partial — TTS side** ✅ FIXED BY CONSTRUCTION — `assign_batches`
only touches `batch_id IS NULL` pages; synthesis skips `done` batches; quota never
re-spent on completed audio. Partial books are batched in the quota-exhaustion
handler, so they're listenable the same day. ⚠️ The OCR-side duplicate guard
(`_find_existing` blocking re-ingestion by source path) is still open — deferred
deliberately (digital PDFs ingest instantly via pdfplumber; scanned PDFs are small).

**Frontend blob URL leak** — `URL.createObjectURL` results were never revoked.
✅ FIXED — revoked on stop and on source replacement.

**`classify_api_error` string-`details` crash (the June project brief's "R0" — that brief was lost with the old folders, 2026-07-05; status tracked here)**
✅ CONFIRMED FIXED — done by OD outside chat (isinstance guard + 5xx range
broadened); verified in code review 11 June. No further change needed; the
residual handoff error was 7a above, not a classification gap.

### gTTS fallback granularity decision
Per-batch gTTS (consistent offset model). Upgrade path: delete the batch's
`batch_NNNN.mp3` from the audio folder, play any page of it → auto-reset →
re-synthesized with Gemini first. Same delete-to-regenerate muscle memory.

### Verification status
Code delivered and mock-tested 11 June (greedy packing edge cases, every bad
response shape, the race under real threads, endpoint contract, migration against
a reconstruction of the live schema). NOT yet verified on the real machine:
migration against actual `reader.db` (back up first), real Gemini responses,
browser playback feel. See `DESIGN_tts_batching.md` §10.1.
**Update 2026-07-20:** all three since verified the strongest way available —
the migration ran against the live `reader.db`, and real Gemini synthesis +
browser playback have been the daily driver for weeks.

### Explicitly NOT touched (separate track, unchanged)
File-upload button · host/port (README port fixed 2026-07-05; app runs 5003) ·
tablet/mobile layout · `RPM_DELAY = 0` comment/value mismatch · OCR-side
duplicate guard · Kokoro/M4B/fidelity modes.

---

## Priority 1 — Real Issues (blocking normal use)

### OCR hangs mid-PDF on RPM limit
**What happens:** Gemini OCR stalls silently mid-PDF (happened at page 9, then page 5).
**Root cause:** Peak RPM exceeded (saw 6/5 and 10/10 on dashboard). No retry logic
in ocr.py — the Gemini client just hangs waiting for a response that never comes.
**RPD is fine** — plenty of daily quota for personal use. RPM is the only constraint.
**Fix needed:** Catch 429 in ocr.py, read retryDelay from error response, sleep + retry.
Add a per-page delay (e.g. 12s) to stay under 5 RPM proactively.
**Files:** ocr.py only.
**Do NOT change:** watcher.py, app.py, db.py, index.html.
**Status:** ✅ FIXED — `_ocr_with_retry()` + circuit breaker in pipeline.py.
(Note 2026-07-20: the "per-page RPM delay" half is inert — `RPM_DELAY = 0` in
config.py while its comment claims it "keeps you under 15 RPM". Protection is
reactive: retry with the server's suggested delay. Comment/value mismatch
still open, tracked in the 11-June "Explicitly NOT touched" list.)

---

## Priority 2 — Correctness Issues (annoying but workable)

### OCR API counter logs only after full ingest
**What happens:** api_log entry written once after all pages complete. Counter
frozen in UI during multi-page scan.
**Fix:** Call db.log_api_call("gemini_ocr") inside the per-page loop in watcher.py.
**Files:** watcher.py only.
**Status:** ✅ FIXED — logged per-page inside the loop in pipeline.py.

### Ingest is all-or-nothing
**What happens:** books row + file move to done/ only happen after all pages complete.
Kill Flask mid-ingest → orphaned pages in DB with no parent books row.
**Fix:** Insert books row first. Move file to done/ after each page is written.
Clean up orphaned pages on startup.
**Files:** watcher.py, db.py.
**Status:** ✅ FIXED — book row created first; page-by-page commits throughout.

### TTS prefetch not using disk cache
**What happens:** prefetchNext() fetches audio into memory blob only.
Not written to disk. Lost on reload. Doesn't benefit the cache.
**Fix:** prefetchNext() should POST to /tts with book_id + page so synthesize_cached
is used. Cache hit on second listen even for prefetched pages.
**Files:** index.html only.
**Status:** ✅ FIXED — prefetchNext() now POSTs with book_id + page.
**Superseded 11 June 2026:** prefetch now uses `GET /books/<id>/pages/<n>/audio`
(server owns batch contents and caches to disk by design) and prefetches the
next BATCH, not the next page. Disk caching is inherent to the new path.

### Speed preference not persisted
**What happens:** Playback speed resets to select element default each session.
**Fix:** Save to localStorage on change, restore on load.
**Files:** index.html only.
**Status:** Deferred — later.

---

## Priority 3 — UX Improvements (nice to have)

### No feedback during OCR processing
No indicator in the UI that a dropped file is being processed.
User has to watch the terminal to know something is happening.
**Fix:** Insert a placeholder book entry with status="processing" at ingest start.
Show "Processing… (3/9 pages)" in sidebar. Replace with real entry on completion.
**Files:** watcher.py, db.py (add status column), index.html.
**Status (2026-07-20):** partly delivered by the trace panel (2026-07-19) —
the book row is inserted at ingest start and per-page OCR events stream into
the trace drawer, so progress is watchable live. Residual: no inline
"Processing… (3/9)" counter on the sidebar row itself. (The "State
Identifier / Section 10a" reference pointed at the June project brief, lost
with the old folders — tracked here now.)

### No way to rename a book
Title derived from filename only. No in-app rename.
**Fix:** Double-click book title in sidebar to rename in-place.
**Files:** index.html, app.py (add PATCH /books/:id route).
**DB impact:** Safe — book IDs are UUIDs, not derived from title. Rename only changes `books.title`. Side effect: new TTS pages generated after a rename go into a new audio subfolder (new slug name); old cached audio stays in old folder, still correctly referenced via DB paths. Two audio subfolders for same book — harmless.
**Status:** Pending decision — safe to implement when ready.

### Polling is dumb
/books polls every 8s and /api/usage every 30s unconditionally; since 07-19
the trace drawer adds a 3s poll while open (its overlapping-poll and
stale-render races were fixed in the 07-19 review — the remaining complaint
is just unconditional polling).
**Fix (later):** Server-Sent Events or a processing flag to poll fast only during ingest.
**Files:** index.html, app.py.
**Status:** Tracked in `docs/STATUS.md` known issues (the June project brief
that held "Section 11" is lost). Not blocking.

---

## Decisions Made — Do Not Revisit Without Good Reason

- OCR model: **gemini-3.1-flash-lite** — 500 RPD free tier, best for OCR-heavy workloads. Supersedes earlier Gemini 2.5 Flash recommendation.
- TTS model order: 2.5 Flash → 3.1 Flash → gTTS (based on voice quality testing)
- No parallelism in OCR pipeline — sequential is simpler and RPM-safe
- use_reloader=False — prevents double watchdog instances
- Plain HTML/JS — not React, not Streamlit (Streamlit reruns kill audio)
- WAV for Gemini TTS, MP3 for gTTS — format follows what each engine returns natively


### Temp PDF images saved inside inbox/ — watcher picks them up
**What happens:** PDF→image conversion saves _tmp_page_N.jpg files into the same
inbox/ folder the watcher monitors. Watcher tries to ingest them as books, fails
with "No such file or directory" because ocr.py deletes them immediately after use.
**Fix:** Save temp images to system /tmp/ instead of inbox/.
Change in ocr.py: tmp = path.parent / f"_tmp_page_{i}.jpg"
→ tmp = Path(tempfile.mktemp(suffix=f"_page_{i}.jpg"))
Add import tempfile.
**Files:** ocr.py only. One line change.
**Priority:** High — harmless error but noisy and confusing in logs.
**Status:** ✅ FIXED — temp files now written to /tmp/ with UUID filename.


### No way to append pages to an existing book
**What happens:** Each dropped file creates a new book entry. Dropping chapters 24-40
of Blandings creates a second separate book, not a continuation of the first.
**Why it matters:** Depends entirely on scanning workflow. Options:
  - Scan whole book at once as one PDF → one ingest, one book. Clean but requires
    scanner access for the whole book in one session.
  - Scan in chunks (e.g. 10 pages at a time) → need append functionality.
  - Scan page by page as JPGs → need append or batch-to-book functionality.
**Confirmed workflow:** Chunk scanning (20-30 pages per session) is the real pattern.
Full-book single-session scan is not realistic. Append is therefore a core Phase 2
feature, not optional.
**ZIP approach (recommended):** Accept .zip of JPGs as single ingest unit → one book.
Watcher detects .zip → extract → sort by filename → OCR in order → one book.
Add .zip to SUPPORTED extensions in watcher.py.
**Status:** Deferred — later.


---

## Priority 0 — Core UX (defeats the purpose of the app if missing)

### No way to replay current page / no audio scrubber
**What happens:** Audio plays from start. No slider, no replay button.
If attention kicks in mid-page, there's no way to go back to the start
without navigating away and back (which requires a fresh TTS call).
**Why it matters:** This IS the primary use case. AuDHD means the first
listen is often just "warming up" — the second listen is where comprehension
happens. Without replay, the app fails its core purpose.
**Fix options:**
  1. Replay button (↺) — restarts current page audio from beginning.
     Audio is already cached so instant, no API call.
  2. Audio scrubber — seek bar on the native <audio> element.
     Simple to add, browser handles seek natively on WAV/MP3 files.
  3. Both — replay button for "start over" and scrubber for fine seek.
**Recommendation:** Both. Scrubber is one CSS line. Replay button is 3 lines of JS.
**Files:** index.html only.
**Status:** Parked. Pages are short; app used happily without it. Keep for future consideration.
**Updated 11 June 2026:** batching changed the economics. Seek infrastructure now
exists (fraction-based, client-side, works on WAV and MP3); within a batch, replay
and scrubbing are pure seeks — instant, zero API calls. A visible scrubber is now
genuinely the "one CSS line" it was always claimed to be. Still parked, but the
hard part is done as a side effect.


---

## Usage Pattern Notes (inform UX decisions)

### Reader is a companion to physical reading, not a replacement
Two distinct modes emerging:
1. **Passive listening** — doing something else (cat, chores, commute).
   Hands busy, eyes busy. Reader is primary. Need good audio UX.
2. **Active reading** — reading the physical book directly. Faster, handles
   diagrams/tables better. Reader not involved.

The handoff between modes is the key UX problem:
- Put book down mid-chapter → pick up reader → need to find the right page fast
- Finish listening → pick up physical book → need to know exactly where audio stopped

### Page picker / jump-to-page is therefore Priority 0 alongside scrubber
Current nav is ← one page at a time →. To jump from p.1 to p.47 takes 46 clicks.
**Fix:** Click the "X / Y" page counter → type a page number → jump directly.
**Files:** index.html only.
**Status:** Parked. UX is surprisingly responsive and quick (local SQLite, small DB). Keep for later.

### Physical book page ≠ reader page number
Pages in the reader are OCR'd PDF pages, numbered from 1.
Physical book has its own page numbers (e.g. page 7-23 of Blandings).
These will never align unless we add an offset setting.
**Fix (later):** Let user set a "page offset" per book so reader shows
real book page numbers. Low priority but useful for the handoff use case.
**Status:** Deferred — later.


### No way to skip front matter / select page range at ingest
**What happens:** Dropping a full downloaded PDF ingests everything — copyright,
TOC, index, blank pages. Wastes pages and pollutes the reading experience.
**For scanned PDFs:** wastes OCR quota on unimportant pages.
**For text-native PDFs:** free to process but still clutters the book.
**Fix (Phase 2):** Page range selector at ingest time. When a file is dropped,
show a small prompt: "Pages: [1] to [end]" — user sets start/end before OCR runs.
Avoids need for external PDF software entirely.
**Note:** Text-native PDFs (downloaded books) use pdfplumber — no OCR quota used
regardless. Problem is less urgent for those. More urgent for scanned books.
**Do not implement until Phase 1 stable.**


### pdfplumber preserves hard line breaks from PDF
**What happens:** Some PDFs have hard line breaks embedded per visual line.
pdfplumber preserves these, so text arrives as short choppy lines rather than
full paragraphs. TTS reads the pauses awkwardly.
**Fix:** Post-process pdfplumber output — join lines that don't end with
sentence-ending punctuation (. ? ! :) before storing in SQLite.
**Files:** ocr.py only.
**Status:** UAT finding — no fix planned. Information only.


### pdfplumber loses spaces between words on some lines
**What happens:** Some PDF lines come out with all spaces stripped —
"Judging from requests" becomes "Judgingfromrequests". TTS reads it as
one long mangled word.
**Root cause:** PDF stores character positions, not spaces. pdfplumber
infers spaces from character spacing. Some PDFs have tight or unusual
spacing that fools it.
**Fix:** pdfplumber has a configurable x_tolerance parameter that controls
space detection. Tuning this may help. Also post-processing with a
spell-checker-aware word splitter (e.g. wordninja library) as fallback.
**Severity (revised):** Low for listening — Kore handles joined words better
than expected (see UAT finding below). Medium for text display (looks bad on screen).
**Status:** UAT finding — no fix planned. Information only.

### Hyphenated line breaks preserved literally
**What happens:** Words hyphenated across lines (imple-\nmented) stay broken.
TTS reads "imple-" then "mented" as separate words.
**Fix:** Post-process text — if a line ends with a hyphen, join it to the
next line and remove the hyphen.
**Files:** ocr.py only.
**Status:** UAT finding — no fix planned. Information only.


### UAT finding: Kore handles joined words better than expected
Tested on biopdb_faq page 2 with severely joined words like
"Judgingfromrequestsforfeaturesandinformation". Kore slowed slightly
but pronunciation was intelligible — listener could not tell from audio
alone that words were joined. Downgrade severity of space-loss fix.
**Revised severity:** Low for listening purposes. Medium for text display
(looks bad on screen). Fix still worthwhile but not urgent.


### No way to force gTTS for testing without exhausting Gemini quota
**What happens:** gTTS only triggers after both Gemini models are quota-exhausted.
No way to test gTTS deliberately without using up 20 Gemini calls first.
**Fix:** Set DEFAULT_TTS_ENGINE = "gtts" in config.py. Restart Flask.
Useful for UAT and for days when you want to conserve Gemini TTS quota.
**Files:** config.py only — one value change.


---

## UAT Quirks & Unexpected Behaviours Log

### Kore reads ASCII emoticons aloud — charmingly
`:-)` in biopdb_faq was read as "haha" by Kore. Technically correct, unexpectedly
delightful. Do NOT fix. If a text cleanup pass is ever added, explicitly exclude
emoticon stripping.
Source: biopdb_faq.pdf page 2, "(Large Pharmaceutical Companies :-).)"


### Kore occasionally modifies words slightly — drops inflections
Observed in I,Robot (test.pdf): Kore dropped a trailing 's' from a word.
Audio still sounded grammatically plausible in context — listener wouldn't
notice without following the text visually.
**Pattern:** Likely happens more when Kore is "interpreting" unusual input
(joined words, broken lines) — it compensates by normalising to what sounds
natural, sometimes at the cost of accuracy.
**Implication:** Kore is not a verbatim reader. It's an interpreter. For
novels this is fine — flow matters more than literal accuracy. For technical
docs (function names, parameter values, version numbers) this could matter.
**Do not fix** — this is model behaviour, not our code. Just be aware.
**UAT note:** Always verify critical technical terms by eye, not by ear.


### UAT finding: next/prev buttons already provide partial mid-book access
Discovered during biopdb UAT — can flip through pages with → button and
start listening from any page. The "picking up a book" use case is partially
solved already without any code changes.
Jump-to-page fix still worthwhile for large books (46 clicks to reach p.47)
but not urgent. Downgrade from Priority 0 to Priority 2.


### UAT finding: Kore handles Python code and technical syntax well
biopdb_faq p.13 — code like `exp_ca=hse.calc_hs_exposure(model, option='CA3')`
and Greek letters (HSEα, HSEβ) read out intelligibly.
Formulae and method calls are usable by ear for technical reference docs.
Positive finding — reader is viable for technical documentation, not just novels.


### Navigating to next page stops current audio
**What happens:** Clicking → stops playback immediately, loads next page, waits
for new TTS. Previous page audio is cut off mid-sentence.
**For personal use:** Acceptable — you chose to navigate.
**For a polished app:** Would finish current sentence before advancing.
**Priority:** Low for personal use. Note for future if tool is ever published.
**Updated 11 June 2026:** within a batch, ←/→ navigation is now a seek in the
already-loaded audio — instant, no TTS call, audio continues from the new page's
position. Cut-off-mid-sentence now only occurs when crossing into a different
batch (a few times per ~3500 chars instead of every page).

### Audio file numbers don't match book page numbers
page_0013.wav = reader page 13, but actual book page may be different.
Already tracked as "page offset" fix. Same root problem.
**Additional angle:** If user wants to play a .wav directly from Finder,
filename gives no hint of actual book content location.
**Fix (later):** When page offset is implemented, rename cached files to
match real page numbers. Or add a simple index.txt in each audio/ subfolder
mapping filename → book page number → reader page number.
**Updated 2026-07-20:** batching made per-page filenames legacy-only — new
audio is stored as `batch_NNNN` files; `page_NNNN.wav` names exist only for
pre-batching/rescued audio. Any filename→page mapping idea now goes through
the DB's page↔batch offsets, not filenames.

### Direct .wav playback from Finder is already possible
User can take any .wav from audio/<book_id>/ and play it directly.
No need to build a file picker in the UI — filesystem already provides this.
Keep it simple. Do not build wav selector in reader UI.


### UAT finding: bookmark tracks pages viewed, not pages heard
Bookmark saves on page load (navigation), not on audio completion.
Clicking → to page 13 sets bookmark to 13 even if you never played audio.
This is correct behaviour — you saw the page, that's your position.
Distinction matters: audio cache tracks what you've heard, bookmark tracks
where you are. Two separate things, both working as intended.


### No feedback to user on which PDF path was taken (OCR vs pdfplumber)
**What happens:** Terminal shows "PDF is text-native" or "PDF is scanned" but
the UI shows nothing. User has no idea which path ran, how long to expect,
or whether OCR quota was consumed.
**Why it matters:** User can't tell if their PDF was text-native or scanned.
A 264-page scanned PDF would silently burn OCR quota and take hours.
A text-native one is instant and free. Same drop action, wildly different outcomes.
**Fix:** Show in sidebar during ingest — "Processing (text)" or "Processing (OCR)".
After ingest, show on book entry — small indicator: "pdfplumber" vs "Gemini OCR".
**Status (2026-07-20):** mostly delivered by the trace panel — classification
is emitted as trace events ("text layer found → extracting locally, zero API
calls" vs the scanned counterpart) and `ocr_engine` is stored on the book row
(what actually ran, not what was requested). Residual: no compact indicator
on the sidebar entry itself; you must open the trace.
**User guidance (docs/tooltip):** When downloading PDFs, prefer text-native versions.
Usually labelled "PDF" vs "Scanned PDF" on publisher sites. Text-native is
selectable text — if you can highlight words in Preview/Acrobat, it's text-native.
**Files:** watcher.py (emit status), index.html (display status).


### Large scanned books hit OCR quota and slow ingest significantly
**What happens:** Each scanned page = one Gemini OCR call. A 300-page scanned
textbook = 300 calls, ~1 hour processing at 5 RPM, heavy quota consumption.
**Practical mitigation already exists:** Chunk scanning workflow (20-30 pages
per session) means full-book ingest rarely happens. Problem may not surface
in practice for scanned content.
**For downloaded text-native PDFs:** Not a problem — pdfplumber is instant
and free regardless of size. thinkstats2 at 264 pages processed in seconds.
**Code-based fixes to consider in Phase 2:**
  - Parallel OCR calls (ThreadPoolExecutor) — faster but hits RPM harder
  - Tesseract for bulk ingest, Gemini only for problem pages
  - Page range selector at ingest (already tracked) — don't OCR what you won't read
  - Resume interrupted ingest — if Flask killed mid-way, continue from last
    successfully OCR'd page rather than starting over


### UAT finding: code-heavy textbooks better read with physical book alongside
thinkstats2 p.154 — Kore read code blocks adequately but for actual comprehension,
looking at the physical/digital book alongside is better than the OCR'd text display.
Code formatting (indentation, syntax highlighting) lost in plain text extraction.
Reader works well as audio companion to visual reading for technical content.
Not a bug — a use pattern clarification. Reader for novels = standalone.
Reader for technical books = companion to visual source, not replacement.
**Implication for fixes:** Code block detection + different visual treatment
(monospace, muted colour) in the reader UI would help. Low priority.


### pdfplumber drops subscripts and superscripts
**What happens:** Mathematical notation loses sub/superscripts.
x₁ → "x 1" with a space, β₀ → "β , β", ε² → "ε2".
pdfplumber extracts characters but loses their vertical positioning context.
**Impact on TTS:** Kore reading "β , β , and β" is confusing. ε2 reads as
"epsilon 2" not "epsilon squared". Manageable but not ideal for math-heavy content.
**Fix options:**
  - pdfplumber has layout analysis options that may help
  - Post-process known patterns (x1 → x₁) but fragile
  - Accept as limitation for math-heavy content — reader not ideal for pure maths
**Severity:** Medium for stats/maths textbooks. Not relevant for novels.
**Status:** UAT finding — information only.

### Page headers/footers embedded in extracted text
**What happens:** "154 Chapter 11. Regression" appears at top of page text.
pdfplumber extracts everything including running headers and page numbers.
TTS reads "one hundred and fifty four, chapter eleven, regression" before
the actual content starts. Mildly annoying.
**Fix:** Strip lines that match header/footer patterns (page number + chapter title)
from start and end of extracted text. Heuristic-based, fragile but workable.
**Files:** ocr.py only.
**Severity:** Low — TTS reads it fine, just adds a few seconds of preamble.
**Revised decision:** Leave as-is for now. Gives audio sense of location in book
when not looking at screen. Revisit only if it becomes genuinely disruptive
on a specific book. Comment added in config.py OCR_PROMPTS for users who want
to strip headers via prompt instruction.


### Title cleanup strips hyphens but leaves double spaces
**What happens:** Filename "Grokking Algorithms -An Illustrated..." becomes
"Grokking Algorithms  An Illustrated..." — double space where hyphen was.
**Fix:** Strip multiple consecutive spaces in _slug_title() in watcher.py.
One line: re.sub(r'\s+', ' ', name).strip()
**Files:** watcher.py only.
**Severity:** Cosmetic only.
**Status:** ✅ FIXED — `re.sub(r"\s+", " ")` already in `_slug_title()` in pipeline.py.


### OCR call counter incorrectly logs pdfplumber processing as Gemini OCR calls
**What happens:** api_log records "gemini_ocr" even when pdfplumber handled the
PDF (no Gemini call made). Counter is inflated and misleading.
**Evidence:** OCR count jumped to 694 after processing text-native PDFs
(thinkstats2 264 pages, grokking 258 pages) — both used pdfplumber, not Gemini.
**Fix:** Only call db.log_api_call("gemini_ocr") when Gemini Vision is actually
invoked. pdfplumber and Tesseract paths should not log anything, or log to a
separate "local_ocr" counter.
**Files:** watcher.py only.
**Severity:** High for accuracy — counter is currently meaningless.
**Status:** ✅ FIXED — pdfplumber path has no log_api_call; only fires when Gemini Vision invoked.


### UAT finding: illustrated books work well — cartoons drop silently
Grokking Algorithms p.23 — cartoon images silently absent, caption text
integrated naturally into prose flow. Kore reads it coherently without
knowing anything is missing. Positive finding.

### UAT finding: book page numbering conventions vary
Some books start p.1 at Chapter 1 (Grokking).
Some start p.1 at preface/contents (Blandings).
Reader page numbers (1-N from ingest) will never match physical book
unless page offset is set. Reinforces need for page offset feature.
Also affects the "Looking for companies" caption appearing on reader p.23
but being physical book p.4 — same content, different number.


### UAT finding: pdfplumber extracts text embedded in cartoons out of context
Grokking p.23 — pdfplumber found "Binary search 5" (a label inside a cartoon)
and inserted it into the text flow between prose paragraphs. Sounds jarring
and meaningless when read aloud.
Cartoon dialogue/speech bubbles completely lost — conversation between two
characters explaining binary search not accessible at all.
**Two distinct problems:**
1. Orphaned cartoon labels interrupt prose flow — sounds wrong
2. Cartoon dialogue lost — content gap, not recoverable via text extraction
**For problem 1:** Could filter very short isolated text fragments that appear
between paragraphs. Heuristic but workable.
**For problem 2:** Irreversible with pdfplumber. Would need Gemini Vision OCR
on the specific page to recover cartoon dialogue. Could be a per-page toggle
("re-OCR this page with Gemini") in Phase 2.
**UAT conclusion:** Illustrated textbooks where cartoons carry meaning (Grokking)
need physical book alongside reader. Reader works as audio companion, not
standalone for this content type.


### UAT update: page headers read aloud — annoying but has orientation value
"Binary search 5" and "6 Chapter 1 I Introduction to algorithms" are page
headers, not cartoon labels. All TTS apps do this with pdfplumber output.
Reframe: while mildly annoying, gives audio sense of location in book when
not looking at screen. May not be worth fixing — removes useful orientation cue.
**Revised decision:** Leave as-is for now. Revisit only if it becomes
genuinely disruptive on a specific book.


### UAT finding: 2.5 Kore vs 3.1 Kore — confirmed preference
2.5 Kore: calmer, more soothing — better for novels and fiction.
3.1 Kore: more brisk/bustling — better for technical content, keeps attention.
Risk: 2.5 Kore may be too soothing for technical reading — AuDHD brain
might drift into "hearing without listening" mode.
**Implication:** Per-book TTS model preference worth adding in Phase 2.
Store preferred engine alongside OCR engine in books table.
**Status:** UAT finding — no fix planned. Information only.

### Dropping file into inbox/done/ — silent no-op
Watcher monitors inbox/ only. File dropped into inbox/done/ is ignored
completely. No error, no processing. User would need to move it to inbox/.
Not a bug — expected behaviour. Worth noting in user guidance.


### JPG batch input — each file becomes a separate book
**Confirmed in UAT:** blandings_7-23-1.jpg, -2.jpg, -3.jpg → three separate
1-page books. Unusable for multi-page JPG scanning workflow.
**Scanner naming convention observed:** base name + hyphen + number suffix.
This is the natural grouping key for Phase 2 append implementation.
**ZIP idea:** Accept .zip of JPGs as single ingest unit → one book.
Watcher detects .zip → extract → sort by filename → OCR in order → one book.
Clean solution, no UI needed, natural workflow (zip folder before dropping).
Add .zip to SUPPORTED extensions in watcher.py.
**Alternative:** Auto-group by base name — all files sharing same base name
dropped within N seconds treated as one book. Fragile timing-wise.
**Recommendation:** ZIP approach is cleaner. Implement in Phase 2.
**Status:** Deferred — later (tracked with Book Append above).


### UAT finding: PDF cover pages with layered text produce doubled letters
"Automate the Boring Stuff" p.1 — publisher used layered/shadowed text for
visual effect. pdfplumber reads both layers: "AUTOMATE" → "AAUUTTOOMMAATTEE".
Kore handled it by reading fast/skipping — unclear exactly what happened,
couldn't replay to check (reinforces need for audio scrubber).
**Fix:** Hard to solve generally. Could detect and skip pages where >30% of
characters are doubled. Or just accept cover pages are broken and use
page range selector (already tracked) to start from p.2.
**Severity:** Low — only affects cover pages, content pages are fine.

### UAT finding: can't replay to investigate odd audio moments
Kore did something interesting on the doubled-letter page — read too fast
to catch, no way to go back. Scrubber + replay would have allowed immediate
investigation. Reinforces that fix (parked above).


### UAT finding: pdfplumber linearises tables into readable prose
Automate p.47 — math operators table extracted as flowing text:
"** Exponent 2 ** 3 8 % Modulus/remainder 22 % 8 6..."
Reads naturally when spoken by Kore. Column headers provide context.
Positive finding — tables usable by ear for simple reference tables.
Complex tables with merged cells or nested structure likely worse.

### UAT finding: Python REPL code blocks extracted cleanly
>>> prompts, expressions and results all preserved in order.
Kore reads "greater than greater than greater than 2 + 3 * 6, 20" —
verbose but intelligible. Usable for following along with code examples.


### UAT finding: Kore interprets mathematical operators semantically
Observed on Automate p.47:
- ** → "exponent" (correct)
- % → "percent" (close enough)
- // → "slash slash" (literal, less elegant)
- * → skipped or read as multiplication context
Inconsistent but followable, especially when table provides prior context.
"The ** operator" → "The exponent operator" — actually cleaner than reading
"asterisk asterisk operator". Kore's interpretation adds value here.
Overall: maths/operator heavy pages are usable by ear. Not perfect, good enough.


### UAT finding: Kore silently skips lines starting with symbols
"** Exponent 2 ** 3 8" — the leading ** was skipped entirely.
Kore started reading from "Exponent". When ** appears inline later
("The ** operator") it reads as "exponent". Leading symbols on a line
are dropped silently.
Likely a TTS pre-processing behaviour — treats leading punctuation/symbols
as formatting artefacts rather than content.
Not fixable in our code — model behaviour. Awareness note only.


### Model names and free tier availability will keep changing
Gemini model strings, quotas, and free tier availability change frequently.
Currently configured in config.py (single source of truth for all model names).
**Observed today:** 2.5 Flash RPD limit hit after combined OCR+TTS usage.
3.1 Flash Lite has 500 RPD — better for OCR-heavy workloads. Now confirmed
as OCR model.
**Long term:** Model names and fallback order are already in config.py.
User can update without touching core code.


### Files in inbox at Flask startup are not processed
**What happens:** Watcher only detects new files dropped while Flask is running.
A file already sitting in inbox/ when app starts is silently ignored.
**Fix:** On startup, scan inbox/ for any unprocessed files and ingest them.
Simple loop in app.py after start_watcher() — check inbox/ for supported
files not in done/, run ingest() on each.
**Files:** app.py only.
**Status:** Deferred — later.


### OCR engine toggle in UI does not affect watcher — watcher uses startup engine
**What happens:** Clicking Gemini/Tesseract in sidebar saves to localStorage only.
Watcher thread started at Flask startup with hardcoded engine="gemini".
New files dropped after toggling still use Gemini.
**Resolution:** OCR toggle removed entirely — shelved permanently. Toggle was
misleading on two levels (not sent to backend; pdfplumber used regardless for
text-native PDFs). Replaced by the trace panel (shipped 2026-07-19 — the
"State Identifier" idea from the lost June brief, delivered). Engine
selection returns as a meaningful choice at upload time — see the
upload-button item in `docs/honest-pitch.md` §4.


### UAT finding: Tesseract handles diacritics in scanned Indian English text
A Suitable Boy (scanned PDF) — "namasté" preserved correctly by Tesseract.
Latin-script diacritics in Indian English publishing work fine.
Tesseract would NOT handle Devanagari or other non-Latin scripts without
a separately trained language model.
Positive finding — Tesseract viable for Indian English literature.


---

## OCR Engine Decision Matrix (building from UAT evidence)

Use this to guide recommendations to user and eventual smart engine selection in code.

| Content type         | Tesseract | Gemini Vision | Winner so far |
|----------------------|-----------|---------------|---------------|
| Novel, clean scan    | ✅ Good   | ✅ Excellent  | Gemini slight edge, Tesseract fine |
| Indian English, diacritics (scanned) | ✅ Good | untested | Tesseract confirmed |
| Text-native PDF      | N/A       | N/A           | pdfplumber (no OCR needed) |
| Technical textbook (scanned) | untested | untested | TBD |
| JPG single page      | untested  | ✅ Good       | TBD |
| Multi-column layout  | ⚠️ known weakness | ✅ Better | Gemini |
| Non-Latin script     | ⚠️ needs language model | ✅ Better | Gemini |
| Quota cost           | Free, unlimited | 500 RPD free tier (3.1 Flash-Lite) | Tesseract for bulk still safest |
| Speed                | Fast, local | ~13s/page (RPM_DELAY=0 — no proactive wait; 429s retried) | Tesseract for large books |
| Prose textbook (text-native) | ✅ Good | N/A | pdfplumber confirmed |

**Note 2026-07-20:** the bulk recommendation below was written when the OCR
model was believed to have 20 RPD; at the real 500 RPD (3.1 Flash-Lite) a
300-page scanned book fits in one day's quota. The Tesseract-first advice may
still stand on speed/quota-thrift grounds — OD's call to revisit, not a
silent flip.

**Emerging recommendation:**
- Large scanned books (>20 pages): Tesseract first, Gemini for problem pages
- Short scans or high-value content: Gemini
- Text-native PDFs: pdfplumber always
- Non-Latin or complex layouts: Gemini always


### TTS checks Gemini endpoint on every request even after quota exhausted
**What happens:** After both Gemini TTS models hit 429, every subsequent page
still attempts Gemini first, gets 429, then falls back to gTTS.
Unnecessary API call + latency on every page for rest of the day.
**Status:** ✅ FIXED — `_gemini_available()` in tts.py uses session-level exhaustion
flag with midnight Pacific Time reset via zoneinfo.


### TTS Gemini quota exhaustion — proper reset detection
**Gemini RPD resets at midnight Pacific Time (PT) exactly.**
Source: confirmed online.
**Fix:** Store exhaustion timestamp, not just a flag.
Check if midnight PT has passed since exhaustion — if yes, retry Gemini.
No API polling needed — purely time-based calculation.
Requires: pytz library (or Python 3.9+ zoneinfo module — no extra install).
```python
from zoneinfo import ZoneInfo
from datetime import datetime

_gemini_exhausted_at = None  # datetime or None

def _gemini_available():
    if _gemini_exhausted_at is None:
        return True
    pt = ZoneInfo('America/Los_Angeles')
    now_pt = datetime.now(pt)
    exhausted_pt = _gemini_exhausted_at.astimezone(pt)
    return now_pt.date() > exhausted_pt.date()
```
**Status:** ✅ FIXED — implemented exactly as above in tts.py.
**Note:** zoneinfo is stdlib in Python 3.9+ — no pip install needed.


### Add FORCE_GTTS flag to tts.py for manual quota conservation
**What:** Single hardcoded flag at top of tts.py.
`FORCE_GTTS = False` — set True to skip Gemini entirely, use gTTS for all TTS.
Restart Flask after changing. Useful for days when Gemini quota should be
saved for specific high-value books.
**Status:** ✅ ADDRESSED — implemented better as `DEFAULT_TTS_ENGINE = "gemini"` in
config.py. Set to "gtts" and restart to force gTTS globally. Config is the right
home for this, not a hardcoded flag.


### RPD vs RPM detection — use structured metadata, not string matching
**Risk with string matching:** Google may change error strings anytime.
"Daily"/"per day" is fragile. Structured metadata is stable API contract.
**Better approach:**
1. Check `e.details` for `google.rpc.QuotaFailure` type
2. Look for 'day' or 'daily' in `quotaMetric` field
3. String match only as fallback if metadata is empty
4. Shared API key risk: RPD failure may look like RPM burst — metadata helps distinguish
**Status:** ✅ FIXED — three-tier detection strategy in `classify_api_error()` in pipeline.py.
**Updated 11 June 2026:** the R0 string-`details` crash is fixed (isinstance guard +
5xx range, by OD; confirmed in code review). The error still seen at the 2.5→3.1
handoff was NOT a classification gap — it was the HTTP-200/`candidates=None` case,
which never reaches the classifier; fixed via `_validate_audio()` (see session
section at top).


### UAT finding: Tesseract works well on prose-heavy textbooks (text-native PDF)
Database Systems textbook — clean extraction, section headers preserved,
figure captions intact, full paragraphs. Diagrams silently dropped (expected).
Italic formatting lost but words correct — fine for listening.
Tesseract confirmed viable for academic/technical prose, not just novels.
Update to OCR decision matrix: Tesseract ✅ for prose textbooks (text-native).


---

## Workflow Notes (inform future fixes)

### Scanning setup
- Scanner: printer, outputs PDF (multi-page) or JPG (one per page, suffix -1, -2...)
- DPI options: 100, 200, 300
- Size: Letter or A4, cropped to novel size after scanning
- Natural novel workflow: multi-page PDF per session → one ingest → one book ✓
- JPG batch: files share base name with -1, -2 suffix → natural grouping hook for Phase 2 append
- **Confirmed real pattern:** chunk scanning (20-30 pages per session). Full-book
  single-session scan is not realistic.

### DPI recommendation (not yet tested)
200dpi is likely the sweet spot for Gemini OCR on novel pages.
100dpi may lose detail on smaller fonts. 300dpi produces larger files with
diminishing OCR returns. Worth testing 200 vs 300 on one page to confirm.

### Phase 2 — append pages to existing book
Individual page PDFs for textbook random access: practical desire, impractical
at scanner. Implement as: detect base filename match → prompt user to append
to existing book or create new. JPG batches (-1, -2) → auto-group by base name.
Do not implement until Phase 1 is stable.
