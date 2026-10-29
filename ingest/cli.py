"""The `ingest` CLI: url | batch | reextract | status."""

import argparse
import collections
import csv
import itertools
import json
import os
import random
import re
import tempfile
import base64
import bisect
import sqlite3
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from . import (batch, breaker, collect, contacts, db, discover, embeds, extract,
               extract_batch, fetch, frames, geocode, pace, profiles, reelpage,
               score, sheet, transcribe, usage)


# The lock run-ingest.sh and discover-sitting.sh hold for their whole run.
INGEST_LOCK = Path("/tmp/reel-ingest.lock")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_say_lock = threading.Lock()


def say(msg: str) -> None:
    """print, one whole line at a time: reels finish on worker threads now,
    and two threads' prints can otherwise splice into one garbled line."""
    with _say_lock:
        print(msg, flush=True)


# whisper-cli loads its 1.6 GB model per call and runs on the GPU; two at
# once only fight over both. Extraction, an API wait, is what overlaps.
_whisper_lock = threading.Lock()


def _record_fetch_failure(conn, url: str, ts: str, e: Exception, tag: str = "   ") -> int:
    # No metadata yet, so key the row on the URL-parsed shortcode
    # (or the URL itself for nonstandard links — still unique).
    sc = fetch.parse_shortcode(url) or url
    db.upsert_post(conn, url=url, shortcode=sc, status="fetch_failed",
                   error=str(e)[:1000], fetched_at=ts)
    n = db.bump_attempts(conn, sc)
    say(f"{tag}fetch failed (try {n}): {e}")
    return n


def fetch_one(conn, url: str, page, ts: str) -> tuple[str, tuple | None]:
    """The browser half of one reel. Returns (outcome, (post, video) or None).

    Records a per-reel failure on the post row. Blocked propagates: it is
    the session, not the reel, and has to stop the whole run -- it once
    didn't, because it is an Exception and the catch-all below took it.
    """
    say(f"-> {url}")
    try:
        return "ok", fetch.download(url, page)
    except breaker.Blocked as e:
        # Still stops the run -- but this reel is recorded and given up on
        # first. Left pending, it is drawn again the next day, and one reel
        # did trip the breaker three days running (DdrisPchHfo, Sep 25-27).
        # If the block was real, losing one reel is nothing.
        sc = fetch.parse_shortcode(url) or url
        _record_fetch_failure(conn, url, ts, e)
        db.exhaust(conn, sc)
        raise
    except reelpage.ReelUnavailable as e:
        _record_fetch_failure(conn, url, ts, e)
        # fails the same way every time: asking again is a wasted page load
        if e.outcome in ("no_video", "restricted"):
            db.exhaust(conn, fetch.parse_shortcode(url) or url)
        return e.outcome, None
    except Exception as e:
        _record_fetch_failure(conn, url, ts, e)
        return "unknown", None


def finish_one(conn, url: str, post: dict, src: Path, ts: str) -> None:
    """The local half of one reel: prepare, transcribe, extract. Touches
    neither the browser nor Instagram, so it runs on a worker thread with
    its own connection. Every stage failure is recorded on the post row
    and swallowed -- a run must never die on one bad reel."""
    tag = f"   [{post['code']}] "
    try:
        meta, video, wav = fetch.prepare(post, src)
    except Exception as e:
        _record_fetch_failure(conn, url, ts, e, tag)
        return

    upload_date = meta.get("upload_date")  # YYYYMMDD, as yt-dlp wrote it
    if upload_date and len(upload_date) == 8:
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
    common = dict(
        url=url,
        shortcode=meta["id"],
        # 'channel' is the @username on Instagram; 'uploader' is the display name
        reviewer_handle=meta.get("channel") or meta.get("uploader") or meta.get("uploader_id"),
        upload_date=upload_date,
        duration_seconds=meta.get("duration"),
        caption=meta.get("description"),
        fetched_at=ts,
        # raw_metadata without its bulky parts, and the fields read out of it
        **db.meta_fields(meta),
    )

    if wav is None:
        # Silent video (Instagram strips audio from copyright-claimed reels).
        # Not a failure -- extraction still reads the caption and the frames,
        # which is where the restaurant name usually is anyway.
        # segments "[]" rather than NULL: NULL means "never transcribed" to the
        # frames pass, which would extract a wav from a video that has no audio
        # and try again. An empty list means decided.
        transcript, engine, segs, language = "", None, [], None
        say(f"{tag}no audio track — extracting from caption + frames only")
    else:
        try:
            with _whisper_lock:
                transcript, engine, segs, language = transcribe.transcribe(wav)
        except Exception as e:
            db.upsert_post(conn, **common, status="transcribe_failed",
                           error=str(e)[:1000])
            say(f"{tag}transcribe failed: {e}")
            return

    low = transcribe.is_low_content(transcript)
    post_id = db.upsert_post(conn, **common, transcript=transcript,
                             transcript_engine=engine, low_content=low, status="ok",
                             segments=json.dumps(segs, ensure_ascii=False),
                             language=language)
    # The WAV was only ever whisper's input. Now that the transcript is
    # committed nothing reads it again (reextract re-samples frames from the
    # .mp4 and reads the transcript from SQLite), and ffmpeg can rebuild it
    # from the video if it's ever needed. ~3.4 MB per reel otherwise.
    if wav is not None:
        wav.unlink(missing_ok=True)
    if low:
        say(f"{tag}low_content: transcript under 50 chars (music-only reel?)")
    # Extraction still runs on low-content reels: the caption and on-screen
    # text often name the restaurant and location even when nobody speaks.
    # Through the Batch API by default, at half price: queued here, submitted
    # and collected between bouts (extract_batch.tick), drained before the
    # nightly publish. EXTRACT_BATCH=0 extracts now, as before 2026-10-05.
    if os.environ.get("EXTRACT_BATCH", "1") != "0":
        extract_batch.enqueue(conn, post_id)
        say(f"{tag}queued for batch extraction")
        return
    frames = fetch.sample_frames(video, meta.get("duration") or 0)
    run_extraction(conn, post_id, common["caption"], transcript, frames, tag,
                   language=language)


def process_url(conn, url: str, page) -> str:
    """One reel end to end, both halves in sequence (`ingest url`).
    Returns the fetch outcome; later-stage failures are on the post row."""
    ts = now_iso()
    outcome, got = fetch_one(conn, url, page, ts)
    if got:
        finish_one(conn, url, *got, ts)
    return outcome


def run_extraction(conn, post_id: int, caption, transcript, frames,
                   tag: str = "   ", language: str | None = None) -> None:
    try:
        data, raw, model = extract.extract(caption, transcript, frames,
                                           language=language, log_ref=str(post_id))
    except Exception as e:
        # No attempts bump: extraction failing is our side (an API outage, a
        # billing lapse, a prompt that needs more tokens), and the fix is
        # `reextract`, not abandoning the reel. attempts is only for reels
        # Instagram will not give us.
        conn.execute("UPDATE posts SET status = 'extract_failed', error = ? WHERE id = ?",
                     (str(e)[:1000], post_id))
        conn.commit()
        say(f"{tag}extract failed: {e}")
        return
    db.insert_extraction(conn, post_id, model, data, raw, now_iso())
    conn.execute("UPDATE posts SET status = 'ok', error = NULL, attempts = 0 "
                 "WHERE id = ?", (post_id,))
    conn.commit()
    mentions = data.get("mentions") or []
    summary = ", ".join(f"{m.get('restaurant_name') or '?'} ({m.get('city') or 'no city'})"
                        for m in mentions)
    say(f"{tag}ok: {summary or 'no restaurant identified'}")


def too_old(url: str) -> bool:
    """Posted more than MAX_REEL_AGE_YEARS ago (default 3; 0 turns it off),
    by the date its shortcode encodes -- known before fetching anything.
    A link with no shortcode has no known age and is kept."""
    years = float(os.environ.get("MAX_REEL_AGE_YEARS", "3"))
    when = fetch.posted_at(fetch.parse_shortcode(url)) if years > 0 else None
    return bool(when) and when < datetime.now(timezone.utc) - timedelta(days=365.25 * years)


def url_done(conn, url: str, sc: str | None) -> bool:
    """This URL's reel is ingested -- by its own shortcode, or under the one
    an alias link redirected to (see db.url_ok)."""
    return bool(sc and db.post_ok(conn, sc)) or db.url_ok(conn, url)


# One bad reel is routine; ten in a row is the machine, not the data.
MAX_CONSECUTIVE_FAILURES = 10


def fetch_urls(conn, urls: list[str], force: bool = False) -> tuple[int, int]:
    """Fetch each URL in order through the anonymous browser; transcribe
    and extract on a worker pool. Shared by `batch` and `run`. Returns
    (fetched, skipped).

    The browser used to sit idle for the ~12s it took to process each reel
    (shrink, whisper, the extraction call) before loading the next. Now it
    hands the downloaded video to a worker and moves on, paced only by
    BATCH_SLEEP_MIN/MAX -- so reel pages come faster, which is the point,
    and that knob is how to slow them back down. PROCESS_WORKERS sets the
    pool size; a bounded queue in front of it makes the browser wait when
    processing falls behind, so a slow API never piles up videos.

    Raises Blocked -- straight from a login wall or challenge, or after
    UNKNOWN_STREAK_TO_TRIP unreadable pages in a row. Nothing here retries
    into a block. Reels already downloaded still finish before it
    propagates; the caller trips the breaker and ends the run.
    """
    todo = []
    skipped = 0
    for url in urls:
        sc = fetch.parse_shortcode(url)
        if not force and (url_done(conn, url, sc) or (sc and db.post_exhausted(conn, sc))
                          or too_old(url)):
            skipped += 1
        else:
            todo.append(url)
    if not todo:
        return 0, skipped   # no browser for nothing to do

    workers = max(1, int(os.environ.get("PROCESS_WORKERS", "3")))
    slots = threading.BoundedSemaphore(workers * 2)
    broken_lock, stop = threading.Lock(), threading.Event()
    broken = 0

    def work(url, post, src, ts):
        nonlocal broken
        c = db.connect()   # sqlite connections stay on their own thread
        try:
            finish_one(c, url, post, src, ts)
            with broken_lock:
                broken = 0
        except Exception as e:
            # finish_one records per-stage failures on the post row itself,
            # so getting here means something outside those handlers broke --
            # a locked database, a full disk. The url stays pending, so it
            # retries next time.
            say(f"   [{post['code']}] ABORTED: {type(e).__name__}: {e}")
            try:
                c.rollback()
            except Exception:
                pass
            with broken_lock:
                broken += 1
                if broken >= MAX_CONSECUTIVE_FAILURES:
                    stop.set()
        finally:
            c.close()
            slots.release()

    fetched = unknown = failing = 0
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reel")
    try:
        with reelpage.anon_page() as page:
            for url in todo:
                if stop.is_set():
                    # Systemic, not one bad reel. Stopping beats spending the
                    # day downloading reels that all fail the same way.
                    say(f"stopping: {MAX_CONSECUTIVE_FAILURES} reels in a row "
                        "failed outside their own error handling")
                    break
                if fetched:
                    # Randomized delay between reel pages -- only between
                    # actual fetches, skipped URLs don't cost a sleep.
                    lo = float(os.environ.get("BATCH_SLEEP_MIN", "3"))
                    hi = float(os.environ.get("BATCH_SLEEP_MAX", "5"))
                    delay = pace.jitter(lo, hi)
                    if delay >= 0.5:  # a "sleeping 0s" line per reel is just log noise
                        say(f"   sleeping {delay:.0f}s")
                        time.sleep(delay)
                fetched += 1
                ts = now_iso()
                retry = db.fetch_failed_before(conn, fetch.parse_shortcode(url) or url)
                outcome, got = fetch_one(conn, url, page, ts)
                if got:
                    slots.acquire()   # backpressure: wait while the pool is full
                    pool.submit(work, url, *got, ts)
                # A reel that already failed failing again says nothing about
                # the session: some deleted reels come back unreadable every
                # time, and after a restart a run of them, all retries,
                # stopped two runs in a row as a "block" (2026-10-11, -12).
                # Such a retry neither counts toward a streak nor ends one;
                # any page that loads (a retry included) ends both.
                if not (retry and outcome != "ok"):
                    unknown = unknown + 1 if outcome == "unknown" else 0
                    failing = failing + 1 if outcome in ("unknown", "unavailable") else 0
                if unknown >= breaker.UNKNOWN_STREAK_TO_TRIP:
                    raise breaker.Blocked(
                        f"{unknown} reel pages in a row came back unreadable", "anon")
                if failing >= breaker.FAILED_STREAK_TO_TRIP:
                    raise breaker.Blocked(
                        f"{failing} new reels in a row failed to load", "anon")
    finally:
        # The browser is closed by now; let downloaded reels finish, even
        # when a block is on its way up.
        pool.shutdown(wait=True)
    return fetched, skipped

def pending_urls(conn, path: str) -> list[str]:
    """URLs in a batch file whose reel is not already ingested."""
    if not Path(path).exists():
        return []
    lines = Path(path).read_text().splitlines()
    urls = [u.strip() for u in lines if u.strip() and not u.strip().startswith("#")]
    out, seen = [], set()
    for u in urls:
        sc = fetch.parse_shortcode(u)
        if (u in seen or url_done(conn, u, sc) or (sc and db.post_exhausted(conn, sc))
                or too_old(u)):
            continue
        seen.add(u)
        out.append(u)
    return out


def cmd_batch(conn, path: str, force: bool) -> None:
    lines = Path(path).read_text().splitlines()
    urls = [u.strip() for u in lines if u.strip() and not u.strip().startswith("#")]
    # urls.txt is grouped by creator in grid order, so processing it top to
    # bottom downloads one creator's whole catalog newest-to-oldest, then the
    # next -- a crawler's order. Shuffle the fetches; the file itself keeps
    # its order (prune rewrites it from the original lines).
    random.shuffle(urls)
    try:
        fetched, skipped = fetch_urls(conn, urls, force)
        print(f"done: {fetched} processed, {skipped} skipped")
    except breaker.Blocked as e:
        until = breaker.trip(str(e))
        print(f"BLOCKED by Instagram ({e}) -- no run will start before "
              f"{until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE})", file=sys.stderr)
    prune_batch_file(conn, path)

def prune_batch_file(conn, path: str) -> None:
    """Drop lines whose reel is now `ok` from a URL file.

    Without this, a file fed by `ingest collect >> urls.txt` over many runs
    only ever grows, and every future `batch` has to re-check an ever-longer
    list of reels it already finished — all of it now permanently recorded
    in reels.db anyway, so the file doesn't need to remember it too. Comment
    lines are left alone as a readable history of what was collected when;
    only finished URL lines are dropped, so a still-failing reel survives
    for the next retry.
    """
    lines = Path(path).read_text().splitlines()
    kept, removed = [], 0
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            kept.append(line)
            continue
        sc = fetch.parse_shortcode(s)
        if url_done(conn, s, sc):
            removed += 1
            continue
        kept.append(line)
    if removed:
        Path(path).write_text("\n".join(kept) + "\n")
        print(f"removed {removed} finished urls from {path} "
              f"(kept: pending/failed reels + comment history)")


def prune_urls(conn, path: str, keep: int, dry_run: bool,
               pruned_path: str | None = None) -> tuple[int, int]:
    """Cap each creator's pending backlog at its `keep` newest reels.

    Blocks are appended per run, so a creator's later blocks hold newer
    reels; within a block the order is the grid's, newest first. So
    "newest" walks that creator's blocks last-to-first, top-to-bottom.
    Finished (`ok`) lines are dropped as prune_batch_file does; exhausted
    ones are kept as it keeps them; comment and blank lines survive.
    Dropped pending lines are appended to urls.pruned.txt under their block
    comment, so nothing is lost -- only demoted. Returns (kept, dropped).

    Catch-up is unaffected: a creator's newest reels are all either kept
    here or already in posts, so a scroll meets KNOWN_RUN_TO_STOP known
    reels before it reaches the dropped tail.
    """
    lines = Path(path).read_text().splitlines()
    # (line index, handle, block number) for every pending url line
    pending: list[tuple[int, str | None, int]] = []
    finished: set[int] = set()
    handle, block = None, 0
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#"):
            m = re.match(r"#\s*@(\S+)", s)
            if m:
                handle, block = m.group(1), block + 1
            continue
        if not s:
            continue
        sc = fetch.parse_shortcode(s)
        if url_done(conn, s, sc):
            finished.add(i)
        elif sc and db.post_exhausted(conn, sc):
            continue          # not pending, not dropped: left for the record
        else:
            pending.append((i, handle, block))

    keep_idx: set[int] = set()
    by_handle: dict[str | None, list[tuple[int, int]]] = {}
    for i, h, b in pending:
        by_handle.setdefault(h, []).append((b, i))
    for entries in by_handle.values():
        # later block first, then file order within the block
        entries.sort(key=lambda bi: (-bi[0], bi[1]))
        keep_idx.update(i for _, i in entries[:keep])
    drop_idx = {i for i, _, _ in pending} - keep_idx

    if dry_run:
        print(f"dry run: would keep {len(keep_idx)} pending urls, drop "
              f"{len(drop_idx)} (and {len(finished)} finished) from {path}")
        return len(keep_idx), len(drop_idx)

    out, dropped_lines, last_comment = [], [], None
    for i, line in enumerate(lines):
        if line.strip().startswith("#"):
            last_comment = line
        if i in finished or i in drop_idx:
            if i in drop_idx:
                if last_comment and (not dropped_lines or dropped_lines[-1] != last_comment):
                    dropped_lines.append(last_comment)
                    last_comment = None
                dropped_lines.append(line)
            continue
        out.append(line)
    Path(path).write_text("\n".join(out) + "\n")
    target = pruned_path or "urls.pruned.txt"
    if dropped_lines:
        with Path(target).open("a") as fh:
            fh.write("\n".join(dropped_lines) + "\n")
    print(f"kept {len(keep_idx)} pending urls (newest {keep} per creator), "
          f"dropped {len(drop_idx)} to {target}, removed {len(finished)} finished")
    return len(keep_idx), len(drop_idx)


