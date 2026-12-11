# helpers/image_processor.py
#
# Image phash and thumbnail batches (generate_image_phash / generate_image_thumbnails).
#
# A batch is image_batch_size work units from image_discovery (galleries, and
# groups of images that are in no gallery). The main process claims each
# gallery, fetches its images and queues one job per image file; a pool of
# worker processes (helpers/image_hash.process_image) reads the file — straight
# out of the zip for zip galleries — and computes the phash and/or writes the
# thumbnail. When all jobs of a unit are done, its phashes are stored in a few
# batched requests, failed images are error-tagged and the gallery is released.
#
# Worker processes, not threads: hashing is CPU-bound Python/numpy. Large
# images use more memory, so a job counts as one slot per BIG_IMAGE_PIXELS
# (a 100 MP image takes 3 of the pool's slots).

import os
import shutil
import subprocess
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor, FIRST_COMPLETED, wait as wait_futures
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from itertools import islice
import multiprocessing

import config
from helpers import ffmpeg_utils, image_discovery, image_hash, thumb_stage, thumb_todo
from helpers.ffmpeg_utils import shutdown_event
from helpers.paths import translate_path
from helpers.statistics import image_stats
from helpers.stash_utils import (
    claim_gallery, release_gallery, release_galleries, set_phashes, tag_images_error, media_error_tag,
    release_stale_gallery_claims,
)

BIG_IMAGE_PIXELS = 40_000_000
MEMORY_PER_WORKER_MB = 1536


# Nodes that meet in the same stretch of the library keep meeting: each skips the
# galleries the others hold and takes the next free one. When at least half of a
# batch's galleries (and at least CROWDED_MIN) are held by other nodes or were finished
# by them since the search listed them, the node starts
# again at a new random place (sql discovery only: a jump is one query there, while a
# scan would start reading the library over). At most MAX_JUMPS times per run, so near
# the end, when only claimed galleries are left, the pass still finishes.
CROWDED_MIN = 5
MAX_JUMPS = 100


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def stage_path():
    """image_thumbnail_stage_path, or thumbnail-stage/ in the project folder."""
    return config.image_thumbnail_stage_path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "thumbnail-stage")


def images_enabled():
    return bool(config.generate_image_phash or config.generate_image_thumbnails)


