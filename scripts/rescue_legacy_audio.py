"""
rescue_legacy_audio.py — one-off migration of cached Gemini TTS audio from
old Noëtone folders into this library.

WHY: Gemini TTS quota is 10 RPD/model — the cached .wav files in the old
folders represent days of quota. The current app still serves legacy per-page
audio first (app.py page_audio step 1 → db.get_audio_path), so old audio can
be imported as data with zero app-code changes.

WHAT IT DOES:
  --report (default, read-only)
      Inventories all old books with on-disk .wav audio, groups same-book
      variants across sources (UAT re-ingests of the same title), verifies
      pagination alignment by comparing page text, and writes
      docs/journey/legacy-audio-rescue-report.md. Nothing is modified.
  --apply
      After OD approves the report: backs up reader.db, imports each group
      (book + pages from the old DB's text, audio files copied in,
      pages.audio_path set), deletes the 15-page Sphere excerpt, and writes
      docs/journey/legacy-audio-map.md. Old folders are NEVER modified.

RULES (decided 2026-07-05, see docs/PROVENANCE.md):
  • Gemini .wav only — gTTS .mp3 pages are skipped (they re-synthesize
    with Gemini batching on play) but are listed in the map doc.
  • Old pages.audio_path strings are never trusted (stale prefixes);
    the folder name + page_NNNN filename are the source of truth.
  • Ambiguous variant groups are imported SEPARATELY, never force-merged.

Usage (from repo root, app STOPPED):
  .venv/bin/python scripts/rescue_legacy_audio.py --report
  .venv/bin/python scripts/rescue_legacy_audio.py --apply
  .venv/bin/python scripts/rescue_legacy_audio.py --apply --skip "gunslinger" \
      --separate "sphere"
"""

import argparse
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import config          # noqa: E402
import db as app_db    # noqa: E402

# ── Sources (read-only, never modified) ───────────────────────────────────────
# folder_scheme: how audio/<folder> maps to a book row.
#   "slug_uuid8" → f"{slug(title)}_{book_id[:8]}"   (noetone-old)
#   "bare_uuid"  → folder name == book_id            (prototypes)
SOURCES = [
    {"name": "noetone-old",
     "db":    Path("/Users/od/dev/noetone-old/reader.db"),
     "audio": Path("/Users/od/dev/noetone-old/audio")},
    {"name": "tts-books",
     "db":    Path("/Users/od/research/P-noetone_old/tts-books/reader.db"),
     "audio": Path("/Users/od/research/P-noetone_old/tts-books/audio")},
    {"name": "tts-reader",
     "db":    Path("/Users/od/research/P-noetone_old/tts-reader/reader.db"),
     "audio": Path("/Users/od/research/P-noetone_old/tts-reader/audio")},
]

REPORT_PATH = REPO / "docs" / "journey" / "legacy-audio-rescue-report.md"
MAP_PATH    = REPO / "docs" / "journey" / "legacy-audio-map.md"
BACKUP_DIR  = REPO / "backups"

SIMILARITY_THRESHOLD = 0.90   # normalized page-text match to allow stitching
SAMPLE_PAGES         = 8      # max shared pages compared per variant pair