def cmd_reextract(conn, post_id: int | None, failed_only: bool = False,
                  missing_only: bool = False, off_map: str | None = None,
                  use_batch: bool = False) -> None:
    """Re-run extraction over stored transcripts.

    With no flags this re-extracts EVERY post, which is the point when the
    prompt or model changes -- and thousands of API calls when it does not.
    --failed and --missing narrow it to the posts that actually need it,
    which is what you want after an outage or a lapsed credit balance.
    --off-map INDEX narrows it to the reels the site's built index does not
    show: recategorizing them with a newer model is how a reel misread as
    `other`, or read without its city, reaches the map. --batch sends the
    requests through the Batch API at half price.
    """
    # Only posts that made it through transcription have anything to extract.
    q = ("SELECT id, shortcode, caption, transcript, duration_seconds, language "
         "FROM posts WHERE status IN ('ok', 'extract_failed')")
    args = ()
    if post_id is not None:
        q += " AND id = ?"
        args = (post_id,)
    elif failed_only:
        q += " AND status = 'extract_failed'"
    elif missing_only:
        # Never extracted at all: status says ok, but nothing was ever
        # written for it. A run killed between the transcript commit and
        # the extraction call leaves posts here.
        q += " AND NOT EXISTS (SELECT 1 FROM extractions e WHERE e.post_id = posts.id)"
    rows = conn.execute(q + " ORDER BY id", args).fetchall()
    if off_map:
        shown = published_shortcodes(off_map)
        rows = [r for r in rows if r["shortcode"] not in shown]
    if not rows:
        print("nothing to re-extract")
        return
    if post_id is None and not (failed_only or missing_only or off_map):
        print(f"re-extracting ALL {len(rows)} posts — one API call each. "
              f"--failed or --missing if you only meant the broken ones.",
              file=sys.stderr)
    if use_batch:
        reextract_by_batch(conn, rows)
        return
    for row in rows:
        print(f"-> post {row['id']}")
        run_extraction(conn, row["id"], row["caption"], row["transcript"],
                       sample_for_extraction(row), language=row["language"])


def sample_for_extraction(row) -> list[bytes]:
    """The frames extraction reads: from the video, or from the archive --
    which keeps every second, enough to read on-screen text from -- once the
    video is gone. None at all for an audio-only download from before frames
    existed; extraction still works from the caption and transcript."""
    source = fetch.video_path(row["shortcode"]) or frames.archive_source(row["shortcode"])
    return fetch.sample_frames(source, row["duration_seconds"] or 0) if source else []


REEXTRACT_CHUNK = int(os.environ.get("REEXTRACT_CHUNK", "300"))


def reextract_by_batch(conn, rows) -> None:
    """Re-extract these posts through the Batch API, in chunks -- the same
    request and the same storing as extract_batch, but on its own batches
    rather than the shared extract_queue, which the long-running `ingest
    run` drains whole. A request that fails leaves the post's current
    extraction standing; rerun to retry."""
    tally = {}

    def count(k):
        tally[k] = tally.get(k, 0) + 1

    def request(row):
        return extract.request_params(row["caption"], row["transcript"],
                                      sample_for_extraction(row), language=row["language"])

    def chunks():
        ready = {}
        for i, (row, got) in enumerate(ordered_map(rows, request, FRAMES_PREP_WORKERS), 1):
            if i % 100 == 0 or i == len(rows):
                print(f"[{i}/{len(rows)}] prepared", flush=True)
            if isinstance(got, Exception):
                print(f"   post {row['id']}: {got}")
                count("failed")
                continue
            ready[f"p{row['id']}"] = (row, got)
            if len(ready) >= REEXTRACT_CHUNK:
                yield ready
                ready = {}
        if ready:
            yield ready

    def send(ready):
        reqs = [{"custom_id": cid, "params": params} for cid, (_, params) in ready.items()]
        for _, (row, _) in list(ready.items()):
            ready[f"p{row['id']}"] = (row, None)        # the frames are sent; let them go
        return batch.run(reqs, "extract", refs={cid: str(r["id"]) for cid, (r, _) in ready.items()})

    def store(ready, got):
        if isinstance(got, Exception):
            print(f"   extraction batch of {len(ready)} failed: {batch.why(got)}")
            got = {}
        for cid, (row, _) in ready.items():
            msg, err = got.get(cid, (None, "missing from the batch results"))
            try:
                if msg is None:
                    raise RuntimeError(err)
                data, raw = extract.finish(msg, row["caption"], row["transcript"])
            except Exception as e:
                print(f"   post {row['id']}: kept its extraction -- {e}")
                count("failed")
                continue
            db.insert_extraction(conn, row["id"], msg.model, data, raw, now_iso())
            conn.execute("UPDATE posts SET status = 'ok', error = NULL WHERE id = ?", (row["id"],))
            conn.commit()
            count(data.get("content_type") or "no type")

    print(f"re-extracting {len(rows)} posts through the Batch API with {extract.model_id()}")
    batch.overlapped(chunks(), send, store, limit=FRAMES_INFLIGHT)
    print("\n" + ", ".join(f"{n} {k}" for k, n in sorted(tally.items(), key=lambda x: -x[1])))


# Everything food-related except cooking at home and off-topic reels. These
# are what the map is built from; `--types all` exports the rest too.
DEFAULT_TYPES = ("restaurant_review", "fast_food", "grocery_find")


def _from_meta(col: str, key: str) -> str:
    """SQL for a v16 posts column, falling back to the raw_metadata key it is
    copied from: rows written before v16 hold it only there until `ingest
    slim-metadata` has run. COALESCE stops at the column, so after that no
    blob is parsed."""
    return (f"COALESCE(p.{col}, CASE WHEN json_valid(p.raw_metadata) "
            f"THEN json_extract(p.raw_metadata, '$.{key}') END)")


USERNAME = _from_meta("username", "channel")
FULL_NAME = _from_meta("full_name", "uploader")


def _handle(username: str | None, reviewer_handle: str | None) -> str:
    # posts.username is the @username (yt-dlp's 'channel'); reviewer_handle
    # falls back to the display name when a post has none
    return f"@{username}" if username else (reviewer_handle or "")


def cmd_export(conn) -> None:
    """Rows for the validation tracker's T1_Extraction tab.

    Tab-separated on purpose: pasting TSV into Google Sheets splits into
    columns automatically, so the workflow is `ingest export | pbcopy`,
    click the first empty '#' cell in T1_Extraction, paste.

    Emits only the prediction columns (#, Creator handle, Post URL, Signal
    used, Predicted place, Predicted city). The verification columns to the
    right stay untouched — hand-verifying those is the whole point of H5.
    One row per restaurant mention, so a round-up reel produces several
    rows sharing the same # (post id) — each still needs its own check.
    """
    # tracker vocabulary for its "Signal used" column; 'tag' (an IG location
    # tag) is theirs but nothing we extract maps to it
    signal = {"video": "screen", "caption": "caption", "audio": "audio", "none": ""}
    rows = conn.execute(
        f"""SELECT p.id, p.url, p.reviewer_handle, {USERNAME} AS username,
                  m.restaurant_name, m.city, m.name_source
           FROM posts p
           JOIN extractions e ON e.post_id = p.id
           JOIN mentions m ON m.extraction_id = e.id
           WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
           ORDER BY p.id, m.id""").fetchall()
    if not rows:
        print("nothing to export — ingest some reels first", file=sys.stderr)
        return
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    for r in rows:
        handle = _handle(r["username"], r["reviewer_handle"])
        out.writerow([r["id"], handle, r["url"],
                      signal.get(r["name_source"] or "none", ""),
                      r["restaurant_name"] or "", r["city"] or ""])
    print(f"{len(rows)} rows (# is the post id in reels.db — repeats for round-ups)",
          file=sys.stderr)


def cmd_export_roster(conn, roster_file: str | None, min_places: int) -> None:
    """The creators worth publishing: those with at least `min_places`
    geocoded places, as a roster file.

    This list and creators.txt answer different questions. creators.txt says
    "harvest this creator"; a site roster says "this creator has enough on
    the map to show". Publishing the first as the second put eight creators
    on the site with zero places and no logo, which its own self-test
    caught. A creator kept here after a handful of reels is not a smaller
    profile page, it is an empty one.

    Handles below the bar are emitted commented out rather than dropped, so
    the file still records that they are being harvested and will qualify
    on their own once enough of their reels are mapped.
    """
    counts = {}
    rows = conn.execute(
        f"""SELECT {USERNAME} AS username, p.reviewer_handle, pl.place_key
             FROM posts p
             JOIN extractions e ON e.post_id = p.id
                  AND e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
             JOIN mentions m ON m.extraction_id = e.id
             JOIN places pl ON pl.place_key = place_key(m.restaurant_name, m.city)
            WHERE pl.lat IS NOT NULL""").fetchall()
    for r in rows:
        h = _handle(r["username"], r["reviewer_handle"]).lstrip("@")
        if h:
            counts.setdefault(h, set()).add(r["place_key"])

    listed = read_handles([], str(Path(roster_file or "creators.txt")))
    keep = [h for h in listed if len(counts.get(h, ())) >= min_places]
    thin = [(h, len(counts.get(h, ()))) for h in listed
            if len(counts.get(h, ())) < min_places]

    print(f"# creators with at least {min_places} geocoded places, from "
          f"{roster_file or 'creators.txt'}")
    for h in keep:
        print(h)
    if thin:
        print(f"\n# below {min_places} places — still being harvested, will "
              f"qualify on their own")
        for h, n in sorted(thin, key=lambda x: -x[1]):
            print(f"# {h}  ({n})")
    print(f"{len(keep)} of {len(listed)} creators qualify", file=sys.stderr)


def cmd_export_names(conn, roster_file: str | None, everyone: bool) -> None:
    """Display names for creators, as the site's META entries.

    Limited to the roster by default. A reel's `channel` is whoever
    Instagram credits on the post, so collabs and tagged accounts drag in
    hundreds of restaurants, brands and news outlets that the site never
    indexes -- pasting those into META is noise, not coverage.

    The site keeps these in a hand-typed `const META = {...}` block and its
    build asserts that every indexed creator has one -- so adding creators
    to the pipeline breaks that build until someone types 49 names. Every
    post already records its creator's real display name (posts.full_name),
    so print the block instead of typing it.

    Falls back to the handle when Instagram gave no display name, which is
    better than a build failure and obvious enough to fix by hand.
    """
    wanted = None
    if not everyone:
        path = Path(roster_file or "creators.txt")
        if not path.exists():
            print(f"no {path} — pass --all to export every handle seen",
                  file=sys.stderr)
            return
        wanted = {h.lower() for h in read_handles([], str(path))}
    rows = conn.execute(
        f"""SELECT p.reviewer_handle AS handle, {USERNAME} AS username,
                   {FULL_NAME} AS full_name
             FROM posts p
            WHERE p.reviewer_handle IS NOT NULL AND p.reviewer_handle != ''
              AND p.raw_metadata IS NOT NULL
            GROUP BY p.reviewer_handle""").fetchall()
    seen = {}
    for r in rows:
        # Key on the @username: reviewer_handle sometimes holds the display
        # name itself (older rows fell back to it when there was no username).
        handle = r["username"] or r["handle"]
        if wanted is not None and handle.lower() not in wanted:
            continue
        name = (r["full_name"] or "").strip() or handle
        seen.setdefault(handle, name)
    for handle in sorted(seen):
        name = seen[handle]
        # Match the file's own quoting: single quotes unless the name has
        # one, double otherwise. A name with both is escaped.
        if "'" not in name:
            lit = f"'{name}'"
        elif '"' not in name:
            lit = f'"{name}"'
        else:
            lit = "'" + name.replace("'", "\\'") + "'"
        print(f"  '{handle}':{{ name:{lit} }},")
    if wanted is not None:
        gap = sorted(h for h in wanted if h not in {k.lower() for k in seen})
        if gap:
            print(f"{len(gap)} roster creators have no post metadata yet: "
                  f"{', '.join(gap[:8])}{' ...' if len(gap) > 8 else ''}",
                  file=sys.stderr)
    print(f"{len(seen)} creators", file=sys.stderr)


def cmd_export_json(conn, types: str | None = None) -> None:
    """Full structured dataset as JSON, one object per restaurant mention.
    Denormalized (reviewer/url/honesty inlined onto each mention) so it's a
    single self-contained file — paste or upload it to Claude and ask
    questions over it directly, no joins required on its end.

    Filters to DEFAULT_TYPES unless --types says otherwise ('all' for no
    filter). Posts extracted before content_type existed hold NULL and can't
    match any filter, so they're excluded and counted in a warning — that
    silence would otherwise read as "no such content" rather than "not
    classified yet".
    """
    where, args = "", ()
    wanted = DEFAULT_TYPES if types is None else tuple(
        t.strip() for t in types.split(",") if t.strip())
    if types != "all" and wanted:
        where = f" AND e.content_type IN ({','.join('?' * len(wanted))})"
        args = tuple(wanted)
    rows = conn.execute(
        f"""SELECT p.id AS post_id, p.url, p.reviewer_handle, {USERNAME} AS username,
                  p.upload_date, e.honesty_score, e.sponsorship_disclosed,
                  e.content_type, m.id AS mention_id,
                  m.restaurant_name, m.location_text, m.city, m.dishes,
                  m.overall_verdict, m.rating_if_stated, m.notable_quote,
                  m.location_source, m.name_source, m.recommendation,
                  m.total_price_if_stated, m.mention_type, m.rank, m.confidence,
                  m.restaurant_name_native, m.cuisine, m.notable_quote_en,
                  m.overall_verdict_en, p.language,
                  pf.hero_t, pf.hero_conf, pf.venue_t, pf.venue_conf,
                  p.shortcode
           FROM posts p
           JOIN extractions e ON e.post_id = p.id
           JOIN mentions m ON m.extraction_id = e.id
           LEFT JOIN post_frames pf ON pf.post_id = p.id
           WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
           {where}
           ORDER BY p.id, m.id""", args).fetchall()

    # Keyed on the URL's code, like the published index, the checker and the
    # hero/venue paths: a post reached by an alias URL is stored under a
    # different shortcode than the one its embed was checked under.
    embed_states = {r["shortcode"]: r["state"]
                    for r in conn.execute("SELECT shortcode, state FROM embeds")}

    def mention_items(mention_id):
        return [{"item": i["item"], "item_type": i["item_type"],
                 "stance": i["stance"], "verbatim_quote": i["verbatim_quote"],
                 # the language layer: a canonical English name to match
                 # dishes on across languages, and the quote in English
                 # (null when it already is)
                 "item_en": i["item_en"], "verbatim_quote_en": i["verbatim_quote_en"],
                 "evidence": json.loads(i["evidence"] or "[]"),
                 "price_if_stated": i["price_if_stated"],
                 "named": bool(i["named"]), "actionable": bool(i["actionable"]),
                 "condition": i["condition"],
                 # the frame `ingest frames` picked for this dish, and how
                 # sure it was. The site republishes at its own threshold, so
                 # the confidence travels with the key rather than being
                 # applied here.
                 "frame": i["frame"], "frame_conf": i["frame_conf"]}
                for i in conn.execute(
                    "SELECT i.*, df.path AS frame, df.confidence AS frame_conf "
                    "  FROM items i LEFT JOIN dish_frames df ON df.item_id = i.id "
                    " WHERE i.mention_id = ? ORDER BY i.id",
                    (mention_id,))]

    out = [{
        "post_id": r["post_id"],
        "reviewer": _handle(r["username"], r["reviewer_handle"]),
        "url": r["url"],
        "upload_date": r["upload_date"],
        "content_type": r["content_type"],
        "restaurant_name": r["restaurant_name"],
        "restaurant_name_native": r["restaurant_name_native"],
        "cuisine": r["cuisine"],
        "language": r["language"],
        "location_text": r["location_text"],
        "city": r["city"],
        "location_source": r["location_source"],
        "name_source": r["name_source"],
        "mention_type": r["mention_type"],
        "rank": r["rank"],
        "recommendation": r["recommendation"],
        "rating_if_stated": r["rating_if_stated"],
        "overall_verdict": r["overall_verdict"],
        "overall_verdict_en": r["overall_verdict_en"],
        "notable_quote": r["notable_quote"],
        "notable_quote_en": r["notable_quote_en"],
        "total_price_if_stated": r["total_price_if_stated"],
        "dishes": json.loads(r["dishes"] or "[]"),
        "items": mention_items(r["mention_id"]),
        "honesty_score": r["honesty_score"],
        "sponsorship_disclosed": bool(r["sponsorship_disclosed"]),
        "confidence": r["confidence"],
        # per-reel frames: extracted now because the videos are going away,
        # rendered by a later milestone.
        "hero": (f'{fetch.parse_shortcode(r["url"]) or ""}/hero.jpg'
                 if r["hero_t"] is not None else None),
        "hero_conf": r["hero_conf"],
        "venue": (f'{fetch.parse_shortcode(r["url"]) or ""}/venue.jpg'
                  if r["venue_t"] is not None else None),
        "venue_conf": r["venue_conf"],
        # whether Instagram's embed of the reel carries its video
        # (ingest/embeds.py); null until it has been checked
        "embed": embed_states.get(fetch.parse_shortcode(r["url"]) or r["shortcode"]),
    } for r in rows]
    json.dump(out, sys.stdout, indent=2)
    print(file=sys.stdout)  # trailing newline, harmless in JSON, tidy in a file
    label = "all types" if not where else ", ".join(wanted)
    print(f"{len(out)} restaurant mentions ({label})", file=sys.stderr)
    if where:
        unclassified = conn.execute(
            """SELECT COUNT(*) FROM posts p JOIN extractions e ON e.post_id = p.id
               WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
                 AND e.content_type IS NULL""").fetchone()[0]
        if unclassified:
            print(f"note: {unclassified} posts have no content_type yet "
                  "(extracted before it existed) and were excluded — run "
                  "`ingest reextract` to classify them", file=sys.stderr)


