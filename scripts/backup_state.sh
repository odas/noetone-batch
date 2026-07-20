#!/usr/bin/env bash
# backup_state.sh — snapshot Noëtone's precious state into backups/.
#
# WHAT GETS SAVED (and why):
#   reader.db  — the whole library: books, pages (OCR text), batches,
#                bookmarks, traces. OCR text is cheap to regenerate;
#                the BATCH ROWS are not — they map pages to audio files.
#   audio/     — the cached TTS audio. THE expensive part: every file here
#                cost real free-tier quota (~10 calls/day/model). This is
#                what you actually care about recovering.
#
# THE ONE RULE: db and audio travel TOGETHER, always. Batch rows in the db
# point at files in audio/ — restoring one without the other gives you a
# library that lists audio it can't play (or audio no book can reach).
#
# WHEN TO RUN: before any bulk library cleanup, before a demo, before
# letting an AI assistant near reader.db. Safe to run while the app is up
# (uses sqlite3 .backup, which handles WAL mid-write correctly).
#
# HOW TO RESTORE (a snapshot called state-<stamp>):
#   1. STOP the app first (Ctrl-C its terminal; check: pgrep -f app.py).
#   2. cd to the repo root, then:
#        cp  backups/state-<stamp>/reader.db  reader.db
#        rm  -f reader.db-wal reader.db-shm
#        rm  -rf audio && cp -R backups/state-<stamp>/audio audio
#   3. Restart the app. Library is exactly as it was at snapshot time —
#      anything ingested AFTER the snapshot is gone, so snapshot the
#      current state first if you might want it back too.
set -euo pipefail
cd "$(dirname "$0")/.."

STAMP=$(date +%Y%m%d-%H%M%S)
DEST="backups/state-$STAMP"
mkdir -p "$DEST"

sqlite3 reader.db ".backup '$DEST/reader.db'"
cp -R audio "$DEST/audio"

BOOKS=$(sqlite3 "$DEST/reader.db" "SELECT COUNT(*) FROM books;" 2>/dev/null || echo "?")
echo "Snapshot → $DEST"
echo "  books in db: $BOOKS · audio items: $(ls "$DEST/audio" | wc -l | tr -d ' ')"
echo "  Restore instructions are in the header of this script."