def worker_count():
    """image_workers, or CPU cores - 1 limited to one worker per 1.5 GB of available memory."""
    if config.image_workers:
        return max(1, int(config.image_workers))
    workers = max(1, (os.cpu_count() or 1) - 1)
    memory = ffmpeg_utils.available_memory_mb()
    if memory:
        workers = max(1, min(workers, memory[0] // MEMORY_PER_WORKER_MB))
    return workers


FREE_SPACE_CHECK_SECONDS = 60


def free_gb(path):
    """Free space in GB on the filesystem holding `path` (or its nearest existing parent)."""
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return shutil.disk_usage(path).free / 1024 ** 3


_go_helper_checked = {}


def go_helper_version(binary=None):
    """
    The Go helper's version line, or (None, reason) when it is missing or does not
    run on this machine (e.g. the Linux binary on ARM or macOS). Checked once per path.
    Returns (version, None) or (None, reason).
    """
    binary = os.path.abspath(binary or config.image_phash_go_binary)
    if binary not in _go_helper_checked:
        if not os.path.isfile(binary):
            found = (None, f"not found: {binary}")
        else:
            try:
                done = subprocess.run([binary, "-version"], capture_output=True, text=True, timeout=10)
                if done.returncode == 0 and done.stdout.startswith("imagephash "):
                    found = (done.stdout.strip(), None)
                else:
                    found = (None, f"{binary}: {(done.stderr or done.stdout).strip()[:200] or 'no version'}")
            except (OSError, subprocess.TimeoutExpired) as e:
                found = (None, f"{binary}: {e}")
        _go_helper_checked[binary] = found
    return _go_helper_checked[binary]


def phash_backend():
    """
    The image phash backend this run uses: "go" or "python". image_phash_backend
    "auto" (the default) means the Go helper when it runs here and image_fast_decode
    is off, else Python.
    """
    setting = str(config.image_phash_backend or "auto").strip().lower()
    if setting == "auto":
        if config.image_fast_decode:
            return "python"
        return "go" if go_helper_version()[0] else "python"
    return "go" if setting == "go" else "python"


def job_payload(job):
    """What a worker process needs for a job: local paths instead of Stash paths."""
    go = phash_backend() == "go"
    payload = {"image_id": job["image_id"], "file_id": job["file_id"], "phash": job["phash"],
               "thumb_path": job["thumb_path"],
               "fast": bool(config.image_fast_decode) and not go,
               "backend": "go" if go else "python",
               "go_binary": os.path.abspath(config.image_phash_go_binary) if go else None,
               "dry_run": bool(config.dry_run),
               "zip_path": None, "member": None, "file_path": None}
    zip_stash = job.get("zip_stash_path")
    if zip_stash and job["stash_path"].startswith(zip_stash):
        payload["zip_path"] = translate_path(zip_stash)
        payload["member"] = job["stash_path"][len(zip_stash):].lstrip("/\\")
    else:
        payload["file_path"] = translate_path(job["stash_path"])
    return payload


class _Unit:
    def __init__(self, kind, key, jobs):
        self.kind, self.key, self.jobs = kind, key, jobs
        self.results = []
        self.started = None          # set when its first image goes to a worker
        self.finished = False

    @property
    def remaining(self):
        return len(self.jobs) - len(self.results)

    def label(self):
        if self.kind == "gallery":
            return f"Gallery {self.key}"
        name = os.path.basename(self.key.rstrip("/\\")) or self.key
        return f"Loose images in {name}"

    def where(self):
        """The gallery's zip or folder name, from its first image."""
        if not self.jobs:
            return ""
        job = self.jobs[0]
        place = job.get("zip_stash_path") or os.path.dirname(job["stash_path"])
        return os.path.basename(place.rstrip("/\\")) or place


class ImageWork:
    """Image batches for one run; used by --images and by normal runs (image_order)."""

    def __init__(self, executor_factory=None):
        self.want_phash = bool(config.generate_image_phash)
        self.thumb_root = config.image_thumbnail_path if config.generate_image_thumbnails else None
        self.units = None
        self.exhausted = False
        self._bar = None             # tqdm progress bar while a batch runs with --verbose
        self._executor = None
        self._executor_factory = executor_factory
        self._stale_checked = False
        self._jumps = 0              # restarts at a new place after crowded batches (MAX_JUMPS)
        self._claims = (0, 0)        # last batch: (galleries held by other nodes, galleries found)
        self._space_checked_at = None
        self._pending = None         # (unit, job) not yet sent to a worker, while a batch runs
        self._stage = None           # thumb_stage.ThumbStage for the run (image_thumbnail_stage)
        self._todo = None            # thumb_todo.Todo for a thumbnail-only run with a to-do list
        self.capacity = worker_count()

    # ── pool ──────────────────────────────────
    def _pool(self):
        if self._executor is None:
            if self._executor_factory:
                self._executor = self._executor_factory(self.capacity)
            else:
                # spawn everywhere: the main process has threads (claim heartbeat), and
                # fork with threads is unsafe; Python 3.14 no longer forks by default anyway
                self._executor = ProcessPoolExecutor(
                    max_workers=self.capacity, mp_context=multiprocessing.get_context("spawn"),
                    initializer=image_hash.worker_init, initargs=(os.getpid(),))
        return self._executor

    def _stop_pool(self):
        if self._executor is not None:
            self._executor.shutdown(wait=not shutdown_event.is_set(), cancel_futures=True)
            self._executor = None

    def close(self):
        """End of the run: stop the workers, then move the thumbnail stage (if any)."""
        self._stop_pool()
        if self._todo is not None:
            self._todo = None
            image_discovery.thumbnail_todo = None
        if self._stage is not None:
            stage, self._stage = self._stage, None
            image_discovery.skip_thumbnail_check = False
            if shutdown_event.is_set():
                print(f"[{_now()}] 📤 Moving the staged thumbnails to the share before exiting "
                      f"(press Ctrl+C again to leave them for the next start)...")
            try:
                stage.finish()
            finally:
                stage.close()

    # ── thumbnail to-do list ──────────────────
    def _open_todo(self):
        """A thumbnail-only run takes its work from the to-do list when there is a complete one."""
        if self.want_phash or not self.thumb_root or not config.image_thumbnail_todo:
            return
        folder = thumb_todo.todo_dir(self.thumb_root)
        if not thumb_todo.Todo.available(folder):
            print(f"ℹ️ No thumbnail to-do list in {folder}: looking for missing thumbnails by scanning the "
                  f"library (slow on a large NAS). --find-missing-thumbnails makes the list.")
            return
        start = time.monotonic()
        self._todo = thumb_todo.Todo(folder)
        image_discovery.thumbnail_todo = self._todo
        print(f"📋 Thumbnail to-do list: {len(self._todo)} image(s), {self._todo.remaining()} not done yet "
              f"(loaded in {time.monotonic() - start:.0f}s from {folder})")

    # ── thumbnail stage ───────────────────────
    def _open_stage(self):
        """At the first batch: the thumbnail stage, and anything an earlier run left in it moved now."""
        if not (config.image_thumbnail_stage and self.thumb_root) or config.dry_run:
            return
        try:
            self._stage = thumb_stage.ThumbStage(
                stage_path(), self.thumb_root, config.image_thumbnail_stage_gb,
                # With phashes, a gallery waits for its move: move at least every N minutes.
                # Thumbnails only: move when the stage is full (and at the end of the run).
                config.image_thumbnail_stage_minutes if self.want_phash else 0,
                config.image_thumbnail_move_threads,
                store=set_phashes, release=release_galleries)
        except (OSError, RuntimeError) as e:
            print(f"⚠️ Thumbnail stage off for this run: {e}. Thumbnails are written straight to the share.")
            return
        image_discovery.skip_thumbnail_check = True
        print(f"📥 Thumbnails are staged in {self._stage.root} and moved to the share in folder order ("
              + (f"every {config.image_thumbnail_stage_minutes:g} min or " if self.want_phash else "")
              + f"{config.image_thumbnail_stage_gb:g} GB, and at the end of the run)")
        self._stage.recover()

    def _stage_upkeep(self):
        """After a batch: start a move when the stage is due; wait while moves fall far behind."""
        stage = self._stage
        if stage is None:
            return
        if stage.due() and stage.start_move():
            return
        if stage.backlogged():
            print(f"[{_now()}] ⏸️ Waiting for the thumbnail move to catch up "
                  f"({stage.bytes / 1024 ** 3:.1f} GB staged since it started)...")
            while not stage.wait(1):
                if shutdown_event.is_set():
                    return

    # ── batches ───────────────────────────────
    def run_batch(self):
        """
        Process the next batch. Returns True when work was found, False when the
        pass over the library is finished. Stash errors while looking for work
        are raised (the caller backs off); the scan then restarts at a new place.
        """
        if self.thumb_root:
            self._thumbs_have_room(force=True)
        if self.exhausted:
            return False
        if not self._stale_checked:
            self._stale_checked = True
            try:
                release_stale_gallery_claims()
            except ffmpeg_utils.ShutdownRequested:
                raise
            except Exception as e:
                print(f"⚠️ Could not check for stale gallery claims: {e}")
            self._open_todo()
            self._open_stage()
        if self.units is None and not self._jumps:
            print("🖼️ Looking for images needing "
                  + " and ".join(n for n, on in (("a phash", self.want_phash), ("a thumbnail", self.thumb_root)) if on)
                  + "...")
        if self.units is None:
            self.units = image_discovery.iter_work_units(self.want_phash, self.thumb_root)
        try:
            found = list(islice(self.units, config.image_batch_size))
        except Exception:
            self.units = None
            raise
        if not found:
            self.exhausted = True
            print("✅ No image work left.")
            return False
        self._process(found)
        self._jump_if_crowded()
        self._stage_upkeep()
        return True

    def _jump_if_crowded(self):
        taken, galleries = self._claims
        if (image_discovery.mode != "sql" or taken < CROWDED_MIN or taken * 2 < galleries
                or self._jumps >= MAX_JUMPS or self.units is None or shutdown_event.is_set()):
            return
        self._jumps += 1
        self.units = None
        print(f"[{_now()}] 🔀 {taken} of {galleries} galleries were being done or just done by other nodes: "
              f"moving to a new place in the library ({self._jumps}/{MAX_JUMPS} this run)")

    def _prepare(self, found):
        """Claim galleries and collect their jobs. Returns the units that have work."""
        units = []
        taken = 0
        self._claims = (0, sum(1 for kind, _, _ in found if kind == "gallery"))
        for kind, key, jobs in found:
            if shutdown_event.is_set():
                break
            if kind == "gallery" and self._stage is not None and self._stage.holds(key):
                continue                         # ours, waiting in the thumbnail stage
            if kind == "gallery" and self._todo is not None and self._todo.is_done(key):
                continue                         # another node made its thumbnails meanwhile
            if kind == "gallery":
                try:
                    if not claim_gallery(key):
                        taken += 1
                        self._claims = (taken, self._claims[1])
                        print(f"[{_now()}] ⏭️ Gallery {key} is already being processed by another node. Skipping.")
                        continue
                except ffmpeg_utils.ShutdownRequested:
                    raise
                except Exception as e:
                    print(f"[{_now()}] ⚠️ Could not claim gallery {key}: {e}. Skipping it for now.")
                    continue
                try:
                    jobs = image_discovery.gallery_jobs(key, self.want_phash, self.thumb_root)
                except Exception as e:
                    print(f"[{_now()}] ⚠️ Could not read gallery {key}: {e}. Skipping it for now.")
                    release_gallery(key)
                    continue
                if not jobs:
                    release_gallery(key)     # another node finished it meanwhile
                    taken += 1
                    self._claims = (taken, self._claims[1])
                    continue
            units.append(_Unit(kind, key, jobs))
        return units

    def _process(self, found):
        units = self._prepare(found)
        total = sum(len(u.jobs) for u in units)
        image_stats.start_batch(total)
        if not units:
            print("📦 Image batch: nothing left to do in these galleries.")
            return
        print(f"[{_now()}] 📦 Image batch: {len(units)} galler{'y' if len(units) == 1 else 'ies'}/groups, "
              f"{total} image file(s), {self.capacity} worker process(es)")
        pending = deque((unit, job) for unit in units for job in unit.jobs)
        self._pending, self._units = pending, units
        running = {}
        in_use = 0
        if config.verbose:
            from tqdm import tqdm
            self._bar = tqdm(total=total, desc="🖼️ Images", unit="img", dynamic_ncols=True, leave=True)
        try:
            while (pending or running) and not shutdown_event.is_set():
                if self.thumb_root:
                    self._thumbs_have_room()
                while pending and (not running or in_use + self._slots(pending[0][1]) <= self.capacity):
                    unit, job = pending.popleft()
                    job["sent"] = True
                    if unit.started is None:
                        unit.started = time.monotonic()
                        self._say(f"[{_now()}] ▶️ {unit.label()}"
                                  + (f" ({unit.where()})" if unit.kind == "gallery" else "")
                                  + f": {len(unit.jobs)} image file(s)")
                    payload = job_payload(job)
                    if self._stage is not None and payload["thumb_path"]:
                        payload["thumb_path"] = self._stage.local_path(payload["thumb_path"])
                    try:
                        future = self._pool().submit(image_hash.process_image, payload)
                    except BrokenProcessPool:
                        self._executor = None      # a worker died since the last submit: new workers
                        future = self._pool().submit(image_hash.process_image, payload)
                    running[future] = (unit, job)
                    in_use += self._slots(job)
                done, _ = wait_futures(list(running), timeout=0.5, return_when=FIRST_COMPLETED)
                for future in done:
                    unit, job = running.pop(future)
                    in_use -= self._slots(job)
                    result = self._result(future, job)
                    unit.results.append(result)
                    if result.get("thumb") == "no-space" and self.thumb_root:
                        self._stop_thumbnails(f"the disk holding {self.thumb_root} is full")
                    if self._bar is not None:
                        self._bar.update(1)
                        self._bar.set_postfix_str(f"{unit.label()} {len(unit.results)}/{len(unit.jobs)}")
                    if unit.remaining == 0:
                        self._finish(unit)
        finally:
            if shutdown_event.is_set() or running:
                print("🛑 Stopping image work...")
                for future in running:
                    future.cancel()
                # Only the workers: the thumbnail stage must still take these units below;
                # the run's close() moves it
                self._stop_pool()
            # Store what was done and release every claim, also after a shutdown
            for unit in units:
                if not unit.finished:
                    self._finish(unit)
            if self._bar is not None:
                self._bar.close()
                self._bar = None
            self._pending = self._units = None
            print(image_stats.get_summary())

    # ── free space for thumbnails ─────────────
    def _thumbs_have_room(self, force=False):
        """
        Check free space where thumbnails go, at most once a minute (or now, with
        force). Below image_thumbnail_min_free_gb, thumbnails stop for this run.
        """
        now = time.monotonic()
        if not force and self._space_checked_at is not None and now - self._space_checked_at < FREE_SPACE_CHECK_SECONDS:
            return True
        self._space_checked_at = now
        limit = config.image_thumbnail_min_free_gb or 0
        if limit <= 0:
            return True
        try:
            free = free_gb(self.thumb_root)
        except OSError as e:
            print(f"⚠️ Could not check free space for {self.thumb_root}: {e}")
            return True
        if free >= limit:
            return True
        self._stop_thumbnails(f"only {free:.1f} GB is free for {self.thumb_root} "
                              f"(image_thumbnail_min_free_gb = {limit})")
        return False

    def _stop_thumbnails(self, reason):
        """No more thumbnails this run; phashes carry on. Nothing is error-tagged for it."""
        self.thumb_root = None
        self._say(f"[{_now()}] ⚠️ Image thumbnails stopped for this run: {reason}."
                  + (" Image phashes continue." if self.want_phash else ""))
        # The scan was looking for thumbnail work too: start a phash-only scan
        self.units = None
        if not self.want_phash:
            self.exhausted = True
        if self._pending is None:
            return
        # Jobs not yet sent lose their thumbnail; those left with nothing to do are dropped
        for _, job in self._pending:
            job["thumb_path"] = None
        kept = [(u, j) for u, j in self._pending if j["phash"]]
        self._pending.clear()
        self._pending.extend(kept)
        for unit in self._units:
            unit.jobs = [j for j in unit.jobs if j.get("sent") or j["phash"]]
            if not unit.finished and unit.remaining == 0:
                self._finish(unit)
        if self._bar is not None:
            self._bar.total = sum(len(u.jobs) for u in self._units)
            self._bar.refresh()

    def _say(self, message):
        """Print without breaking the progress bar (--verbose)."""
        if self._bar is not None:
            self._bar.write(message)
        else:
            print(message)

    def _slots(self, job):
        return min(self.capacity, 1 + job["pixels"] // BIG_IMAGE_PIXELS)

    def _result(self, future, job):
        try:
            return future.result()
        except BrokenProcessPool:
            # A worker died (killed for memory?); every job running then is lost.
            # Not error-tagged: the image is tried again by a later run.
            print(f"⚠️ An image worker process died while working on image {job['image_id']} "
                  f"({job['stash_path']}); starting new workers.")
            self._executor = None
            return {"image_id": job["image_id"], "file_id": job["file_id"], "lost": True}
        except Exception as e:
            return {"image_id": job["image_id"], "file_id": job["file_id"],
                    "phash_error": f"worker error: {e}" if job["phash"] else None,
                    "thumb_error": f"worker error: {e}" if job["thumb_path"] else None}

    def _finish(self, unit):
        """Store a unit's results, tag its failures, release its claim and print one line."""
        unit.finished = True
        jobs = {j["file_id"]: j for j in unit.jobs}
        phashes, failures = [], []
        thumbs = failed = 0
        for r in unit.results:
            job = jobs.get(r["file_id"], {})
            path = job.get("stash_path", "?")
            if r.get("lost"):
                image_stats.record_failure()
                failed += 1
                continue
            if r.get("phash"):
                phashes.append((r["file_id"], r["phash"]))
            if r.get("phash_error"):
                failures.append((r["image_id"], config.hashing_error_tag, f"phash failed for {path}: {r['phash_error']}"))
            if r.get("thumb") in ("written", "dry-run"):
                thumbs += 1
            if r.get("thumb_error"):
                failures.append((r["image_id"], media_error_tag(),
                                 f"thumbnail failed for {path}: {r['thumb_error']}"))
            if r.get("phash_error") or r.get("thumb_error"):
                image_stats.record_failure()
                failed += 1
            else:
                image_stats.record_success(r.get("seconds"))
        timing = self._timing_note(unit) if config.image_timings else ""
        staged = []
        if self._stage is not None:
            # "exists": already in the stage (a run cut short before recording its gallery)
            for r in unit.results:
                path = jobs.get(r["file_id"], {}).get("thumb_path")
                if path and (r.get("thumb") == "written" or (r.get("thumb") == "exists"
                                                             and os.path.exists(self._stage.local_path(path)))):
                    staged.append(path)
        stored = True
        if self._stage is not None and staged:
            # With phashes: they are stored, and the gallery released, once the thumbnails
            # are on the share. Thumbnails only: nothing waits, the gallery is released now.
            hold = self.want_phash
            try:
                self._stage.add(unit.kind if hold else "thumbs", unit.key, phashes,
                                [self._stage.relative(p) for p in staged])
            except OSError as e:
                stored, hold = False, False
                self._say(f"[{_now()}] ❌ {unit.label()}: could not record it in the thumbnail stage: {e}")
            if not hold and unit.kind == "gallery":
                release_gallery(unit.key)
        else:
            staged = []
            try:
                set_phashes(phashes)
            except ffmpeg_utils.ShutdownRequested:
                stored = False
            except Exception as e:
                stored = False
                self._say(f"[{_now()}] ❌ {unit.label()}: could not store {len(phashes)} phash(es): {e}")
            if unit.kind == "gallery":
                release_gallery(unit.key)
        tag_images_error(failures)
        if self._todo is not None and not unit.remaining and stored:
            try:
                if unit.kind == "gallery":
                    self._todo.mark_done(gallery=unit.key)
                else:
                    self._todo.mark_done(image_ids=[j["image_id"] for j in unit.jobs])
            except OSError as e:
                self._say(f"[{_now()}] ⚠️ Could not record {unit.label()} as done in the to-do list: {e}")
        for image_id, _, message in failures:
            self._say(f"[{_now()}] ❌ Image {image_id}: {message}")
        elapsed = time.monotonic() - unit.started if unit.started is not None else 0.0
        not_done = unit.remaining
        self._say(f"[{_now()}] ✅ {unit.label()}: {len(phashes) if stored else 0} phash(es), {thumbs} thumbnail(s)"
              + (" staged" if staged else "")
              + (f", {failed} failed" if failed else "")
              + (f", {not_done} not started" if not_done else "")
              + f" in {elapsed:.1f}s" + timing)

    @staticmethod
    def _timing_note(unit):
        """image_timings: average ms per image for each step in the workers, e.g. ' | ms/img: read 12, phash 80'."""
        sums, counts = {}, {}
        for r in unit.results:
            for step, seconds in (r.get("times") or {}).items():
                sums[step] = sums.get(step, 0.0) + seconds
                counts[step] = counts.get(step, 0) + 1
        if not sums:
            return ""
        return " | ms/img: " + ", ".join(f"{step} {sums[step] / counts[step] * 1000:.0f}"
                                         for step in ("read", "phash", "thumb", "write") if step in sums)