def cmd_export_verdicts(conn) -> None:
    """Rows for the validation tracker's T1b_Verdicts tab: one row per
    dedicated (single-restaurant) mention. T1b_Verdicts checks the pipeline
    against what a human sees watching the video — dish-level invention,
    stance accuracy, verbatim quotes — none of which the pipeline can grade
    on itself. Only the columns it can honestly know get filled: #, Post
    URL, Creator, Items extracted (its own dish count, for reference while
    you watch). Everything else needs a human watch.
    """
    rows = conn.execute(
        f"""SELECT p.id, p.url, p.reviewer_handle, {USERNAME} AS username, m.dishes
           FROM posts p
           JOIN extractions e ON e.post_id = p.id
           JOIN mentions m ON m.extraction_id = e.id
           WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
             AND m.mention_type = 'dedicated'
           ORDER BY p.id""").fetchall()
    if not rows:
        print("nothing to export — ingest some reels first", file=sys.stderr)
        return
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    for r in rows:
        handle = _handle(r["username"], r["reviewer_handle"])
        n_dishes = len(json.loads(r["dishes"] or "[]"))
        out.writerow([r["id"], r["url"], handle, n_dishes])
    print(f"{len(rows)} rows for T1b_Verdicts (# is the post id; only # / Post URL / "
          f"Creator / Items extracted are filled — the rest needs a human watch)",
          file=sys.stderr)


def cmd_export_lists(conn) -> None:
    """Rows for the validation tracker's T1c_Lists tab: one row per
    round-up post. T1c_Lists checks whether the pipeline got every place in
    a round-up, in the right order — ground truth needs a human watch, same
    as T1b_Verdicts. Only #, Post URL, Creator, and Places extracted (its
    own count of roundup mentions for that post) get filled.
    """
    rows = conn.execute(
        f"""SELECT p.id, p.url, p.reviewer_handle, {USERNAME} AS username,
                  COUNT(m.id) AS n_places
           FROM posts p
           JOIN extractions e ON e.post_id = p.id
           JOIN mentions m ON m.extraction_id = e.id
           WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
             AND m.mention_type = 'roundup'
           GROUP BY p.id
           ORDER BY p.id""").fetchall()
    if not rows:
        print("nothing to export — no round-up reels ingested yet", file=sys.stderr)
        return
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    for r in rows:
        handle = _handle(r["username"], r["reviewer_handle"])
        out.writerow([r["id"], r["url"], handle, r["n_places"]])
    print(f"{len(rows)} rows for T1c_Lists (# is the post id; only # / Post URL / "
          f"Creator / Places extracted are filled — the rest needs a human watch)",
          file=sys.stderr)