# Tokens ignored when grouping title variants ("Crichton Sphere Dwnld" etc.)
JUNK_TOKENS = {"dwnld", "download", "copy", "final", "new", "v2", "test",
               "the", "a", "an"}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _slug(title: str) -> str:
    """Same slug formula as old and new tts.py _book_folder."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]


def _norm_text(text: str) -> str:
    return " ".join(text.split()).lower()


def _title_tokens(title: str) -> frozenset:
    toks = set(re.findall(r"[a-z0-9]+", title.lower())) - JUNK_TOKENS
    return frozenset(toks) or frozenset(re.findall(r"[a-z0-9]+", title.lower()))


def _ro_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _page_num_from_file(p: Path) -> int | None:
    m = re.fullmatch(r"page_(\d+)", p.stem)
    return int(m.group(1)) if m else None


# ── Inventory ─────────────────────────────────────────────────────────────────

class Variant:
    """One old ingest of one book, with its on-disk audio."""

    def __init__(self, source: str, row: sqlite3.Row, folder: Path):
        self.source      = source
        self.book_id     = row["id"]
        self.title       = row["title"]
        self.source_file = row["source_file"]
        self.total_pages = row["total_pages"]
        self.added_at    = row["added_at"]
        self.ocr_engine  = row["ocr_engine"]
        self.folder      = folder
        self.wav: dict[int, Path] = {}
        self.mp3: dict[int, Path] = {}
        for f in sorted(folder.iterdir()):
            n = _page_num_from_file(f)
            if n is None:
                continue
            if f.suffix == ".wav":
                self.wav[n] = f
            elif f.suffix == ".mp3":
                self.mp3[n] = f
        self.pages_text: dict[int, str] = {}   # loaded lazily

    def load_text(self, conn: sqlite3.Connection):
        rows = conn.execute(
            "SELECT page_number, raw_text FROM pages WHERE book_id = ?",
            (self.book_id,)
        ).fetchall()
        self.pages_text = {r["page_number"]: r["raw_text"] for r in rows}

    @property
    def label(self) -> str:
        return f"{self.title!r} [{self.source}, {self.book_id[:8]}]"

    def wav_range(self) -> str:
        if not self.wav:
            return "—"
        ns = sorted(self.wav)
        return f"{len(ns)} wav (p.{ns[0]}–{ns[-1]})"


def collect_variants() -> tuple[list[Variant], list[str]]:
    """All old books with ≥1 .wav on disk, plus notes on orphans/oddities."""
    variants, notes = [], []
    for src in SOURCES:
        if not src["db"].exists() or not src["audio"].exists():
            notes.append(f"⚠ {src['name']}: db or audio dir missing — skipped")
            continue
        conn = _ro_conn(src["db"])
        books = conn.execute("SELECT * FROM books").fetchall()
        folders = {p.name: p for p in src["audio"].iterdir() if p.is_dir()}
        claimed = set()
        for row in books:
            folder = folders.get(row["id"])                       # bare uuid
            if folder is None:                                    # slug_uuid8
                folder = folders.get(f"{_slug(row['title'])}_{row['id'][:8]}")
            if folder is None:
                continue
            claimed.add(folder.name)
            v = Variant(src["name"], row, folder)
            if v.wav:
                v.load_text(conn)
                variants.append(v)
            elif v.mp3:
                notes.append(f"mp3-only (skipped, kept in place): "
                             f"{row['title']!r} [{src['name']}] — "
                             f"{len(v.mp3)} mp3 in {folder}")
        for name, folder in folders.items():
            if name not in claimed:
                n_files = sum(1 for f in folder.iterdir()
                              if f.suffix in (".wav", ".mp3"))
                notes.append(f"orphan folder (no book row, archive-only): "
                             f"{src['name']}/audio/{name} — {n_files} files")
        conn.close()
    return variants, notes


# ── Grouping + alignment ──────────────────────────────────────────────────────

def group_variants(variants: list[Variant]) -> list[list[Variant]]:
    """Union-find on title-token subset relation."""
    parent = list(range(len(variants)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    toks = [_title_tokens(v.title) for v in variants]
    for i in range(len(variants)):
        for j in range(i + 1, len(variants)):
            if toks[i] and toks[j] and (toks[i] <= toks[j] or toks[j] <= toks[i]):
                parent[find(i)] = find(j)

    groups: dict[int, list[Variant]] = {}
    for i, v in enumerate(variants):
        groups.setdefault(find(i), []).append(v)
    return sorted(groups.values(), key=lambda g: -sum(len(v.wav) for v in g))


def check_alignment(base: Variant, other: Variant) -> tuple[bool, float, int]:
    """Can `other`'s audio be stitched onto `base`'s pagination?
    Compares text of shared pages, prioritizing other's audio-bearing pages.
    Returns (ok, min_similarity, pages_compared)."""
    # Prefer substantial pages: front matter (covers, TOC, near-empty pages)
    # OCRs inconsistently between runs and produced a false SEPARATE verdict
    # for the 299p Sphere variant (fixed 2026-07-05 — see fixes.md).
    shared = sorted(set(other.pages_text) & set(base.pages_text),
                    key=lambda n: (n not in other.wav, n))
    substantial = [n for n in shared
                   if min(len(base.pages_text[n]), len(other.pages_text[n])) >= 400]
    sample = (substantial or shared)[:SAMPLE_PAGES]
    if not sample:
        return False, 0.0, 0
    min_sim = 1.0
    for n in sample:
        sim = SequenceMatcher(None, _norm_text(base.pages_text[n]),
                              _norm_text(other.pages_text[n])).ratio()
        min_sim = min(min_sim, sim)
    return min_sim >= SIMILARITY_THRESHOLD, min_sim, len(sample)


class GroupPlan:
    def __init__(self, group: list[Variant]):
        # base = fullest pagination; ties broken by most audio
        self.base = max(group, key=lambda v: (v.total_pages, len(v.wav)))
        self.key  = _slug(self.base.title) or self.base.book_id[:8]
        self.stitched:  list[tuple[Variant, float, int]] = []
        self.separate:  list[tuple[Variant, float, int]] = []
        for v in group:
            if v is self.base:
                continue
            ok, sim, n = check_alignment(self.base, v)
            (self.stitched if ok else self.separate).append((v, sim, n))

    def coverage(self) -> dict[int, tuple[Path, Variant]]:
        """page_number → (wav path, contributing variant). Newer file wins."""
        cov: dict[int, tuple[Path, Variant]] = {}
        for v in [self.base] + [t[0] for t in self.stitched]:
            for n, f in v.wav.items():
                if n not in cov or f.stat().st_mtime > cov[n][0].stat().st_mtime:
                    cov[n] = (f, v)
        return cov


# ── Report mode ───────────────────────────────────────────────────────────────

def write_report(plans: list[GroupPlan], notes: list[str],
                 skip: set, separate: set) -> str:
    existing = {b["title"].lower(): b for b in app_db.list_books()}
    lines = [
        "# Legacy audio rescue — report",
        "",
        f"Generated {datetime.now():%Y-%m-%d %H:%M} by "
        "`scripts/rescue_legacy_audio.py --report`. Read-only run — nothing "
        "was changed. Review, then run `--apply` (with `--skip`/`--separate` "
        "overrides if needed).",
        "",
    ]
    total_wav = 0
    for plan in plans:
        action = ("SKIP (per --skip)" if plan.key in skip else "IMPORT")
        forced = plan.key in separate
        cov = plan.coverage()
        if plan.key not in skip:
            # stitched coverage + every separate variant's own files
            total_wav += len(cov) + sum(len(v.wav) for v, _s, _n in plan.separate)
        ns = sorted(cov)
        lines += [f"## Group `{plan.key}` — {action}", ""]
        lines += [f"- **Base**: {plan.base.label} — {plan.base.total_pages} "
                  f"pages ingested, {plan.base.wav_range()}"]
        for v, sim, n in plan.stitched:
            verdict = ("separate (forced by --separate)" if forced
                       else f"STITCH ✓ (min text similarity {sim:.2f} "
                            f"over {n} shared pages)")
            lines += [f"- {v.label} — {v.total_pages} pages, "
                      f"{v.wav_range()} → {verdict}"]
        for v, sim, n in plan.separate:
            why = (f"min similarity {sim:.2f} over {n} pages"
                   if n else "no shared pages")
            lines += [f"- {v.label} — {v.total_pages} pages, {v.wav_range()} "
                      f"→ SEPARATE import ✗ ({why}) — will appear as "
                      f"“{v.title} ({v.total_pages}p, {v.source})”"]
        if ns and not forced:
            lines += ["", f"**Stitched coverage**: {len(cov)} pages with "
                          f"audio (p.{ns[0]}–p.{ns[-1]}, gaps re-synthesize "
                          f"on play)"]
        clash = existing.get(plan.base.title.lower())
        if clash:
            lines += ["", f"⚠ Title collision with existing library book "
                          f"(id `{clash['id'][:8]}`, {clash['total_pages']}p) "
                          f"— import gets suffix “(rescued)”."]
        lines += [""]
    lines += ["## Not imported (kept in place)", ""]
    lines += [f"- {n}" for n in notes] or ["- none"]
    lines += ["", f"**Total .wav files to copy: {total_wav}** "
                  "(originals untouched)"]
    return "\n".join(lines) + "\n"


# ── Apply mode ────────────────────────────────────────────────────────────────

def _assert_app_stopped():
    r = subprocess.run(["pgrep", "-f", "app.py"], capture_output=True)
    if r.returncode == 0:
        sys.exit("ABORT: app.py appears to be running (pgrep matched). "
                 "Stop the app before --apply.")


def _backup_new_db():
    BACKUP_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH)
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    conn.close()
    dest = BACKUP_DIR / f"reader.db.{datetime.now():%Y%m%d-%H%M%S}.bak"
    shutil.copy2(config.DB_PATH, dest)
    print(f"[backup] {dest}")
    return dest


def _delete_sphere_excerpt() -> str | None:
    """Delete the known 15-page audio-less Sphere test ingest (OD-approved),
    guarded so it can never hit anything else."""
    for b in app_db.list_books():
        if b["title"] == "Sphere" and b["total_pages"] == 15:
            with app_db.get_conn() as conn:
                batches = conn.execute(
                    "SELECT COUNT(*) c FROM tts_batches WHERE book_id = ?",
                    (b["id"],)).fetchone()["c"]
                audio = conn.execute(
                    "SELECT COUNT(*) c FROM pages WHERE book_id = ? "
                    "AND audio_path IS NOT NULL", (b["id"],)).fetchone()["c"]
            if batches == 0 and audio == 0:
                app_db.delete_book(b["id"])
                return b["id"]
            print(f"[apply] NOT deleting Sphere {b['id'][:8]} — has "
                  f"{batches} batches / {audio} audio pages (unexpected)")
    return None


def import_book(title: str, base: Variant,
                cov: dict[int, tuple[Path, Variant]],
                existing_titles: set) -> dict:
    if title.lower() in existing_titles:
        title = f"{title} (rescued)"
    new_id = str(uuid.uuid4())
    app_db.insert_book(new_id, title, base.source_file,
                       ocr_engine=base.ocr_engine)
    app_db.save_bookmark(new_id, 1)

    # Base text for every page; stitched variants may hold pages base lacks.
    all_text = dict(base.pages_text)
    for n, (_f, v) in cov.items():
        if n not in all_text and n in v.pages_text:
            all_text[n] = v.pages_text[n]
    for n in sorted(all_text):
        app_db.insert_page(new_id, n, all_text[n])
    app_db.update_book_page_count(new_id)

    out_dir = config.AUDIO_DIR / f"{_slug(title)}_{new_id[:8]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for n, (f, _v) in sorted(cov.items()):
        if n not in all_text:
            print(f"[apply]   ⚠ audio for p.{n} has no text row — skipped "
                  f"({f})")
            continue
        dest = out_dir / f"page_{n:04d}.wav"
        shutil.copy2(f, dest)
        app_db.save_audio_path(new_id, n, str(dest))
        copied += 1
    print(f"[apply] imported {title!r}: {len(all_text)} pages, "
          f"{copied} audio files → {out_dir.name}")
    return {"title": title, "book_id": new_id, "pages": len(all_text),
            "audio": copied, "folder": out_dir.name}


def write_map(imported: list[dict], plans: list[GroupPlan],
              notes: list[str], deleted_excerpt: str | None):
    lines = [
        "# Legacy audio map — hash folders → books",
        "",
        f"Generated {datetime.now():%Y-%m-%d %H:%M} by the rescue script "
        "(--apply). Originals were copied, never moved or deleted.",
        "", "## Imported into this library", "",
        "| New title | New book_id | Pages | Audio pages | New folder |",
        "|---|---|---|---|---|",
    ]
    for r in imported:
        lines += [f"| {r['title']} | `{r['book_id'][:8]}` | {r['pages']} "
                  f"| {r['audio']} | `audio/{r['folder']}` |"]
    lines += ["", "## Old hash folders and where they went", ""]
    for plan in plans:
        for v in [plan.base] + [t[0] for t in plan.stitched + plan.separate]:
            lines += [f"- `{v.source}/audio/{v.folder.name}` — {v.title!r}, "
                      f"{v.wav_range()}, {len(v.mp3)} mp3 (mp3s stay in "
                      f"place)"]
    lines += ["", "## Kept in place (not imported)", ""]
    lines += [f"- {n}" for n in notes] or ["- none"]
    if deleted_excerpt:
        lines += ["", f"Deleted from library: 15-page Sphere test excerpt "
                      f"(`{deleted_excerpt[:8]}`), OD-approved 2026-07-05."]
    MAP_PATH.write_text("\n".join(lines) + "\n")
    print(f"[apply] map written → {MAP_PATH}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--report", action="store_true", help="dry-run inventory (default)")
    ap.add_argument("--apply",  action="store_true", help="perform the import")
    ap.add_argument("--skip", action="append", default=[], metavar="GROUP",
                    help="group key to skip entirely (see report headings)")
    ap.add_argument("--separate", action="append", default=[], metavar="GROUP",
                    help="import this group's variants separately (no stitch)")
    ap.add_argument("--rename", action="append", default=[],
                    metavar="GROUP=TITLE",
                    help="import a group under a corrected title, e.g. "
                         '--rename "test=I, Robot"')
    args = ap.parse_args()
    skip, separate = set(args.skip), set(args.separate)
    renames = dict(r.split("=", 1) for r in args.rename)

    variants, notes = collect_variants()
    plans = [GroupPlan(g) for g in group_variants(variants)]

    report = write_report(plans, notes, skip, separate)
    REPORT_PATH.write_text(report)
    print(report)
    print(f"[report] written → {REPORT_PATH}")

    if not args.apply:
        return

    _assert_app_stopped()
    _backup_new_db()
    existing_titles = {b["title"].lower() for b in app_db.list_books()}
    imported = []
    for plan in plans:
        if plan.key in skip:
            print(f"[apply] group {plan.key}: skipped per --skip")
            continue
        if plan.key in separate:
            todo = [(plan.base, plan.base.wav)] + \
                   [(v, v.wav) for v, _s, _n in plan.stitched + plan.separate]
        else:
            todo = [(plan.base, None)] + \
                   [(v, v.wav) for v, _s, _n in plan.separate]
        for v, own_wav in todo:
            if own_wav is None:                       # base + stitched
                cov = plan.coverage()
                title = renames.get(plan.key, plan.base.title)
            else:                                     # standalone variant
                if not own_wav:
                    continue
                cov = {n: (f, v) for n, f in own_wav.items()}
                title = (v.title if v is plan.base
                         else f"{v.title} ({v.total_pages}p, {v.source})")
            rec = import_book(title, v if own_wav is not None else plan.base,
                              cov, existing_titles)
            existing_titles.add(rec["title"].lower())
            imported.append(rec)

    deleted = _delete_sphere_excerpt()
    write_map(imported, plans, notes, deleted)
    print(f"[apply] DONE — {len(imported)} book(s) imported, "
          f"{sum(r['audio'] for r in imported)} audio files copied.")


if __name__ == "__main__":
    main()
