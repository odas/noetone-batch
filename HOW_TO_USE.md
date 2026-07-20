# How to use Noëtone

A short guide to living with the app day to day. (For installation, see [README.md](README.md).)

---

## The one thing to remember

**Drop a file anywhere on the app page — or into the `inbox/` folder. That's the whole workflow.**

Noëtone watches that folder, and the page itself now takes drops too (there's also a "＋ Add to shelf" button in the top bar). Anything you add is picked up automatically, turned into a listenable title, and shown on the shelf. Nothing to configure per file — the friction is meant to be zero.

Supported files: `.pdf`, `.jpg`, `.jpeg`, `.png`, `.txt`, `.md`.

---

## Listening

1. Click a title on the shelf (left side) to open it. The reader shows the
   current page and its batch-partner side by side, like an open book — both
   pages of one recording, ready together. The red ribbon marks where the
   voice is.
2. Press **▷** or hit the **spacebar**.
3. Move around:
   - `←` / `→` arrows — previous / next page
   - **Speed dropdown** — 0.5× up to 2.5×
   - The app **saves your place automatically**; reopen any time and continue.
4. **Chapters:** click **+ chapter** to mark the current page as the start of a chapter and give it a name. Useful for long books.
5. **Trace:** click **≣** on the right-edge rail to slide open the book's decision log — how the file was classified, every retry and why, which voice model answered, when the audio was confirmed. Handy when a book is mid-processing and you want to see what it's doing; it updates live while open.

The reader is intentionally calm — quiet paper-and-ink tones, with the text as the clearest thing on screen. It's built not to over-stimulate.

---

## Getting the best results

**Match the OCR prompt to your material.** In `config.py`, set `DEFAULT_OCR_PROMPT` to the closest fit:

- `novel` — prose, stories, general books
- `research` — papers and technical docs, *for listening*: figures come back as spoken descriptions ("The figure shows…"), equations in words, citations and headers skipped
- `textbook` — keeps code blocks, equations, technical terms verbatim (verify-by-eye material)
- `handwritten` — your own notes and handwritten pages

(For scanned PDFs the app currently always uses `DEFAULT_OCR_PROMPT`, so flip that setting before dropping the file, and flip it back after.)

**Headers, footers, and page numbers.** By default these *are* read aloud, which helps you keep track of where you are in a physical book. If you find them annoying, add this line to your chosen prompt in `config.py`:

> "Do not include page numbers, running headers, or footers."

**Choosing quality vs. quota.** The premium Gemini voice has a small daily allowance. For plain digital PDFs and text where voice quality matters less, set `DEFAULT_TTS_ENGINE = "gtts"` in `config.py` to conserve your Gemini voice calls for scanned books and handwriting, where the quality difference is large.

---

## What to expect with longer documents

- **Digital PDFs and text files** are near-instant — no API calls needed for extraction.
- **Scanned PDFs and photos** go through Gemini OCR, which is rate-limited on the free tier. A long scanned book is a background job — start it and walk away.
- **The first play of a page synthesizes its whole batch** (a few pages packed into one voice call), so there's a short wait — then every page in that batch plays instantly, and the next batch is prefetched while you listen.
- If a daily quota runs out mid-book, **everything processed so far is saved.** You'll see a message telling you where it stopped.

---

## Watching your daily usage

The bottom of the right-edge rail shows today's **voice** and **pages** (TTS and OCR) call counts, and turns red as you approach the free-tier limits. Limits reset at **midnight Pacific Time**.

---

## Re-processing audio at higher quality

If audio was generated with the basic voice (`.mp3`) and you want the premium Gemini voice instead, delete that `batch_NNNN.mp3` file from the `audio/<book>/` folder and play any page of it again — the app notices the missing file and regenerates the whole batch, trying Gemini first. (Older books may have per-page `page_NNNN` files instead; same trick, per page.)

---

## When something looks stuck

- **A scanned book is going slowly** — that's the free-tier rate limit, not a crash. Open the **trace** panel to watch it work, and let it run.
- **"Quota exhausted" messages** — you've hit Google's daily ceiling. Resume tomorrow, or re-process that book with `DEFAULT_OCR_ENGINE = "tesseract"` (local, no quota, lower accuracy).
- **A file didn't appear** — check it's a supported type, and check `reader.log` in the project folder for details.
- **Re-dropping a book you already added** — the app skips duplicates; delete the existing title first if you want to re-ingest it.