def cmd_add(conn, handles: list[str], push: bool) -> None:
    """Add creators to creators.txt and share them with the other machine.

    The scheduled run does a `git pull` first, so committing and pushing is
    how a handle reaches the machine that actually does the collecting —
    which means adding a creator never requires logging into that machine.
    """
    path = Path("creators.txt")
    existing_lines = path.read_text().splitlines() if path.exists() else []
    existing = {h.strip().lstrip("@").lower() for h in existing_lines
                if h.strip() and not h.strip().startswith("#")}

    added, skipped = [], []
    for raw in handles:
        h = raw.strip().lstrip("@")
        if not h:
            continue
        (skipped if h.lower() in existing else added).append(h)
        existing.add(h.lower())

    for h in skipped:
        state = db.creator_state(conn, h)
        seen = f", {state['total_found']} reels already" if state else ""
        print(f"already listed: @{h}{seen}", file=sys.stderr)
    if not added:
        return

    with path.open("a") as f:
        for h in added:
            f.write(h + "\n")
    for h in added:
        never = db.creator_state(conn, h) is None
        print(f"added @{h}" + (f" (first run will take the newest "
                               f"{collect.FIRST_RUN_LIMIT} reels)"
                               if never else " (already have some of their reels)"))

    if not push:
        return
    # Non-fatal: the handle is in creators.txt either way, it just has not
    # reached the other machine yet.
    msg = "add " + ", ".join(added)
    for cmd in (["git", "add", "creators.txt"],
                ["git", "commit", "-q", "-m", msg],
                ["git", "push", "-q"]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            print(f"git step failed ({' '.join(cmd)}): "
                  f"{(r.stderr or r.stdout).strip()[:200]}\n"
                  "creators.txt is updated locally — commit and push by hand "
                  "so the collecting machine sees it.", file=sys.stderr)
            return
    print(f"pushed — the next scheduled run will pick up {len(added)} new creator(s)")


def cmd_place_dupes(site: str, limit: int | None, dry_run: bool) -> None:
    """Look-alike places in one city, judged once by Claude, decisions into
    the site's place_merges.tsv (see ingest/dupes.py). Each request's
    verdicts are written as they land, so a killed run keeps them."""
    from . import dupes
    root = Path(site).expanduser()
    canon_mod = dupes.load_canon(root)
    path = dupes.merges_path(root)
    places = json.loads((root / "src" / "places.json").read_text())
    places = places["places"] if isinstance(places, dict) else places
    todo = dupes.candidates(places, canon_mod, dupes.decided(path))
    print(f"place-dupes: {len(todo)} undecided look-alike pairs"
          + (f", judging the first {limit}" if limit is not None and limit < len(todo) else ""))
    todo = todo[:limit] if limit is not None else todo
    if dry_run:
        for c in todo:
            print(f"  {c['rule']:6} {c['city']}: {c['pa']['name']} / {c['pb']['name']}")
        return
    same = diff = failed = 0
    for i in range(0, len(todo), dupes.PER_CALL):
        chunk = todo[i:i + dupes.PER_CALL]
        try:
            verdicts = dupes.judge(chunk)
            failed = 0
        except Exception as e:                 # one bad request skips its chunk, not the run
            print(f"place-dupes: a request failed ({e}); its pairs stay undecided")
            failed += 1
            if failed == 2:                    # twice running is the key or the API, not the pairs
                print("place-dupes: stopping")
                break
            continue
        dupes.append(path, [dupes.row(chunk[v["i"]], v) for v in verdicts])
        for v in verdicts:
            c = chunk[v["i"]]
            same += v["same"]; diff += not v["same"]
            if v["same"]:
                print(f"  same: {c['city']}: {c['pa']['name']} / {c['pb']['name']}")
    print(f"place-dupes: {same} merged, {diff} kept apart -> {path}")


def cmd_discover(conn, city: str, angles: list[str]) -> None:
    """Stage 1+2 of creator discovery for one metro. No Instagram traffic.

    Reruns are additive: a candidate found again gains a source and keeps
    its status; only never-prefiltered rows are prefiltered.
    """
    name = discover.city_name(city)
    for angle in angles:
        if angle not in discover.ANGLES:
            raise SystemExit(f"unknown angle {angle!r} -- one of: "
                             f"{', '.join(discover.ANGLES)}")
    for angle in angles:
        print(f"[{city}] searching: {angle}", file=sys.stderr)
        findings = discover.parse(discover.search(city, angle))
        ts = now_iso()
        for f in findings:
            db.upsert_candidate(conn, f["handle"], city, {**f, "angle": angle}, ts)
        conn.commit()
        print(f"[{city}] {angle}: {len(findings)} findings, "
              f"{len({f['handle'] for f in findings})} handles", file=sys.stderr)

    rows = [dict(r) for r in db.candidates(conn, city, "found") if r["prefilter"] is None]
    print(f"[{city}] prefiltering {len(rows)} candidates", file=sys.stderr)
    for v in discover.prefilter(rows, name):
        ok = discover.passes(v)
        db.set_candidate(conn, v["handle"], city,
                         status="found" if ok else "dropped",
                         reason=None if ok else v["reason"],
                         prefilter=json.dumps(v), updated_at=now_iso())
    conn.commit()
    kept = len(db.candidates(conn, city, "found"))
    dropped = len(db.candidates(conn, city, "dropped"))
    print(f"[{city}] {kept} candidates pass prefilter ({dropped} dropped) "
          f"-> next: ingest profiles {city}")


def cmd_profiles(conn, city: str, browser: str | None, limit: int | None,
                 retry: bool) -> None:
    """Stage 3 of creator discovery: profile page + avatar per candidate.

    Best-endorsed first, so a sitting that ends early has fetched the ones
    most likely to be kept. Resumable: only `found` rows (plus fetch_failed
    with --retry) are visited.
    """
    discover.city_name(city)
    statuses = ("found", "fetch_failed") if retry else ("found",)
    handles = [r["handle"] for r in db.candidates(conn, city, *statuses)]
    if limit:
        handles = handles[:limit]
    if not handles:
        print(f"[{city}] nothing to fetch -> next: ingest score {city}")
        return
    print(f"[{city}] fetching {len(handles)} profiles", file=sys.stderr)

    def done(handle, profile, avatar, error):
        if error:
            db.set_candidate(conn, handle, city, status="fetch_failed",
                             reason=error, updated_at=now_iso())
        else:
            db.set_candidate(conn, handle, city, status="fetched", reason=None,
                             profile=json.dumps(profile, ensure_ascii=False),
                             avatar_path=str(avatar) if avatar else None,
                             followers=profile.get("followers"), updated_at=now_iso())
        conn.commit()

    until = breaker.blocked_until()
    if until:
        print(f"blocked until {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}) -- "
              "not starting", file=sys.stderr)
        return
    try:
        profiles.fetch_all(handles, browser, done)
    except collect.NotLoggedIn as e:
        print(f"stopping: {e}", file=sys.stderr)
    except breaker.Blocked as e:
        until = breaker.trip(str(e))
        print(f"BLOCKED by Instagram ({e}). Stopping; no run will start before "
              f"{until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}).", file=sys.stderr)
    left = len(db.candidates(conn, city, "found"))
    print(f"[{city}] {len(db.candidates(conn, city, 'fetched'))} fetched, "
          f"{left} still to fetch" + ("" if left else f" -> next: ingest score {city}"))


def cmd_score(conn, city: str) -> None:
    """Stage 4+5 of creator discovery: score every fetched profile, apply the
    hard filters, rank, write the review sheet. Scores only what has not
    been scored; to rescore, set the rows back to 'fetched'."""
    name = discover.city_name(city)
    rows = db.candidates(conn, city, "fetched")
    print(f"[{city}] scoring {len(rows)} profiles", file=sys.stderr)
    # Through the Batch API by default (half price; a round already takes
    # days, an hour more is nothing). SCORE_BATCH=0 scores one by one, now.
    verdicts = {}
    if rows and os.environ.get("SCORE_BATCH", "1") != "0":
        reqs = [{"custom_id": f"c{i}", "params": score.score_params(json.loads(r["profile"]), name)}
                for i, r in enumerate(rows)]
        got = batch.run(reqs, "score", refs={f"c{i}": city for i in range(len(rows))},
                        log=lambda m: print(f"[{city}] {m}", file=sys.stderr))
        for i, r in enumerate(rows):
            msg, err = got.get(f"c{i}", (None, "missing from the batch results"))
            if msg is not None and msg.stop_reason == "end_turn":
                verdicts[r["handle"]] = score.parse_reply(msg.content)
            else:
                verdicts[r["handle"]] = RuntimeError(err or f"stop_reason {msg.stop_reason}")
    for r in rows:
        profile = json.loads(r["profile"])
        try:
            verdict = verdicts.get(r["handle"]) or score.score_profile(profile, name)
            if isinstance(verdict, Exception):
                raise verdict
        except Exception as e:
            print(f"@{r['handle']}: score failed -- {e}", file=sys.stderr)
            continue
        s = score.summarize(profile, verdict)
        why = score.reject_reason(s, r["followers"])
        db.set_candidate(conn, r["handle"], city,
                         status="rejected" if why else "ranked", reason=why,
                         scores=json.dumps(s),
                         disclosure_rate=s["disclosure_rate"], updated_at=now_iso())
        conn.commit()
        print(f"@{r['handle']}: {why or 'ranked'} "
              f"(hosted {s['hosted']}, disclosed {s['disclosed']})", file=sys.stderr)
    ranked = [dict(r) for r in db.candidates(conn, city, "ranked", "kept")]
    rejected = [dict(r) for r in db.candidates(conn, city, "rejected")]
    out = Path(f"review-{city}.html")
    out.write_text(sheet.render(city, name, ranked, rejected))
    print(f"[{city}] {len(ranked)} ranked, {len(rejected)} rejected -> open {out}, "
          f"tick keepers, then run the `ingest keep` command it composes")


def fill_site_logos(conn, roster: Path, logos: Path,
                    avatars: Path = Path("media/avatars")) -> tuple[list[str], list[str]]:
    """Give each site creator without a logo their profile photo.

    The site will not render a creator without src/logos/<handle>.*, and
    site-publish.sh holds such a creator back rather than fail the build --
    which, for a batch of newly discovered creators, would keep every one of
    them off the site until someone added files by hand. Discovery already
    saved each one's avatar (media/avatars/<handle>.jpg, or the creators
    row's avatar_path). A logo already there, hand-made or not, is never
    replaced. Returns (handles given a logo, handles still without one).
    """
    copied, missing = [], []
    for line in roster.read_text().splitlines():
        h = line.strip().split()[0] if line.strip() else ""
        if not h or h.startswith("#"):
            continue
        if any(logos.glob(f"{h}.*")):
            continue
        row = conn.execute("SELECT avatar_path FROM creators WHERE handle = ?", (h,)).fetchone()
        src = next((q for q in ([Path(row[0])] if row and row[0] else []) + [avatars / f"{h}.jpg"]
                    if q.exists()), None)
        if src:
            shutil.copyfile(src, logos / f"{h}.jpg")
            copied.append(h)
        else:
            missing.append(h)
    return copied, missing


def fetch_avatars(handles: list[str], dest: Path = Path("media/avatars"),
                  force: bool = False) -> dict[str, str]:
    """Save each handle's public profile photo to media/avatars/<h>.jpg,
    from its profile page in the logged-out browser -- the account is not
    involved. For creators who never went through discovery, which is where
    avatars otherwise come from. Returns {handle: saved|exists|none|...}."""
    dest.mkdir(parents=True, exist_ok=True)
    out = {h: "exists" for h in handles if not force and (dest / f"{h}.jpg").exists()}
    todo = [h for h in handles if h not in out]
    if not todo:
        return out
    try:
        with reelpage.anon_page() as page:
            for i, h in enumerate(todo):
                if i:
                    time.sleep(pace.jitter(5, 12))
                try:
                    data = reelpage.fetch_avatar(page, h)
                except breaker.Blocked as e:
                    breaker.trip(str(e))
                    out[h] = f"blocked ({e})"
                    break
                if data:
                    (dest / f"{h}.jpg").write_bytes(data)
                out[h] = "saved" if data else "none (no such profile, or no photo)"
    except Exception as e:  # the browser itself (e.g. its profile in use)
        for h in todo:
            out.setdefault(h, f"error ({str(e).splitlines()[0][:80]})")
    return out


def top_ranked(conn, city: str, n: int) -> list[str]:
    """The n best 'ranked' candidates for a metro, in the review sheet's
    order (score.rank_key: endorsements, then disclosure rate, then
    followers). Fewer if fewer cleared the filters -- never padded."""
    from . import score
    rows = [dict(r) for r in db.candidates(conn, city, "ranked")]
    rows.sort(key=score.rank_key, reverse=True)
    return [r["handle"] for r in rows[:n]]


def cmd_keep(conn, city: str, handles: list[str], push: bool) -> None:
    """The review sheet's output: mark candidates kept, give them a creators
    row with city and avatar, and add them to creators.txt under a # <city>
    line. Only ranked (or already kept) candidates are accepted -- keeping a
    rejected one is done by hand, on purpose, with `sqlite3`."""
    discover.city_name(city)
    handles = [h.strip().lstrip("@").lower() for h in handles if h.strip()]
    ok = {r["handle"]: r for r in db.candidates(conn, city, "ranked", "kept")}
    unknown = [h for h in handles if h not in ok]
    if unknown:
        raise SystemExit(f"not ranked for {city}: {', '.join(unknown)}")
    path = Path("creators.txt")
    listed = {l.strip().lstrip("@").lower() for l in path.read_text().splitlines()
              if l.strip() and not l.strip().startswith("#")} if path.exists() else set()
    if any(h not in listed for h in handles):
        with path.open("a") as f:
            f.write(f"# {city}\n")
    # Before the creators rows exist: cmd_add reads them to say whether a
    # handle is brand new or already harvested.
    cmd_add(conn, handles, push)

    ts = now_iso()
    for h in handles:
        db.set_candidate(conn, h, city, status="kept", updated_at=ts)
        db.mark_creator_kept(conn, h, city, ok[h]["avatar_path"], ts)
    conn.commit()
    print(f"[{city}] {len(handles)} kept; {sum(1 for h in handles if not ok[h]['avatar_path'])} "
          "without an avatar")


def build_plan(conn, handles: list[str], limit: int | None,
               force_limit: bool = False) -> tuple[list[tuple], set]:
    """(handle, how-many-to-scroll) per creator, plus the never-harvested set.

    Depth is decided per creator, not globally: a handle we have never
    harvested gets the newest FIRST_RUN_LIMIT reels, one we have seen before
    is scrolled only until it reaches reels already in the database (see
    KNOWN_RUN_TO_STOP). An explicit --limit overrides both.
    """
    plan, fresh = [], set()
    for h in handles:
        if force_limit:
            # a deep pass treats every creator as unharvested
            plan.append((h, limit or collect.FIRST_RUN_LIMIT))
        elif limit is not None:
            plan.append((h, limit))          # explicit override wins
        elif db.creator_state(conn, h) is None:
            plan.append((h, collect.FIRST_RUN_LIMIT))
            fresh.add(h)
        else:
            # Bounded, not unbounded: catch-up is expected to end the
            # scroll well before this, but it depends on this creator's
            # collected reels having actually made it into `posts` (i.e. a
            # prior batch run reached them). If an earlier run collected
            # URLs for a creator but was interrupted before fetching them
            # (this happened: a cookie-permission failure killed a run
            # mid-batch), nothing looks "known" and catch-up never fires --
            # without a ceiling here that scrolls an entire catalog with no
            # limit at all. FIRST_RUN_LIMIT as a safety net costs nothing in
            # the normal case, where catch-up ends things almost immediately.
            plan.append((h, collect.FIRST_RUN_LIMIT))
    return plan, fresh


# How often `ingest run` revisits a creator: once about one new reel is
# expected (posting rate x days since the last visit), but never twice in a
# day and never less than every two weeks -- a dormant creator can start
# again. Re-scrolling the whole roster daily meant 58% of profile visits
# found nothing new (measured 2026-10-15), all on the logged-in account,
# the one identity we cannot replace. The rate is read over the last
# REVISIT_WINDOW_DAYS. REVISIT_MAX_DAYS=1 brings back the daily re-scroll.
REVISIT_MIN_DAYS, REVISIT_MAX_DAYS, REVISIT_WINDOW_DAYS = 1, 14, 60


def revisit_bounds() -> tuple[float, float, float]:
    """(min days, max days, rate window), read when called: .env is loaded
    in main(), after this module is imported."""
    env = lambda k, d: float(os.environ.get(k, d))
    return (env("REVISIT_MIN_DAYS", REVISIT_MIN_DAYS),
            env("REVISIT_MAX_DAYS", REVISIT_MAX_DAYS),
            env("REVISIT_WINDOW_DAYS", REVISIT_WINDOW_DAYS))


def posting_rate(dates: list[str], until: date, window: float) -> float:
    """Reels a day over the `window` days up to `until`, the last visit --
    all we know of, so a creator not seen for ten days is not diluted by
    ten unseen ones. `dates` are YYYY-MM-DD, oldest first.

    A creator first harvested inside the window is covered only as far back
    as that pass reached (FIRST_RUN_LIMIT reels), so the span starts at
    their oldest reel instead: otherwise 50 reels in 25 days reads as 50/60.
    """
    start = until - timedelta(days=window)
    if dates and dates[0] > start.isoformat():
        start = date.fromisoformat(dates[0])
    n = len(dates) - bisect.bisect_left(dates, start.isoformat())
    return n / max((until - start).days, 1)


def revisit_why(rate: float, elapsed: int, lo: float, hi: float) -> str | None:
    """Why a creator seen `elapsed` days ago is due again, or None if not."""
    if elapsed >= hi:
        return "ceiling"
    if elapsed >= lo and rate * elapsed >= 1:
        return "expected"
    return None


def due_creators(conn, handles: list[str], today: date | None = None) -> dict[str, str]:
    """The handles worth visiting on `today` (default: today), in roster
    order, each mapped to why: "new" (never harvested), "expected" (about
    one new reel by now) or "ceiling" (REVISIT_MAX_DAYS since the last
    visit). Days are counted in calendar days, local time: the plan is drawn
    once each morning, so yesterday afternoon's visit is one day ago."""
    today = today or date.today()
    lo, hi, window = revisit_bounds()
    uploads = db.upload_dates(conn)
    due = {}
    for h in handles:
        row = db.creator_state(conn, h)
        # a row with no last_run_at is a kept candidate never scrolled
        if row is None or not row["last_run_at"]:
            due[h] = "new"
            continue
        last = datetime.fromisoformat(row["last_run_at"]).astimezone().date()
        why = revisit_why(posting_rate(uploads.get(h, []), last, window),
                          (today - last).days, lo, hi)
        if why:
            due[h] = why
    return due


def daily_plan(conn, handles: list[str], today: date | None = None) -> list[tuple]:
    """One day's (handle, limit) plan for `ingest run`: the due creators
    only, shuffled."""
    plan, _ = build_plan(conn, list(due_creators(conn, handles, today)), None)
    random.shuffle(plan)
    return plan


def read_handles(handles: list[str], from_file: str | None) -> list[str]:
    if from_file:
        lines = Path(from_file).read_text().splitlines()
        handles = handles + [h.strip() for h in lines
                             if h.strip() and not h.strip().startswith("#")]
    return [h.lstrip("@") for h in handles]


def known_for_catchup(conn, urls_path: str | None = "urls.txt") -> frozenset:
    """Shortcodes the scroll should treat as already seen.

    Not just reels in `posts`. A URL sitting in urls.txt waiting to be
    fetched is equally known -- we do not need to find it again. Keying
    catch-up on `posts` alone means a big collection run that outpaces
    fetching makes every creator look untouched, so every pass re-scrolls
    the whole catalog and starves the fetching that would have fixed it.
    Seen this twice now: once as a profile climbing past 675 urls, once as
    a fetch rate of 5/hour against a 14k backlog.
    """
    known = set(db.known_shortcodes(conn))
    if urls_path and Path(urls_path).exists():
        for line in Path(urls_path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            sc = fetch.parse_shortcode(line)
            if sc:
                known.add(sc)
    return frozenset(known)


def cmd_collect(conn, handles: list[str], from_file: str | None,
                limit: int | None, browser: str | None, deep: bool = False) -> None:
    """Print reel URLs for each creator, with a # comment naming each one.

    How deep to scroll is decided per creator, not globally: a handle we have
    never harvested gets the newest FIRST_RUN_LIMIT reels, while one we have
    seen before is scrolled only until it reaches reels already in the
    database (see KNOWN_RUN_TO_STOP). An explicit --limit overrides both.

    `batch` skips #-comment lines, so the annotated output can be appended
    straight to urls.txt and stays readable months later.
    """
    handles = read_handles(handles, from_file)
    if not handles:
        print("no creators given — pass handles or --from a file", file=sys.stderr)
        return

    plan, fresh = build_plan(conn, handles, limit, force_limit=deep)
    # Walk the roster in a different order every night. Visiting 40 profiles
    # in the same sequence at the same hour is a signature on its own, and a
    # run cut short then always stops on the same tail of the list -- this
    # spreads that loss around instead.
    random.shuffle(plan)
    # Catch-up stops the scroll once it meets reels already ingested, which is
    # what makes a nightly pass cheap -- and exactly what prevents reaching
    # further back than the last pass did. --deep hides those, so the scroll
    # runs to the limit. Re-collected URLs cost nothing: batch skips any reel
    # already fetched.
    known = frozenset() if deep else known_for_catchup(conn)
    if deep:
        print("deep: ignoring the catch-up watermark, scrolling to the limit",
              file=sys.stderr)
    for h, lim in plan:
        kind = ("first run" if h in fresh else
                "explicit limit" if limit is not None else "incremental")
        print(f"@{h}: {kind}" + (f", newest {lim}" if lim else ""), file=sys.stderr)

    def flush(handle, urls, watermark):
        # Fires after each creator finishes, not once at the end of the
        # whole run — a multi-creator pass can take a long time, and without
        # this, killing it (or a crash) mid-run loses every creator's
        # results, not just the one in progress. Hit this for real once.
        ts = now_iso()
        if urls:
            print(f"# @{handle} — {len(urls)} reels collected {ts[:10]}")
            for url in urls:
                print(url)
            sys.stdout.flush()
        db.record_creator_run(conn, handle, watermark, len(urls), ts)

    results, watermarks, errors = collect.collect(plan, browser, known, on_done=flush)

    total = sum(len(u) for u in results.values())
    print(f"\n{total} new urls from {len(results)} creators", file=sys.stderr)
    for handle, err in errors.items():
        print(f"  failed: @{handle} — {err}", file=sys.stderr)


# Reels that already failed, per chunk: they are mostly gone for good, and
# after a restart they sit at the top of the newest-first backlog -- 35 of the
# first 40 drawn on 2026-10-12. More than this only once nothing new is left.
RETRIES_PER_CHUNK = 2


def next_chunk(pool: list[str], just_found: list[str], n: int,
               retries: set[str] = frozenset()) -> list[str]:
    """Up to `n` urls to fetch next, biased toward the bout's own discoveries.

    Watching a profile and then watching some of its reels is what a person
    actually does; drawing purely at random from the whole pool would erase
    that correlation, which is a real pattern rather than a suspicious one.
    So: up to half from what this bout just turned up, the rest from the
    backlog. Never returns a duplicate, so the caller can drain `pool` by
    membership.

    The backlog half is roughly newest first: drawn at random from the
    newest slice of the pool (by the media id each shortcode encodes), not
    from all of it -- fresh reels matter more than a catalog's old ones, and
    the randomness inside the slice keeps it from being a strict, crawler-
    like sequence.

    `retries` (urls that already failed) are held to RETRIES_PER_CHUNK, and
    fill the chunk only when the rest of the pool cannot.
    """
    fresh = [u for u in dict.fromkeys(just_found) if u in set(pool)]
    chunk = random.sample(fresh, min(len(fresh), n // 2))
    taken = set(chunk)
    again = [u for u in dict.fromkeys(pool) if u in retries and u not in taken]
    r = min(len(again), RETRIES_PER_CHUNK, n - len(chunk))
    rest = [u for u in dict.fromkeys(pool) if u not in taken and u not in retries]
    k = min(n - len(chunk) - r, len(rest))
    rest.sort(key=lambda u: fetch.media_pk(fetch.parse_shortcode(u)), reverse=True)
    chunk += random.sample(rest[:max(4 * k, 40)], k)
    chunk += random.sample(again, min(len(again), n - len(chunk)))
    random.shuffle(chunk)
    return chunk


def cmd_run(conn, from_file: str, path: str, browser: str | None, published: str | None = None) -> None:
    """Collect and fetch in alternating bouts rather than two long phases.

    `collect` then `batch` produces an unmistakable shape: forty profile
    scrolls back to back, then hours of nothing but downloads. No amount of
    jitter inside a phase hides the boundary between the phases. A bout is
    a couple of profiles followed by a handful of their reels, each browser
    opened and closed around it -- roughly what one person does in one
    sitting, repeated.

    Two browsers, two jobs: the logged-in profile scrolls grids, the
    anonymous one views reels (see reelpage). Both are bounded only by the
    working-day windows below -- sittings, breaks, and bedtime.

    Everything durable already survives interruption (URLs are appended and
    the watermark recorded per creator, posts commit per reel), so a killed
    run still loses only whatever bout was in flight.

    After each bout's reels it checks a few published reels' embed pages
    (ingest/embeds.py), within EMBEDS_PER_DAY.
    """
    until = breaker.blocked_until()
    if until:
        print(f"blocked until {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}) -- "
              "not starting", file=sys.stderr)
        return

    BOUT_CREATORS = (2, 4)     # profiles scrolled per bout
    BOUT_FETCHES = (6, 10)     # reels viewed per bout
    BOUT_PAUSE = (30.0, 90.0)  # between bouts: the app gets closed for a bit
    # Bouts alone still describe someone who never puts the phone down. Every
    # couple of hours, stop for about one -- overridable because how hard to
    # pace this is a judgement call that changes with how the account is
    # faring, not a constant.
    SESSION = (float(os.environ.get("SESSION_HOURS_MIN", "3.5")),
               float(os.environ.get("SESSION_HOURS_MAX", "5.0")))
    BREAK = (float(os.environ.get("BREAK_MIN_MINUTES", "45")),
             float(os.environ.get("BREAK_MAX_MINUTES", "75")))

    handles = read_handles([], from_file)
    if not handles:
        print(f"no creators in {from_file}", file=sys.stderr)
        return

    # only the creators likely to have posted since we last looked
    plan = daily_plan(conn, handles)
    known = known_for_catchup(conn, path)
    # The reels whose embed pages the bouts check, refreshed each morning.
    pub = load_published(published) if published else frozenset()

    # Anything collected on an earlier run but never fetched. Shuffled for
    # the same reason batch shuffles: the file is grouped by creator.
    pool = pending_urls(conn, path)
    random.shuffle(pool)
    retries = {u for u in pool if db.fetch_failed_before(conn, fetch.parse_shortcode(u) or u)}
    print(f"{len(plan)} creators to visit ({len(handles) - len(plan)} not due), "
          f"{len(pool)} urls already waiting ({len(retries)} of them retries)",
          file=sys.stderr)

    urls_file = Path(path)
    bout = fetched_total = 0

    def new_session() -> float:
        return random.uniform(*SESSION) * 3600

    # Sittings and breaks alone still run all night, which nobody does.
    # Outside the working day (pace.WAKE_RANGE..BED_RANGE) the loop sleeps
    # until morning, checked per bout so bedtime lands within one bout of
    # the drawn hour rather than up to a sitting past it.
    wake, bed = random.uniform(*pace.WAKE_RANGE), random.uniform(*pace.BED_RANGE)
    session_start, session_len = time.monotonic(), new_session()

    def sleep_until_morning(seconds: float, why: str) -> None:
        nonlocal plan, known, bed, session_start, session_len, pub
        print(f"--- {why} at {datetime.now():%H:%M}, up around "
              f"{int(wake):02d}:{int(wake % 1 * 60):02d} ---", file=sys.stderr)
        time.sleep(seconds)
        bed = random.uniform(*pace.BED_RANGE)  # tonight's bedtime
        session_start, session_len = time.monotonic(), new_session()
        # A run can span days; without this the roster is visited once and
        # every later day only drains the pool.
        plan, known = daily_plan(conn, handles), known_for_catchup(conn, path)
        pub = load_published(published) if published else frozenset()
        print(f"--- new day: {len(plan)} creators to visit "
              f"({len(handles) - len(plan)} not due) ---", file=sys.stderr)

    print(f"first break after ~{session_len / 3600:.1f}h", file=sys.stderr)
    try:
        while plan or pool:
            now = datetime.now()
            if pace.night_length(now, wake, bed):
                wake = random.uniform(*pace.WAKE_RANGE)  # tomorrow's alarm
                sleep_until_morning(pace.night_length(now, wake, bed), "bed")
                continue
            bout += 1
            just_found: list[str] = []
            group: list[tuple] = []
            if plan:
                k = random.randint(*BOUT_CREATORS)
                group, plan = plan[:k], plan[k:]
            print(f"\n--- bout {bout}: {len(group)} profile(s), "
                  f"{len(pool)} url(s) pooled ---", file=sys.stderr)

            def flush(handle, urls, watermark, _found=just_found):
                # Fires after each creator finishes, not once at the end of the
                # whole run -- a multi-creator pass can take a long time, and
                # without this, killing it (or a crash) mid-run loses every
                # creator's results, not just the one in progress.
                ts = now_iso()
                if urls:
                    with urls_file.open("a") as fh:
                        fh.write(f"# @{handle} — {len(urls)} reels collected {ts[:10]}\n")
                        fh.write("".join(u + "\n" for u in urls))
                    _found.extend(urls)
                db.record_creator_run(conn, handle, watermark, len(urls), ts)
                print(f"@{handle}: {len(urls)} new", file=sys.stderr)

            if group:
                _, _, errors = collect.collect(group, browser, known, on_done=flush)
                for handle, err in errors.items():
                    print(f"  failed: @{handle} — {err}", file=sys.stderr)
                pool.extend(just_found)

            chunk = next_chunk(pool, just_found, random.randint(*BOUT_FETCHES), retries)
            if chunk:
                done, _ = fetch_urls(conn, chunk)
                fetched_total += done
                taken = set(chunk)
                pool = [u for u in pool if u not in taken]
            # A few embed pages, after the bout's reels (ingest/embeds.py). A
            # block from them ends the run like a reel page's would.
            if pub:
                embeds.check_some(conn, pub, random.randint(*embeds.BOUT_EMBEDS), now_iso, say)
            # this bout's reels into a batch, and any batch that has ended stored
            extract_batch.tick(conn, say=lambda m: print(m, file=sys.stderr))

            if not (plan or pool):
                break
            if time.monotonic() - session_start >= session_len:
                # Deliberately not pace.jitter: its long-break multiplier would
                # occasionally turn an hour off into most of a day.
                rest = random.uniform(*BREAK) * 60
                print(f"--- done for now, back in {rest / 60:.0f}m "
                      f"({now_iso()[11:16]}) ---", file=sys.stderr)
                time.sleep(rest)
                session_start, session_len = time.monotonic(), new_session()
            else:
                nap = pace.jitter(*BOUT_PAUSE)
                print(f"--- pausing {nap:.0f}s ---", file=sys.stderr)
                time.sleep(nap)
    except collect.NotLoggedIn as e:
        print(f"\nstopping: {e}", file=sys.stderr)
    except breaker.Blocked as e:
        until = breaker.trip(str(e))
        print(f"\nBLOCKED by Instagram ({e}). Stopping now; no run will start "
              f"before {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}).",
              file=sys.stderr)

    print(f"\ndone: {bout} bouts, {fetched_total} reels fetched", file=sys.stderr)
    prune_batch_file(conn, path)


def cmd_geocode(conn, limit: int | None, redo: bool, sleep: float,
                metro_limit: int | None = None) -> None:
    """Resolve distinct restaurants to coordinates, then rescue what that
    left unpinned from the corpus's own evidence (rescue_unpinned).

    Sequential and rate-limited (ArcGIS throttles hard under parallel load),
    and every result is committed as it lands so a killed run keeps what it
    already resolved. Rerunning skips anything already resolved.
    """
    todo = db.places_to_geocode(conn, redo)
    if limit:
        todo = todo[:limit]
    if todo:
        resolve_places(conn, todo, sleep)
    else:
        print("nothing to geocode — every place is already resolved")
    rescue_unpinned(conn, sleep, metro_limit)


def resolve_places(conn, todo: list[dict], sleep: float) -> None:
    print(f"{len(todo)} places to resolve (most-reviewed first)")
    counts, anchors = {}, {}   # anchors: city -> centroid, fetched once each
    # what the corpus says each city name means, for texts that do not say
    hints = geocode.region_hints(db.places_to_geocode(conn, redo=True))
    for i, p in enumerate(todo, 1):
        if i > 1:
            time.sleep(sleep)
        got = geocode.resolve(p["name"], p["loc"], p["city"], sleep=sleep,
                              anchors=anchors, native=p.get("native"),
                              hint=hints.get(geocode.normalize(p["city"] or "")))
        db.save_place(conn, p["place_key"], p["name"], p["city"], got, now_iso())
        outcome = got.get("flag") or got.get("precision") or "?"
        counts[outcome] = counts.get(outcome, 0) + 1
        if got.get("lat") is not None:
            note = f" [{got['flag']}]" if got.get("flag") else ""
            name = got.get("display_name") or p["name"]
            print(f"  [{i}/{len(todo)}] {name} -> {got.get('street_address') or '?'}"
                  f" ({got.get('match_score', 0):.0f}){note}")
        else:
            print(f"  [{i}/{len(todo)}] {p['name']}: {got.get('flag')}")
    print("\n" + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))


def rescue_unpinned(conn, sleep: float, metro_limit: int | None) -> None:
    """Second chances for AMBIGUOUS, LOW_SCORE and NOT_FOUND places, from
    the Instagram location tags on their reels and where their creators are
    based (geocode.Corpus.rescue).

    A place with a city is checked against its tags from the database alone,
    on every run. One with no city costs a geocoder request, asked once per
    place (its query is recorded, pinned or not), and at most `metro_limit`
    of them a run, most-reviewed first: the first run has thousands to ask,
    and a night's publish should not wait on all of them.
    """
    places = db.all_places(conn)
    mentions = db.mention_evidence(conn)
    corpus = geocode.corpus(places, mentions, db.creator_metros(conn))
    by_key = collections.defaultdict(list)
    for m in mentions:
        by_key[m["key"]].append(m)
    todo = sorted((p for p in places if p["flag"] in geocode.RESCUE_FLAGS and by_key[p["place_key"]]),
                  key=lambda p: -len(by_key[p["place_key"]]))
    print(f"\nrescue: {len(todo)} unpinned places, {len(corpus.homes)} creators with a home")
    counts, asked = collections.Counter(), 0
    for p in todo:
        ask = metro_limit is None or asked < metro_limit
        got = corpus.rescue(p, by_key[p["place_key"]], ask=ask, sleep=sleep)
        if got is None:
            continue
        if not p["city"]:
            asked += 1
        db.save_place(conn, p["place_key"], p["name"], p["city"], got, now_iso())
        how = f"pinned via {got['source']}" if got.get("lat") is not None else "asked, still AMBIGUOUS"
        counts[how] += 1
        if got.get("lat") is not None:
            print(f"  {p['name']} ({p['flag']}) -> {got['lat']:.5f},{got['lon']:.5f}: {got['query']}")
    # a pin with no city is this pass's own: resolve() never makes one (not
    # even under a key with no city in it -- "台北" normalizes to nothing, and
    # resolve() asked with it). Something since found elsewhere takes it back.
    for p in places:
        ms = by_key[p["place_key"]]
        if p["lat"] is not None and not p["city"] and ms and not corpus.holds(p["name"], p, ms):
            db.save_place(conn, p["place_key"], p["name"], None,
                          {"flag": "AMBIGUOUS", "precision": "none", "query": p["query"]}, now_iso())
            counts["unpinned again: something elsewhere"] += 1
            print(f"  {p['name']}: unpinned, a reel of it or a pin by its name is elsewhere")
    capped = metro_limit is not None and asked >= metro_limit
    print("rescue: " + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "nothing new")
          + (f" (stopped asking at --metro-limit {metro_limit})" if capped else ""))


def cmd_contacts(conn, limit: int | None, sleep: float) -> None:
    """Look up phone/website for places with an exact street address."""
    todo = db.places_for_contacts(conn)
    if limit:
        todo = todo[:limit]
    if not todo:
        print("nothing to enrich — no unlooked-up places with an exact address")
        return
    print(f"{len(todo)} exact-address places to look up")
    found = 0
    for i, p in enumerate(todo, 1):
        if i > 1:
            time.sleep(sleep)
        name = p["display_name"] or p["name"]
        try:
            rec = contacts.contacts_for(name, p["street_address"])
        except Exception as e:
            print(f"  [{i}/{len(todo)}] {name}: {e}", file=sys.stderr)
            continue          # no contacts_at written: retried next run
        db.save_contacts(conn, p["place_key"], rec, now_iso())
        if rec:
            found += 1
            print(f"  [{i}/{len(todo)}] {name}: "
                  f"{rec['tel'] or '-'} | {rec['web'] or '-'}")
    print(f"\n{found} of {len(todo)} matched (sparse is the guards working)")


def cmd_shrink(conn, limit: int | None, dry_run: bool, everything: bool = False) -> None:
    """Re-encode already-downloaded videos down to the stored height.

    New downloads are shrunk during fetch; this is the one-time catch-up for
    everything fetched before that existed. Safe to interrupt -- each video
    is replaced only after its re-encode succeeds, and anything already at
    the target height is skipped, so a rerun resumes rather than redoes.
    """
    videos = sorted(fetch.MEDIA_DIR.glob("*.mp4"))
    # height_of() is an ffprobe process per file, and this ran it over every
    # video every night to find a handful ("6 of 6043"). New downloads are
    # shrunk at fetch time, so only files that appeared since the last full
    # sweep can need it. The marker's mtime is that sweep; --all ignores it.
    marker = fetch.MEDIA_DIR / ".shrink-swept"
    since = 0.0 if (everything or not marker.exists()) else marker.stat().st_mtime
    # Leave the last few minutes alone: publish.sh can run while `ingest run`
    # is fetching, and a video between its download and the worker's own
    # shrink would otherwise get two ffmpegs writing the same .shrunk.mp4.
    # The marker is set to the cutoff, not now, so those are swept next time.
    cutoff = time.time() - 600
    fresh = [v for v in videos if since < v.stat().st_mtime <= cutoff]
    todo = [v for v in fresh if fetch.height_of(v) > fetch.STORE_HEIGHT]
    if limit:
        todo = todo[:limit]
    if not todo:
        print(f"nothing to shrink — {len(fresh)} of {len(videos)} videos probed, "
              f"all {fetch.STORE_HEIGHT}px or smaller")
        if not dry_run and not limit:
            marker.touch()
            os.utime(marker, (cutoff, cutoff))
        return
    before_all = sum(v.stat().st_size for v in todo)
    print(f"{len(todo)} of {len(videos)} videos above {fetch.STORE_HEIGHT}px "
          f"({before_all / 1e9:.1f} GB)")
    if dry_run:
        print("dry run — rerun without --dry-run to re-encode")
        return
    freed = 0
    for i, v in enumerate(todo, 1):
        before = v.stat().st_size
        fetch.shrink(v)
        saved = before - v.stat().st_size
        freed += saved
        if i % 25 == 0 or i == len(todo):
            print(f"  [{i}/{len(todo)}] {freed / 1e9:.2f} GB freed so far", flush=True)
    print(f"\nfreed {freed / 1e9:.2f} GB of {before_all / 1e9:.1f} GB")
    if not limit:
        marker.touch()   # a complete sweep; a --limit run is not one
        os.utime(marker, (cutoff, cutoff))


def cmd_slim_metadata(conn, dry_run: bool, batch: int, vacuum: bool) -> None:
    """Shrink reels.db: drop the bulky parts of every stored raw_metadata and
    fill the v16 columns from it (db.slim_posts). New reels are stored slim
    already; this is the one-time catch-up for the rest, safe beside a live
    `ingest run` and safe to interrupt and rerun.

    The file itself only gets smaller with --vacuum. Without it the freed
    pages are reused by new rows, and they are zeroed (secure_delete), so
    the gzipped nightly snapshot shrinks anyway.
    """
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])

    def on_disk() -> int:
        wal = path.with_name(path.name + "-wal")
        return path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)

    start, t = on_disk(), time.time()
    s = db.slim_posts(conn, batch, dry_run, say=lambda m: print(m, flush=True))
    print(f"{s['rows']} posts with metadata, {s['changed']} "
          f"{'would be ' if dry_run else ''}rewritten in {time.time() - t:.0f}s: "
          f"raw_metadata {s['before'] / 1e6:.0f} MB -> {s['after'] / 1e6:.0f} MB")
    if s["unreadable"]:
        print(f"{s['unreadable']} rows hold metadata that is not JSON -- left as they are")
    if dry_run:
        print("dry run — rerun without --dry-run to rewrite")
        return
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0] * page
    used = conn.execute("PRAGMA page_count").fetchone()[0] * page - free
    if not vacuum:
        print(f"{free / 1e6:.0f} MB of {path.name} is free pages now; new rows "
              f"reuse them. --vacuum gives them back to the disk")
        return
    # VACUUM writes a fresh copy of the live data to a temp file, then all of
    # it again through the WAL: about twice the data, free, until it is done.
    spare = shutil.disk_usage(path.parent).free
    if spare < 2 * used:
        print(f"not vacuuming: needs ~{2 * used / 1e9:.1f} GB free, "
              f"{spare / 1e9:.1f} GB is")
        return
    # Holds the write lock throughout: a writer that waits longer than its
    # busy_timeout (30s) fails its write. Run it while `ingest run` sleeps.
    t = time.time()
    try:
        conn.execute("VACUUM")
    except sqlite3.OperationalError as e:
        print(f"could not vacuum ({e}) -- the rewrite is done; rerun with --vacuum")
        return
    # the new copy sits in the WAL until a checkpoint moves it into the file
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"vacuumed in {time.time() - t:.0f}s: {path.name} "
          f"{start / 1e9:.2f} GB -> {on_disk() / 1e9:.2f} GB")


def cmd_export_places(conn) -> None:
    """Geocoded places as TSV, in the shape the nomnom prototype's
    export_db.py already reads (geo_resolved.tsv and friends).

    Columns and `note` vocabulary match theirs deliberately, so this drops
    into that pipeline without a reader change. The key is the normalized
    NAME ONLY, not our name+city, because that is what their resolve() looks
    up -- which means two same-named restaurants in different cities collide,
    exactly as they do in their existing files. tel/web are appended as extra
    columns; a DictReader ignores what it doesn't ask for. name_by is 'review' when
    resolved_name is a spelling Peter corrected in the pin review (export_db.py trusts it).
    """
    rows = conn.execute(
        """SELECT place_key, name, display_name, street_address, city, lat, lon,
                  match_score, flag, tel, web, name_source
             FROM places ORDER BY place_key""").fetchall()
    if not rows:
        print("no places yet — run `ingest geocode` first", file=sys.stderr)
        return
    out = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    out.writerow(["key", "resolved_name", "street_address", "city", "lat", "lon",
                  "score", "note", "tel", "web", "name_by"])
    for r in rows:
        # their key is the normalized name alone; ours is "name|city"
        key = (r["place_key"] or "").split("|")[0]
        out.writerow([
            key, r["display_name"] or r["name"] or "", r["street_address"] or "",
            r["city"] or "", r["lat"] if r["lat"] is not None else "",
            r["lon"] if r["lon"] is not None else "",
            f"{r['match_score']:.2f}" if r["match_score"] is not None else "",
            r["flag"] or "", r["tel"] or "", r["web"] or "", r["name_source"] or "",
        ])
    got = sum(1 for r in rows if r["lat"] is not None)
    print(f"{len(rows)} places, {got} with coordinates", file=sys.stderr)


# A reel earns the frames pass by reaching the map. Its dish frames exist to
# sit beside a dish on a place page, so a reel whose restaurant never resolved
# to coordinates has nowhere to show them -- and the pass costs one model call
# per reel, which across a whole corpus is the difference between a few
# hundred dollars and a few thousand.
MAPPED = """AND EXISTS (
        SELECT 1 FROM mentions m
          JOIN extractions e2 ON e2.id = m.extraction_id
          JOIN places pl ON pl.place_key = place_key(m.restaurant_name, m.city)
         WHERE e2.post_id = p.id
           AND e2.id = (SELECT MAX(id) FROM extractions WHERE post_id = p.id)
           AND pl.lat IS NOT NULL)"""


def published_shortcodes(path: str) -> frozenset:
    """Shortcodes of every clip in a built site index (places.json).

    The site decides what reaches it by rules this repo does not model: its
    own roster, its KEEP_TYPES, a MIN_PLACES prune, and -- the one that
    actually bites -- ZIP and city centroid fallbacks that place a restaurant
    our geocoder could not. The last build had 2,178 such places out of
    5,714, so a "does it have coordinates here" test silently skips more than
    a third of what is published.

    Rather than re-derive those rules and drift from them, read the answer.
    """
    data = json.loads(Path(path).read_text())
    places = data.get("places", data) if isinstance(data, dict) else data
    places = list(places.values()) if isinstance(places, dict) else places
    out = set()
    for p in places:
        for c in p.get("clips") or []:
            sc = fetch.parse_shortcode(c.get("url") or "")
            if sc:
                out.add(sc)
    return frozenset(out)


def default_published() -> Path:
    """The site's built index in the publish clone (site-publish.sh's SITE)."""
    site = os.environ.get("NOMNOM_DIR") or str(Path.cwd().parent / "nomnom-publish")
    return Path(site) / "src" / "places.json"


def load_published(path) -> frozenset:
    """The shortcodes the site publishes, or none (with a note) when its index
    is not there, does not parse, or is not shaped like an index (it would
    otherwise end the run at its start): the embed check then does nothing."""
    try:
        return published_shortcodes(str(path))
    except Exception as e:
        print(f"embeds: no published index at {path} ({e}) -- skipping", file=sys.stderr)
        return frozenset()


def _take_ingest_lock(lock: Path) -> str | None:
    """Take the lock run-ingest.sh and discover-sitting.sh share: a directory
    holding its owner's pid. None once taken; otherwise why not. A lock whose
    owner is gone (a run killed too hard for its trap to fire) is reclaimed."""
    try:
        os.mkdir(lock)
    except FileExistsError:
        try:
            owner = int((lock / "pid").read_text().strip())
        except (OSError, ValueError):
            owner = 0
        if owner > 0:
            try:
                os.kill(owner, 0)
            except (OSError, OverflowError):
                pass
            else:
                return f"ingest run (pid {owner}) holds the lock"
        shutil.rmtree(lock, ignore_errors=True)
        try:
            os.mkdir(lock)
        except OSError:
            return "could not take the lock"
    (lock / "pid").write_text(f"{os.getpid()}\n")
    (lock / "started").write_text(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")
    return None


def cmd_embeds(conn, published: str, limit: int, lock: Path = INGEST_LOCK) -> None:
    """Check up to `limit` embed pages now (never past EMBEDS_PER_DAY): the
    daily run does a few per bout; this is for a batch by hand. It holds the
    ingest lock while it works, because Chromium cannot share the .pw-anon
    profile between two processes; `cmd_run` does not take it, as
    run-ingest.sh already holds it."""
    until = breaker.blocked_until()
    if until:
        print(f"blocked until {until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}) -- "
              "not starting", file=sys.stderr)
        return
    why = _take_ingest_lock(lock)
    if why:
        print(f"embeds: {why} -- not starting", file=sys.stderr)
        return
    try:
        n = embeds.check_some(conn, load_published(published), limit, now_iso, say)
    except breaker.Blocked as e:
        until = breaker.trip(str(e))
        print(f"BLOCKED by Instagram ({e}). No run will start before "
              f"{until:%Y-%m-%d %H:%M} ({breaker.BLOCKED_FILE}).", file=sys.stderr)
        return
    finally:
        shutil.rmtree(lock, ignore_errors=True)
    print(f"{n} embed pages checked", file=sys.stderr)


def frames_todo(conn, limit: int | None, post_id: int | None,
                force: bool, everything: bool = False,
                published: str | None = None, archive: bool = False) -> list:
    """Posts that still want frame work, oldest first.

    Done-ness is the existence of rows and files, never a single flag: a post
    re-extracted since its last frames run has new item ids and no rows for
    them, so it comes back on its own.

    Limited to reels that reach the map unless `everything`. An unmapped reel
    keeps its video, so nothing is lost -- it simply waits until geocoding or
    a re-extraction gives it somewhere to appear. `published` (the site's
    places.json) is the exact answer to "reaches the map"; without it, a
    geocoded place in our own table stands in for it.

    A missing archive only counts as work with `archive`.
    """
    where, args = "", []
    keep = None
    if post_id:
        where, args = " AND p.id = ?", [post_id]
    elif published:
        keep = published_shortcodes(published)
        print(f"{len(keep)} reels are published in {published}", file=sys.stderr)
    elif not everything:
        where = " " + MAPPED
    rows = conn.execute(
        f"""SELECT p.id, p.shortcode, p.caption, p.duration_seconds,
                   p.low_content, p.segments,
                   (SELECT e.content_type FROM extractions e
                     WHERE e.post_id = p.id ORDER BY e.id DESC LIMIT 1) AS content_type
              FROM posts p
             WHERE p.status = 'ok'{where}
             ORDER BY p.id""", args).fetchall()
    todo = []
    videos = fetch.video_shortcodes()
    for r in rows:
        if keep is not None and r["shortcode"] not in keep:
            continue
        # A reel is workable from its archive alone once the video has been
        # pruned -- that is the whole point of keeping the archive.
        if (r["shortcode"] not in videos
                and not frames.archive_is_complete(r["shortcode"], r["duration_seconds"])):
            continue
        if force:
            todo.append(r)
            continue
        wants_call = (r["content_type"] in frames.PUBLISHED_TYPES
                      and bool(db.latest_items(conn, r["id"])))
        st = db.frame_state(conn, r["id"])
        needs = (
            (r["segments"] is None and not r["low_content"])
            or (archive and not frames.archive_is_complete(r["shortcode"], r["duration_seconds"]))
            or (wants_call and (not st["has_post_frames"] or st["missing_items"]))
        )
        if needs:
            todo.append(r)
    return todo[:limit] if limit else todo


def run_frames_for_post(conn, row, model: str | None, force: bool,
                        archive: bool = False, effort: str | None = None) -> str:
    """One post: transcript, (archive,) and for published types the model call.

    Returns a one-word outcome for the run summary. Never raises: one bad
    reel must not end a run that has hours of others to get through.
    """
    outcome, ctx = prepare_frames(conn, row, model, force, archive)
    if ctx is None:
        return outcome
    try:
        raw_reply, _ = frames.pick(*ctx["args"], model, log_ref=row["shortcode"],
                                   effort=effort)
        return store_frames(conn, row, ctx, raw_reply, model)
    except Exception as e:
        print(f"   pick failed: {e}")
        return "failed"


def prepare_frames(conn, row, model: str | None, force: bool, archive: bool = False):
    """Steps 1-2 (archive when asked, transcript) and the model question for
    step 3. Returns (outcome, None) when no model call is needed, else
    (None, ctx) with ctx["args"] for frames.pick / frames.pick_params.

    Reads the video, or the archive once the video is gone: the archive
    keeps every second the model is shown, and the audio."""
    sc, pid = row["shortcode"], row["id"]
    video = fetch.video_path(sc)
    have_archive = frames.archive_is_complete(sc, row["duration_seconds"])
    if video is None and not have_archive:
        return "skipped", None

    # 1. the archive -- the thing that replaces the video. Opt-in: while the
    # video is kept it only duplicates it.
    if archive and video is not None and (force or not have_archive):
        try:
            frames.build_archive(video, sc, row["duration_seconds"])
        except Exception as e:
            print(f"   archive failed: {e}")
            return "failed", None
    source = video or frames.archive_source(sc)

    # 2. the transcript with timestamps
    if row["segments"] is None and not row["low_content"]:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                wav = transcribe.to_wav(source, Path(tmp) / f"{sc}.wav")
                segs = transcribe.segments(wav) if wav else []
            conn.execute("UPDATE posts SET segments = ? WHERE id = ?",
                         (json.dumps(segs, ensure_ascii=False), pid))
            conn.commit()
            row = dict(row, segments=json.dumps(segs, ensure_ascii=False))
        except Exception as e:
            # Not fatal: the caption and the frames still carry a lot, and a
            # null segments column means the next run tries again.
            print(f"   transcript failed: {e}")

    if row["content_type"] not in frames.PUBLISHED_TYPES:
        return "no-dishes", None
    items = db.latest_items(conn, pid)
    if not items:
        return "no-dishes", None
    if not force:
        st = db.frame_state(conn, pid)
        if st["has_post_frames"] and not st["missing_items"]:
            return "done", None

    # 3. the model call
    times = frames.model_times(row["duration_seconds"])
    try:
        segs = json.loads(row["segments"] or "[]")
    except (TypeError, ValueError):
        segs = []
    # Unique names, because a roundup can name the same dish at ten
    # different restaurants and dish_frames is keyed by item id: asking the
    # model ten times would waste tokens, and writing the last id ten times
    # would violate the primary key. One question per name, then the answer
    # is fanned back out to every item that shares it.
    by_name, quotes = {}, {}
    for i in items:
        by_name.setdefault(i["item"], []).append(i["id"])
        if i["verbatim_quote"] and not quotes.get(i["item"]):
            quotes[i["item"]] = i["verbatim_quote"]
    names = list(by_name)          # dicts preserve insertion order
    dishes = [{"name": n, "quote": quotes.get(n, "")} for n in names]
    try:
        shots = frames.model_frames(source, times)
    except Exception as e:
        print(f"   frames failed: {e}")
        return "failed", None
    return None, {"args": (row["caption"], segs, dishes, shots),
                  "names": names, "by_name": by_name, "times": times, "source": source}


def store_frames(conn, row, ctx, raw_reply, model: str | None) -> str:
    """Step 3's answer, stored: the dish frames, hero and venue."""
    sc, pid = row["shortcode"], row["id"]
    names, by_name, times = ctx["names"], ctx["by_name"], ctx["times"]
    out = frames.normalize(raw_reply, names, times)
    # every second this reel stores, cut in one decode of the video (or the
    # archive)
    keep = [p["t"] for p in out["picks"] if p["shown"] and p["confidence"] >= frames.STORE_MIN]
    keep += [out[k]["t"] for k in ("hero", "venue")
             if out[k]["t"] is not None and out[k]["confidence"] >= frames.STORE_MIN]
    cut = frames.cut_seconds(ctx.get("source"), keep) if keep else {}
    rows, kept = [], 0
    for p in out["picks"]:
        path = None
        if p["shown"] and p["confidence"] >= frames.STORE_MIN:
            path = frames.store_frame(sc, p["t"], frames.slug(p["dish"]), cut)
            kept += 1 if path else 0
        # one row per item, so every item of the latest extraction has an
        # answer and frame_state can ever report the post finished
        for item_id in by_name[p["dish"]]:
            rows.append({"item_id": item_id, "t": p["t"],
                         "confidence": p["confidence"], "shown": p["shown"],
                         "why": p["why"], "path": path})
    for key in ("hero", "venue"):
        f = out[key]
        if f["t"] is not None and f["confidence"] >= frames.STORE_MIN:
            frames.store_frame(sc, f["t"], key, cut)
    db.save_dish_frames(conn, pid, rows, out["hero"], out["venue"],
                        frames.model_id(model), now_iso())
    print(f"   {kept}/{len(names)} dishes framed")
    return "done"


FRAMES_BATCH_CHUNK = int(os.environ.get("FRAMES_BATCH_CHUNK", "150"))
# Chunks waiting on the Batch API at once. Each holds its requests' frames
# in memory until it is sent (~100 MB at 1 fps) and costs the API nothing to
# wait on.
FRAMES_INFLIGHT = int(os.environ.get("FRAMES_INFLIGHT", "4"))
# Reels prepared at once (whisper, ffmpeg). One at a time the backfill
# managed ~5 reels a minute on a machine running at 60%: the oldest reels
# all need whisper, ~11 s each beside `ingest run`.
FRAMES_PREP_WORKERS = int(os.environ.get("FRAMES_PREP_WORKERS", "3"))


def ordered_map(items, fn, workers):
    """(item, fn(item) or the exception it raised) for each item, in order,
    with fn running on `workers` threads. At most twice the workers run
    ahead of what has been consumed, so results never pile up while the
    consumer is waiting on something else (a full set of batches in
    flight)."""
    items = iter(items)
    with ThreadPoolExecutor(workers) as pool:
        window = collections.deque((x, pool.submit(fn, x))
                                   for x in itertools.islice(items, 2 * workers))
        while window:
            x, fut = window.popleft()
            nxt = next(items, None)
            if nxt is not None:
                window.append((nxt, pool.submit(fn, nxt)))
            try:
                yield x, fut.result()
            except Exception as e:      # one bad item must not end the run
                yield x, e


def prepared_frames(todo, model, force, archive):
    """(row, outcome, ctx) for each reel, in order, each prepared by
    prepare_frames on a worker thread with its own database connection
    (SQLite connections stay on their thread; WAL lets them share the
    file)."""
    local = threading.local()

    def work(row):
        if not hasattr(local, "conn"):
            local.conn = db.connect()
        return prepare_frames(local.conn, row, model, force, archive)

    for row, got in ordered_map(todo, work, FRAMES_PREP_WORKERS):
        if isinstance(got, Exception):
            print(f"   {row['shortcode']}: prepare failed: {got}")
            got = ("failed", None)
        yield row, got[0], got[1]


def cmd_frames(conn, limit: int | None, post_id: int | None, force: bool,
               model: str | None, everything: bool = False,
               published: str | None = None, archive: bool = False,
               effort: str | None = None) -> None:
    """Transcribe and frame every reel that still needs it (and archive it,
    with `archive`).

    Safe to interrupt and rerun -- finished posts are skipped, and a post is
    only finished once its rows and files all exist. `prune --videos
    --archive` builds archives as it deletes, so `archive` here is only for
    archiving ahead of time.
    """
    todo = frames_todo(conn, limit, post_id, force, everything, published, archive)
    if not todo:
        print("nothing to do -- every reel in scope already has its transcript "
              "and frames" + (" and archive" if archive else ""))
        return
    mid = frames.model_id(model)
    scope = ("every reel" if everything else
             f"reels published in {published}" if published else
             "reels with a geocoded place")
    print(f"{len(todo)} reels to process with {mid} at effort {frames.effort_level(effort)} "
          f"({scope}{', with the archive' if archive else ''})")
    tally = {}

    def count(outcome):
        tally[outcome] = tally.get(outcome, 0) + 1

    # Through the Batch API by default, at half price: no one waits on a
    # backfill. Reels are prepared (transcript, frames) a chunk at a time;
    # while a few chunks wait on their batches the next is prepared, and each
    # is stored as it comes back. FRAMES_BATCH=0 (or a single --post-id)
    # calls the model one reel at a time, now.
    if os.environ.get("FRAMES_BATCH", "1") != "0" and post_id is None:
        def chunks():
            ready = {}
            for i, (row, outcome, ctx) in enumerate(
                    prepared_frames(todo, model, force, archive), 1):
                print(f"[{i}/{len(todo)}] {row['shortcode']}", flush=True)
                if ctx is None:
                    count(outcome)
                    continue
                # the frames go into the request now; nothing after needs them
                ctx["params"] = frames.pick_params(*ctx.pop("args"), model,
                                                   effort=effort, cache_ttl="1h")
                ready[f"f{row['id']}"] = (row, ctx)
                if len(ready) >= FRAMES_BATCH_CHUNK:
                    yield ready
                    ready = {}
            if ready:
                yield ready

        def send(ready):
            reqs = [{"custom_id": cid, "params": ctx.pop("params")}
                    for cid, (row, ctx) in ready.items()]
            return batch.run(reqs, "frames",
                             refs={cid: r["shortcode"] for cid, (r, _) in ready.items()})

        def store(ready, got):
            if isinstance(got, Exception):
                # nothing stored, so the next run asks again
                print(f"   frames batch of {len(ready)} failed: {batch.why(got)}")
                got = {}
            for cid, (row, ctx) in ready.items():
                msg, err = got.get(cid, (None, "missing from the batch results"))
                try:
                    if msg is None:
                        raise RuntimeError(err)
                    raw_reply, _ = frames.finish(msg)
                    count(store_frames(conn, row, ctx, raw_reply, model))
                except Exception as e:
                    print(f"   {row['shortcode']}: pick failed: {e}")
                    count("failed")

        batch.overlapped(chunks(), send, store, limit=FRAMES_INFLIGHT)
    else:
        for i, row in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {row['shortcode']}", flush=True)
            count(run_frames_for_post(conn, row, model, force, archive, effort))
    print("\n" + ", ".join(f"{n} {k}" for k, n in sorted(tally.items())))


# A video this young may still be in the hands of `ingest run`'s workers
# (transcribing, sampling frames for extraction); prune leaves it alone.
PRUNE_MIN_AGE_H = float(os.environ.get("PRUNE_MIN_AGE_H", "24"))
# Archives built at once by prune --videos --archive.
PRUNE_WORKERS = int(os.environ.get("PRUNE_WORKERS", "3"))


def video_prunable(conn, row, on_map=None, archive_ok=None) -> bool:
    """True when nothing else is left to take from this reel's video.

    Three conditions, all on evidence rather than a flag:
      1. its archive is complete (`archive_ok` overrides the check, for a
         caller about to build one) -- every second and the audio, so
         anything later can be re-derived from it,
      2. for a reel on the map, a transcript with timestamps exists (or the
         reel has no speech) and every current dish/drink item has a
         dish_frames row and the post a post_frames row -- its frames were
         cut from the original,
      3. off the map, nothing more: if it ever gets there, its timestamps
         and frames come from the archive.
    `on_map` is the site index's shortcodes; without it every reel counts
    as on the map for the transcript, and any reel of a published content
    type for the frames.

    Deliberately strict. Getting this wrong deletes an original that cannot
    be re-fetched -- Instagram will not reliably serve these reels again.
    """
    mapped = on_map is None or row["shortcode"] in on_map
    if mapped and row["segments"] is None and not row["low_content"]:
        return False
    if not (archive_ok if archive_ok is not None
            else frames.archive_is_complete(row["shortcode"], row["duration_seconds"])):
        return False
    if row["content_type"] not in frames.PUBLISHED_TYPES:
        return True
    if on_map is not None and row["shortcode"] not in on_map:
        return True
    if not db.latest_items(conn, row["id"]):
        return True
    st = db.frame_state(conn, row["id"])
    return st["has_post_frames"] and not st["missing_items"]


def cmd_prune(conn, dry_run: bool, videos: bool = False,
              published: str | None = None, archive: bool = False) -> None:
    """Reclaim disk. Two modes, and the second one is irreversible.

    Default: delete leftover .wav files whose transcript is already stored.
    New runs delete their own, so this is only a catch-up for old ones.

    --videos: delete the video of every reel that has given up everything it
    has (see video_prunable). Each one is deleted only after its archive is
    read back and found whole. With --archive, a reel that is ready but for
    its archive gets one first -- reel by reel, so the disk frees as it
    goes instead of needing room for every archive up front. Back up
    reels.db, media/archive/ and media/frames/ OFF this machine: once the
    videos are gone, together they are the only copy.
    """
    if not videos:
        wavs = sorted(fetch.MEDIA_DIR.glob("*.wav"))
        keep = {r[0] for r in conn.execute(
            "SELECT shortcode FROM posts WHERE transcript IS NULL OR transcript = ''")}
        todo = [w for w in wavs if w.stem not in keep]
        total = sum(w.stat().st_size for w in todo)
        print(f"{len(todo)} of {len(wavs)} .wav files are transcribed "
              f"({total / 1e9:.2f} GB)")
        if dry_run:
            print("dry run -- rerun without --dry-run to delete")
            return
        for w in todo:
            w.unlink(missing_ok=True)
        print(f"freed {total / 1e9:.2f} GB")
        return

    on_map = published_shortcodes(published) if published else None
    queued = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'extract_queue'")}
    queued = ({r[0] for r in conn.execute("SELECT post_id FROM extract_queue")}
              if queued else set())
    rows = conn.execute(
        """SELECT p.id, p.shortcode, p.duration_seconds, p.low_content, p.segments,
                  (SELECT e.content_type FROM extractions e
                    WHERE e.post_id = p.id ORDER BY e.id DESC LIMIT 1) AS content_type
             FROM posts p WHERE p.status = 'ok' ORDER BY p.id""").fetchall()
    cutoff = time.time() - PRUNE_MIN_AGE_H * 3600
    videos_on_disk = fetch.video_files()
    ready, held = [], {}

    def hold(why):
        held[why] = held.get(why, 0) + 1

    for r in rows:
        v = videos_on_disk.get(r["shortcode"])
        try:
            mtime = v.stat().st_mtime if v is not None else None
        except FileNotFoundError:        # gone since the listing (a shrink renaming over it)
            mtime = None
        if mtime is None:
            continue
        if r["content_type"] is None or r["id"] in queued:
            hold("extraction not finished")
        elif mtime > cutoff:
            hold(f"fetched in the last {PRUNE_MIN_AGE_H:g} h")
        elif (r["segments"] is None and not r["low_content"]
              and (on_map is None or r["shortcode"] in on_map)):
            hold("on the map, no transcript with timestamps yet")
        elif not video_prunable(conn, r, on_map, archive_ok=True):
            hold("on the map, frames not done")
        elif not (archive or frames.archive_is_complete(r["shortcode"], r["duration_seconds"])):
            hold("no archive (add --archive)")
        else:
            ready.append((r, v))
    total = sum(v.stat().st_size for _, v in ready)
    print(f"{len(ready)} videos can go ({total / 1e9:.1f} GB)"
          + (f" -- scope: on the map = {published}" if published else ""))
    for why, n in sorted(held.items(), key=lambda x: -x[1]):
        print(f"  {n} kept: {why}")
    if dry_run:
        print("\ndry run -- nothing deleted or archived. Back up reels.db, media/archive/ "
              "and media/frames/ off this machine, then rerun without --dry-run.")
        return

    freed = written = gone = 0
    failed = []

    def archived(item):
        """Build (if asked) and read back one reel's archive, on a worker
        thread. Raises unless the archive verifies."""
        r, v = item
        sc, dur = r["shortcode"], r["duration_seconds"]
        if not frames.archive_is_complete(sc, dur):
            frames.build_archive(v, sc, dur)
        # the last word before deleting: read the archive back
        if not frames.archive_is_complete(sc, dur, verify=True):
            raise RuntimeError("archive did not verify")
        return True

    # Archives are built on PRUNE_WORKERS threads (~1 s a reel each, ~9 h
    # for 30k on one); each video is deleted here, in order, only after its
    # own archive has read back whole.
    for i, ((r, v), got) in enumerate(ordered_map(ready, archived, PRUNE_WORKERS), 1):
        sc = r["shortcode"]
        if isinstance(got, Exception):
            failed.append(sc)
            print(f"   {sc}: kept -- {str(got)[:160]}")
            continue
        try:
            size = v.stat().st_size
            v.unlink()
        except FileNotFoundError:
            continue
        freed += size
        written += frames.archive_path(sc).stat().st_size
        gone += 1
        if i % 100 == 0 or i == len(ready):
            print(f"  [{i}/{len(ready)}] {gone} deleted, {freed / 1e9:.1f} GB freed, "
                  f"{written / 1e9:.1f} GB of archive", flush=True)
    print(f"deleted {gone} videos: freed {freed / 1e9:.1f} GB, net "
          f"{(freed - written) / 1e9:.1f} GB after the archives"
          + (f"; {len(failed)} kept because their archive failed" if failed else "")
          + f". {frames.ARCHIVE_DIR}/ is now the only copy of those reels.")


SHEET_CSS = """
body{font:14px -apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
  margin:0;padding:24px;background:#faf8f4;color:#1a1a1a}
h2{margin:34px 0 4px;font-size:19px}
.meta{color:#666;font-size:12.5px;margin-bottom:10px}
.strip{display:flex;overflow-x:auto;gap:2px;padding:6px;background:#fff;
  border:1px solid #e4ded3;border-radius:10px;margin-bottom:12px}
.strip figure{margin:0;flex:none;text-align:center}
.strip img{height:78px;display:block;border-radius:3px}
.strip figcaption{font-size:9px;color:#888}
table{border-collapse:collapse;width:100%;background:#fff;
  border:1px solid #e4ded3;border-radius:10px;overflow:hidden}
th,td{padding:9px 11px;text-align:left;vertical-align:top;
  border-bottom:1px solid #efe9e0;font-size:13px}
th{background:#f5f1ea;font-size:11px;letter-spacing:.08em;text-transform:uppercase}
td img{width:96px;border-radius:6px;display:block}
.dish{font-weight:600}
.q{color:#666;font-style:italic;font-size:12px}
.conf{font-variant-numeric:tabular-nums;font-weight:600}
.why{color:#666;font-size:11.5px;max-width:190px}
.none{color:#b44;font-size:12px}
"""


def cmd_frames_sheet(conn, specs: list[str], out: str) -> None:
    """One HTML page comparing several runs' picks, side by side.

    Each spec is `<db path>:<frames dir>` -- one per model. The reel's whole
    1 fps strip is shown above its table, so a better frame that every model
    missed is visible too, not just the ones they chose.

    `conn` is unused: every run reads from its own database file.
    """
    runs = []
    for spec in specs:
        path, _, fdir = spec.rpartition(":")
        if not path:
            raise SystemExit(f"bad spec {spec!r} -- use <db path>:<frames dir>")
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        row = c.execute("SELECT model FROM post_frames WHERE model IS NOT NULL "
                        "LIMIT 1").fetchone()
        runs.append({"conn": c, "dir": Path(fdir),
                     "model": row["model"] if row else "?"})

    first = runs[0]["conn"]
    posts = first.execute(
        """SELECT p.id, p.shortcode, p.reviewer_handle, p.duration_seconds
             FROM posts p JOIN post_frames f ON f.post_id = p.id
            ORDER BY p.id""").fetchall()

    # The page inlines every image so it can be sent or opened anywhere, so
    # each one is downscaled to roughly what it is displayed at first. At
    # full resolution the same page was 194 MB, which no browser will open.
    tmp = tempfile.mkdtemp(prefix="frames-sheet-")

    def scaled(path: Path, height: int) -> bytes:
        """JPEG bytes at `height` px tall, or the original if ffmpeg balks."""
        out = Path(tmp) / f"{abs(hash((str(path), height)))}.jpg"
        if not out.exists():
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(path),
                 "-vf", f"scale=-2:{height}", "-q:v", "6", str(out)],
                capture_output=True, timeout=60)
        return out.read_bytes() if out.exists() else path.read_bytes()

    def img(path: Path, height: int = 240) -> str:
        if not path.exists():
            return '<span class="none">no file</span>'
        b64 = base64.standard_b64encode(scaled(path, height)).decode()
        return f'<img src="data:image/jpeg;base64,{b64}">'

    html = ["<!doctype html><meta charset=utf-8><title>Frame picks</title>",
            f"<style>{SHEET_CSS}</style>",
            f"<h1>Frame picks -- {len(posts)} reels, "
            f"{', '.join(r['model'] for r in runs)}</h1>"]

    for post in posts:
        sc = post["shortcode"]
        html.append(f"<h2>{sc} -- @{post['reviewer_handle'] or '?'}</h2>")
        html.append(f'<p class="meta">{post["duration_seconds"] or 0:.0f}s. '
                    'Every second of the reel below, so a better frame that '
                    'every model missed is visible too.</p>')
        source = fetch.video_path(sc) or frames.archive_source(sc)
        seconds = frames._seconds(source, "1", 6, "scale=-2:96") if source else {}
        html.append('<div class="strip">' + "".join(
            f'<figure><img src="data:image/jpeg;base64,{base64.standard_b64encode(b).decode()}">'
            f"<figcaption>{t}s</figcaption></figure>"
            for t, b in sorted(seconds.items())) + "</div>")

        html.append("<table><tr><th>Dish</th>"
                    + "".join(f"<th>{r['model']}</th>" for r in runs) + "</tr>")
        seen = set()
        for item in db.latest_items(runs[0]["conn"], post["id"]):
            if item["item"] in seen:      # a roundup names one dish many times
                continue
            seen.add(item["item"])
            cells = []
            for r in runs:
                # item ids are per-database; match by NAME, as the keys do
                row = r["conn"].execute(
                    """SELECT df.t, df.confidence, df.shown, df.why, df.path
                         FROM dish_frames df JOIN items i ON i.id = df.item_id
                         JOIN mentions m ON m.id = i.mention_id
                         JOIN extractions e ON e.id = m.extraction_id
                        WHERE e.post_id = ? AND i.item = ?
                        ORDER BY df.item_id DESC LIMIT 1""",
                    (post["id"], item["item"])).fetchone()
                if row is None:
                    cells.append('<td class="none">no row</td>')
                elif not row["shown"]:
                    cells.append('<td class="none">not shown<br>'
                                 f'<span class="why">{row["why"] or ""}</span></td>')
                else:
                    pic = img(r["dir"] / row["path"]) if row["path"] else \
                        '<span class="none">below store threshold</span>'
                    cells.append(
                        f'<td>{pic}<div class="conf">{row["confidence"]:.2f} '
                        f'@ {row["t"]}s</div>'
                        f'<div class="why">{row["why"] or ""}</div></td>')
            html.append(f'<tr><td><div class="dish">{item["item"]}</div>'
                        f'<div class="q">{item["verbatim_quote"] or ""}</div></td>'
                        + "".join(cells) + "</tr>")

        for key in ("hero", "venue"):
            cells = []
            for r in runs:
                f = r["conn"].execute(
                    f"SELECT {key}_t AS t, {key}_conf AS c FROM post_frames "
                    "WHERE post_id = ?", (post["id"],)).fetchone()
                if not f or f["t"] is None:
                    cells.append('<td class="none">none</td>')
                else:
                    cells.append(f'<td>{img(r["dir"] / sc / (key + ".jpg"))}'
                                 f'<div class="conf">{f["c"]:.2f} @ {f["t"]}s</div></td>')
            html.append(f'<tr><td><div class="dish">{key}</div></td>'
                        + "".join(cells) + "</tr>")
        html.append("</table>")

    Path(out).write_text("\n".join(html), encoding="utf-8")
    for r in runs:
        r["conn"].close()
    shutil.rmtree(tmp, ignore_errors=True)
    size = Path(out).stat().st_size
    print(f"wrote {out} ({size / 1e6:.1f} MB, {len(posts)} reels, "
          f"{len(runs)} models) -- open it in a browser")


def cmd_status(conn) -> None:
    total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    print(f"posts: {total}")
    for row in conn.execute(
            "SELECT status, COUNT(*) AS c FROM posts GROUP BY status ORDER BY c DESC"):
        print(f"  {row['status']}: {row['c']}")
    dead = conn.execute("SELECT COUNT(*) FROM posts WHERE status != 'ok' AND "
                        "attempts >= ?", (db.MAX_ATTEMPTS,)).fetchone()[0]
    if dead:
        print(f"  abandoned after {db.MAX_ATTEMPTS} tries: {dead} "
              f"(deleted or unplayable; `--force` retries them)")
    low = conn.execute("SELECT COUNT(*) FROM posts WHERE low_content = 1").fetchone()[0]
    print(f"low_content: {low}")
    covered = conn.execute("SELECT COUNT(DISTINCT post_id) FROM extractions").fetchone()[0]
    ok = conn.execute("SELECT COUNT(*) FROM posts WHERE status = 'ok'").fetchone()[0]
    print(f"extraction coverage: {covered} of {ok} ok posts have at least one extraction")
    # ponytail: ETA from the last 6h of fetched_at; bouts and breaks make any
    # shorter window lie, and any longer one lags a restart. Good to +-30%.
    pending = len(pending_urls(conn, "urls.txt"))
    recent = conn.execute("SELECT COUNT(*) FROM posts WHERE fetched_at >= "
                          "strftime('%Y-%m-%dT%H:%M:%S', 'now', '-6 hours')").fetchone()[0]
    if pending and recent:
        hrs = pending / (recent / 6)
        print(f"pending: {pending} urls, {recent} fetched in the last 6h "
              f"-> about {hrs / 24:.1f} days ({hrs:.0f}h) at this pace")
    elif pending:
        print(f"pending: {pending} urls, nothing fetched in the last 6h -- no pace to estimate from")

    # What the next `ingest run` plan visits, against the old rule of
    # re-scrolling the whole roster daily. The plan is drawn at wake-up, so
    # once today's is drawn this shows tomorrow's -- exact in the evening,
    # an overcount during the day while today's visits are still going.
    if Path("creators.txt").exists():
        handles = read_handles([], "creators.txt")
        now = datetime.now()
        on = now.date() + timedelta(days=now.hour + now.minute / 60 >= pace.WAKE_RANGE[1])
        due = due_creators(conn, handles, on)
        why = collections.Counter(due.values())
        print(f"revisits on {on}: {len(due)} of {len(handles)} creators due "
              f"(old rule: all {len(handles)}) -- {why['expected']} expecting a "
              f"new reel, {why['ceiling']} at the {revisit_bounds()[1]:g}-day "
              f"ceiling, {why['new']} never harvested")

    # Geocoding and contacts are pipeline stages now, so status should say
    # how far along they are -- "what is ready to publish" is mostly this.
    todo = len(db.places_to_geocode(conn))
    done = conn.execute("SELECT COUNT(*) FROM places").fetchone()[0]
    got = conn.execute("SELECT COUNT(*) FROM places WHERE lat IS NOT NULL").fetchone()[0]
    print(f"\nplaces: {done + todo} distinct restaurants")
    print(f"  geocoded:     {got}")
    if got:
        prec = ", ".join(f"{r[0]} {r[1]}" for r in conn.execute(
            "SELECT precision, COUNT(*) FROM places WHERE lat IS NOT NULL "
            "GROUP BY precision ORDER BY 2 DESC"))
        print(f"                ({prec})")
    for flag, n in conn.execute(
            "SELECT flag, COUNT(*) FROM places WHERE lat IS NULL AND flag IS NOT NULL "
            "GROUP BY flag ORDER BY 2 DESC"):
        print(f"  {flag + ':':<13} {n}")
    print(f"  not yet tried: {todo}   <- `ingest geocode` covers these")

    eligible = conn.execute(
        "SELECT COUNT(*) FROM places WHERE lat IS NOT NULL "
        "AND precision IN ('poi','rooftop') AND street_address != ''").fetchone()[0]
    looked = conn.execute(
        "SELECT COUNT(*) FROM places WHERE contacts_at IS NOT NULL").fetchone()[0]
    withc = conn.execute(
        "SELECT COUNT(*) FROM places WHERE tel != '' OR web != ''").fetchone()[0]
    print(f"contacts: {looked} of {eligible} exact-address places looked up, "
          f"{withc} have details")

    # The number that actually answers "how much of the demo is real": how
    # many reviews point at a restaurant we can put on a map.
    mapped = conn.execute(
        """SELECT COUNT(*) FROM mentions m
             JOIN extractions e ON e.id = m.extraction_id
             JOIN places p ON p.place_key = place_key(m.restaurant_name, m.city)
            WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)
              AND p.lat IS NOT NULL""").fetchone()[0]
    total_m = conn.execute(
        """SELECT COUNT(*) FROM mentions m JOIN extractions e ON e.id = m.extraction_id
            WHERE e.id = (SELECT MAX(id) FROM extractions WHERE post_id = e.post_id)"""
    ).fetchone()[0]
    print(f"\nmap-ready: {mapped} of {total_m} mentions point at a geocoded place")


def main() -> None:
    load_dotenv()  # pulls ANTHROPIC_API_KEY from .env
    default_browser = os.environ.get("COOKIES_BROWSER", "chrome")

    parser = argparse.ArgumentParser(prog="ingest",
                                     description="Instagram Reel -> SQLite pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("url", help="process one reel end to end")
    p.add_argument("url")
    p.add_argument("--browser", default=default_browser,
                   help="ignored: reels are fetched in the anonymous browser "
                        "profile; kept so old commands still parse")

    p = sub.add_parser("batch", help="process a file of URLs, one per line")
    p.add_argument("file")
    p.add_argument("--force", action="store_true",
                   help="redo URLs already ingested with status ok")
    p.add_argument("--browser", default=default_browser,
                   help="ignored: reels are fetched in the anonymous browser "
                        "profile; kept so old commands still parse")

    p = sub.add_parser("extract-batch",
                       help="submit queued reels to the Batch API and store finished results")
    p.add_argument("--drain", action="store_true",
                   help="keep going until the queue is empty (or --timeout)")
    p.add_argument("--timeout", type=int, default=3600, help="seconds, with --drain")

    p = sub.add_parser("place-dupes",
                       help="have Claude judge look-alike places in one city (site's place_merges.tsv)")
    p.add_argument("--site", default=str(Path(__file__).resolve().parent.parent.parent / "nomnom-publish"),
                   help="the site repo (default: ../nomnom-publish)")
    p.add_argument("--limit", type=int, help="judge at most N pairs this run")
    p.add_argument("--dry-run", action="store_true", help="list the pairs, ask nothing")

    p = sub.add_parser("usage", help="Claude API spend by kind and model, from api_calls")
    p.add_argument("--days", type=int, default=7)

    p = sub.add_parser("reextract", help="re-run extraction over stored transcripts")
    p.add_argument("--post-id", type=int, help="re-extract a single post by id")
    p.add_argument("--failed", action="store_true",
                   help="only posts whose extraction failed (API outage, "
                        "lapsed credits, truncated response)")
    p.add_argument("--missing", action="store_true",
                   help="only posts that have no extraction at all")
    p.add_argument("--off-map", metavar="PLACES_JSON",
                   help="only posts the site's built index does not show -- "
                        "recategorize them with the current model")
    p.add_argument("--batch", action="store_true",
                   help="through the Batch API, at half price (results within the hour)")

    sub.add_parser("status", help="counts by status, low_content, extraction coverage")

    p = sub.add_parser("geocode",
                       help="resolve distinct restaurants to coordinates "
                            "(ArcGIS; rejects centroids and bad matches)")
    p.add_argument("--limit", type=int, help="only do the first N (most-reviewed first)")
    p.add_argument("--redo", action="store_true",
                   help="re-resolve places already resolved")
    p.add_argument("--sleep", type=float, default=1.1,
                   help="seconds between requests (default: %(default)s)")
    p.add_argument("--metro-limit", type=int, default=300,
                   help="places with no city to ask the geocoder about in their "
                        "creator's metro, at most, this run (default: %(default)s; "
                        "each is asked once)")

    p = sub.add_parser("contacts",
                       help="phone/website from OpenStreetMap for exact-address "
                            "places only; sparse by design")
    p.add_argument("--limit", type=int, help="only do the first N")
    p.add_argument("--sleep", type=float, default=1.05,
                   help="seconds between requests; Nominatim's policy is 1/sec")

    p = sub.add_parser("shrink",
                       help="re-encode already-downloaded videos to the stored "
                            "height (new ones are shrunk at fetch time)")
    p.add_argument("--limit", type=int, help="only do the first N")
    p.add_argument("--dry-run", action="store_true",
                   help="report how much is oversized without re-encoding")
    p.add_argument("--all", action="store_true",
                   help="probe every video, not just ones newer than the last sweep")

    p = sub.add_parser("frames",
                       help="transcribe with timestamps and pick a frame per "
                            "dish; with --archive, also the archive that lets "
                            "prune --videos delete the video")
    p.add_argument("--limit", type=int, help="only do the first N")
    p.add_argument("--post-id", type=int, help="just this post")
    p.add_argument("--force", action="store_true",
                   help="redo posts that already have frames")
    p.add_argument("--model",
                   help="override FRAMES_MODEL for this run, e.g. claude-opus-5-5")
    p.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"),
                   help="override FRAMES_EFFORT for this run")
    p.add_argument("--archive", action="store_true",
                   help="also write the archive (every second as HEVC, plus "
                        "the audio; ~29%% of the video). prune --videos "
                        "--archive builds them as it deletes, so this is only "
                        "for archiving ahead of time")
    p.add_argument("--published", metavar="PLACES_JSON",
                   help="the site's built index -- do exactly the reels it "
                        "publishes. More inclusive than the local geocoded "
                        "test, which misses places the site resolves by ZIP "
                        "or city centroid")
    p.add_argument("--all", action="store_true",
                   help="include reels that do not reach the map. One model "
                        "call each and nowhere to show the result, so this is "
                        "opt-in; unmapped reels keep their video and wait")

    p = sub.add_parser("frames-sheet",
                       help="one HTML page comparing runs' picks side by side "
                            "(use: ingest frames-sheet a.db:a/frames b.db:b/frames)")
    p.add_argument("specs", nargs="+", metavar="DB:DIR",
                   help="one <db path>:<frames dir> per run being compared")
    p.add_argument("--out", default="frames-sheet.html",
                   help="where to write the page (default frames-sheet.html)")

    p = sub.add_parser("prune-urls",
                       help="cap each creator's pending backlog at its newest N reels")
    p.add_argument("file", nargs="?", default="urls.txt")
    p.add_argument("--keep", type=int, default=50)
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("prune",
                       help="delete transcribed reels' .wav files; with "
                            "--videos, delete videos that have given up "
                            "everything (see `ingest frames` first)")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would be freed without deleting anything")
    p.add_argument("--videos", action="store_true",
                   help="delete the videos themselves, each once its archive "
                        "reads back whole. IRREVERSIBLE -- back up reels.db, "
                        "media/archive/ and media/frames/ off this machine")
    p.add_argument("--archive", action="store_true",
                   help="with --videos: build the archive for any reel that is "
                        "otherwise ready, then delete its video -- one reel at "
                        "a time, so space frees as it goes")
    p.add_argument("--published", metavar="PLACES_JSON",
                   help="with --videos: the site's built index. Only reels on "
                        "it must have their dish frames before the video goes; "
                        "a reel off the map can be framed from its archive later")

    p = sub.add_parser("slim-metadata",
                       help="drop the bulky parts of stored raw_metadata and "
                            "fill the v16 columns from it; safe beside a live run")
    p.add_argument("--dry-run", action="store_true",
                   help="report how much would be freed without rewriting anything")
    p.add_argument("--batch", type=int, default=200,
                   help="rows per committed transaction (default 200)")
    p.add_argument("--vacuum", action="store_true",
                   help="then VACUUM, so the file itself shrinks. Needs about "
                        "twice the remaining data free, and holds the database "
                        "while it runs -- do it while `ingest run` sleeps")

    sub.add_parser("export",
                   help="TSV for the validation tracker's T1_Extraction tab "
                        "(use: ingest export | pbcopy, then paste into the sheet)")

    sub.add_parser("export-verdicts",
                   help="TSV for the validation tracker's T1b_Verdicts tab "
                        "(use: ingest export-verdicts | pbcopy, then paste into the sheet)")

    sub.add_parser("export-lists",
                   help="TSV for the validation tracker's T1c_Lists tab "
                        "(use: ingest export-lists | pbcopy, then paste into the sheet)")

    sub.add_parser("export-places",
                   help="geocoded places as TSV in the nomnom prototype's "
                        "geo_resolved.tsv shape (use: ingest export-places > geo.tsv)")

    p = sub.add_parser("export-roster",
                       help="creators with enough mapped places to publish "
                            "(use: ingest export-roster > site/creators.txt)")
    p.add_argument("--from", dest="roster_file", default="creators.txt",
                   help="roster to filter (default: %(default)s)")
    p.add_argument("--min-places", type=int, default=20,
                   help="geocoded places a creator needs (default: %(default)s)")

    p = sub.add_parser("export-names",
                       help="creator display names as the site's META entries "
                            "(use: ingest export-names)")
    p.add_argument("--from", dest="roster_file", default="creators.txt",
                   help="roster to limit to (default: %(default)s)")
    p.add_argument("--all", action="store_true",
                   help="every handle seen, including collab and tagged "
                        "accounts the site never indexes")

    p = sub.add_parser("export-json",
                       help="full dataset as JSON, one object per restaurant "
                            "mention (use: ingest export-json > demo.json)")
    p.add_argument("--types",
                   help="comma-separated content_type filter (default: "
                        + ",".join(DEFAULT_TYPES) + "). Pass 'all' to include "
                        "home_cooking and other too. Posts extracted before "
                        "content_type existed are NULL and match no filter — "
                        "run reextract to classify them")

    p = sub.add_parser("run",
                       help="collect and fetch in alternating bouts "
                            "(what the scheduled run uses)")
    p.add_argument("--from", dest="from_file", default="creators.txt",
                   help="file of usernames, one per line (default: %(default)s)")
    p.add_argument("--urls", default="urls.txt",
                   help="file collected URLs accumulate in (default: %(default)s)")
    p.add_argument("--browser", default=default_browser,
                   help="browser to read Instagram cookies from (default: %(default)s)")
    p.add_argument("--deep", action="store_true",
                   help="ignore the catch-up watermark and scroll every "
                        "creator to the limit (backfill older reels)")
    p.add_argument("--published", metavar="PLACES_JSON", default=str(default_published()),
                   help="the site's built index, whose reels' embed pages the "
                        "bouts check (default: %(default)s)")

    p = sub.add_parser("embeds",
                       help="check whether Instagram's embed of each published "
                            "reel carries its video (ingest/embeds.py); the "
                            "daily run also does a few per bout")
    p.add_argument("--published", metavar="PLACES_JSON", default=str(default_published()),
                   help="the site's built index (default: %(default)s)")
    p.add_argument("--limit", type=int, default=100,
                   help="at most this many now, never past EMBEDS_PER_DAY "
                        "(default: %(default)s)")

    p = sub.add_parser("add",
                       help="add creator handles to creators.txt, then commit "
                            "and push so the collecting machine picks them up")
    p.add_argument("handles", nargs="+", help="Instagram usernames, without the @")
    p.add_argument("--no-push", action="store_true",
                   help="update creators.txt but don't commit or push")

    p = sub.add_parser("site-logos",
                       help="give site creators without a logo their discovery avatar")
    p.add_argument("roster", help="the site's creators.txt")
    p.add_argument("logos", help="the site's src/logos directory")
    p.add_argument("--fetch", action="store_true",
                   help="fetch profile photos (logged-out browser) for any still missing")

    p = sub.add_parser("avatars",
                       help="save creators' public profile photos to media/avatars/ "
                            "(logged-out browser)")
    p.add_argument("handles", nargs="+")
    p.add_argument("--force", action="store_true", help="refetch ones already saved")

    p = sub.add_parser("site-selftest",
                       help="serve a built site dir over HTTP and run its #selftest; "
                            "exit 1 unless it passes")
    p.add_argument("dir", help="the built site folder (nomnom's site/)")
    p.add_argument("--timeout", type=float, default=300)

    sub.add_parser("login",
                   help="sign in to Instagram once in the collect window; the "
                        "session persists in .pw-profile/ so nothing is borrowed")

    p = sub.add_parser("collect",
                       help="scroll creators' reels tabs in a real browser and "
                            "print every reel URL (use: ingest collect handle "
                            "[handle ...] >> urls.txt)")
    p.add_argument("handles", nargs="*", default=[],
                   help="Instagram usernames, without the @")
    p.add_argument("--from", dest="from_file",
                   help="file of usernames, one per line (# comments allowed)")
    p.add_argument("--limit", type=int,
                   help="force newest N reels per creator, overriding the "
                        "automatic choice (newest FIRST_RUN_LIMIT for a creator never "
                        "harvested, otherwise scroll only until reaching "
                        "reels already in the database)")
    p.add_argument("--browser", default=default_browser,
                   help="borrow the Instagram login from this browser's cookies "
                        "(default: %(default)s); --browser '' to skip and use "
                        "the collect window's own session")
    p.add_argument("--deep", action="store_true",
                   help="ignore the catch-up watermark and scroll every "
                        "creator to the limit -- for backfilling reels older "
                        "than the first pass reached")

    p = sub.add_parser("discover",
                       help="creator discovery stage 1+2: web-search a metro for "
                            "food reviewers and prefilter (no Instagram traffic)")
    p.add_argument("city", help=f"metro slug: {', '.join(discover.CITIES)}")
    p.add_argument("--angles", default="press,reddit,trust",
                   help="comma-separated search angles (default: %(default)s)")

    p = sub.add_parser("profiles",
                       help="creator discovery stage 3: load each candidate's "
                            "profile in a real browser, save bio/posts/avatar "
                            "(paced; person hours only)")
    p.add_argument("city")
    p.add_argument("--limit", type=int, help="stop after N profiles this sitting")
    p.add_argument("--browser", default=default_browser,
                   help="borrow the Instagram login from this browser's cookies "
                        "(default: %(default)s)")
    p.add_argument("--retry", action="store_true",
                   help="also revisit candidates whose profile failed to load")

    p = sub.add_parser("score",
                       help="creator discovery stage 4+5: score fetched profiles, "
                            "rank, and write the review sheet review-<city>.html")
    p.add_argument("city")

    p = sub.add_parser("keep",
                       help="creator discovery stage 5: keep the ticked candidates "
                            "(the review sheet composes this command)")
    p.add_argument("city")
    p.add_argument("handles", nargs="*")
    p.add_argument("--top", type=int, metavar="N",
                   help="keep the N best ranked instead of naming them "
                        "(the review sheet's order)")
    p.add_argument("--no-push", action="store_true",
                   help="update creators.txt but don't commit or push")

    args = parser.parse_args()
    conn = db.connect()
    try:
        if args.cmd == "url":
            with reelpage.anon_page() as page:
                process_url(conn, args.url, page)
        elif args.cmd == "batch":
            cmd_batch(conn, args.file, args.force)
        elif args.cmd == "extract-batch":
            say_ = lambda m: print(m, flush=True)
            if args.drain:
                q, s = extract_batch.drain(conn, timeout_s=args.timeout, say=say_)
            else:
                extract_batch.tick(conn, say=say_)
                q, s = extract_batch.counts(conn)
            print(f"extraction queue: {q} unsubmitted, {s} running")
        elif args.cmd == "place-dupes":
            cmd_place_dupes(args.site, args.limit, args.dry_run)
        elif args.cmd == "usage":
            print(usage.summary(args.days))
        elif args.cmd == "reextract":
            cmd_reextract(conn, args.post_id, args.failed, args.missing,
                          args.off_map, args.batch)
        elif args.cmd == "status":
            cmd_status(conn)
        elif args.cmd == "geocode":
            cmd_geocode(conn, args.limit, args.redo, args.sleep, args.metro_limit)
        elif args.cmd == "contacts":
            cmd_contacts(conn, args.limit, args.sleep)
        elif args.cmd == "shrink":
            cmd_shrink(conn, args.limit, args.dry_run, args.all)
        elif args.cmd == "frames":
            cmd_frames(conn, args.limit, args.post_id, args.force, args.model,
                       args.all, args.published, args.archive, args.effort)
        elif args.cmd == "frames-sheet":
            cmd_frames_sheet(conn, args.specs, args.out)
        elif args.cmd == "prune":
            cmd_prune(conn, args.dry_run, args.videos, args.published, args.archive)
        elif args.cmd == "prune-urls":
            prune_urls(conn, args.file, args.keep, args.dry_run)
        elif args.cmd == "slim-metadata":
            cmd_slim_metadata(conn, args.dry_run, args.batch, args.vacuum)
        elif args.cmd == "export":
            cmd_export(conn)
        elif args.cmd == "export-verdicts":
            cmd_export_verdicts(conn)
        elif args.cmd == "export-lists":
            cmd_export_lists(conn)
        elif args.cmd == "export-places":
            cmd_export_places(conn)
        elif args.cmd == "export-roster":
            cmd_export_roster(conn, args.roster_file, args.min_places)
        elif args.cmd == "export-names":
            cmd_export_names(conn, args.roster_file, args.all)
        elif args.cmd == "export-json":
            cmd_export_json(conn, args.types)
        elif args.cmd == "add":
            cmd_add(conn, args.handles, not args.no_push)
        elif args.cmd == "run":
            cmd_run(conn, args.from_file, args.urls, args.browser, args.published)
        elif args.cmd == "embeds":
            cmd_embeds(conn, args.published, args.limit)
        elif args.cmd == "site-logos":
            copied, missing = fill_site_logos(conn, Path(args.roster), Path(args.logos))
            if missing and args.fetch:
                got = fetch_avatars(missing)
                print("profile photos fetched: " + ", ".join(f"{h} {r}" for h, r in got.items()))
                more, missing = fill_site_logos(conn, Path(args.roster), Path(args.logos))
                copied += more
            if copied:
                print(f"logos from avatars: {' '.join(copied)}")
        elif args.cmd == "avatars":
            for h, result in fetch_avatars([h.lstrip("@") for h in args.handles],
                                           force=args.force).items():
                print(f"@{h}: {result}")
        elif args.cmd == "site-selftest":
            from . import sitecheck
            ok, line = sitecheck.selftest(Path(args.dir), args.timeout)
            print(line or "no verdict")
            sys.exit(0 if ok else 1)
        elif args.cmd == "login":
            sys.exit(0 if collect.login() else 1)
        elif args.cmd == "collect":
            cmd_collect(conn, args.handles, args.from_file, args.limit,
                        args.browser, args.deep)
        elif args.cmd == "discover":
            cmd_discover(conn, args.city, args.angles.split(","))
        elif args.cmd == "profiles":
            cmd_profiles(conn, args.city, args.browser, args.limit, args.retry)
        elif args.cmd == "score":
            cmd_score(conn, args.city)
        elif args.cmd == "keep":
            handles = (top_ranked(conn, args.city, args.top) if args.top
                       else args.handles)
            if not handles:
                raise SystemExit(f"[{args.city}] nothing to keep"
                                 + (" -- no ranked candidates" if args.top else
                                    " -- name handles or pass --top N"))
            cmd_keep(conn, args.city, handles, not args.no_push)
    finally:
        conn.close()
