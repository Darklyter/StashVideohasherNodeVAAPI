# helpers/thumb_stage.py
#
# Local thumbnail stage (image_thumbnail_stage).
#
# Stash keeps image thumbnails in 65,536 folders (<md5[0:2]>/<md5[2:4]>), so each new
# thumbnail lands in a random folder. On a large NAS share those folders are not in
# the NAS's memory: every create first reads the folder from disk (measured on a
# btrfs RAID5: 7-50 creates/s, against 1,350/s in fresh folders), and the workers
# waited 70-300 ms per thumbnail. With the stage, workers write thumbnails to a local
# folder, and a background thread moves them to the share in folder order, so the
# NAS reads each folder once for all its new thumbnails (the first file in a cold
# folder ~19 ms, the next ones ~4 ms).
#
# Nothing is lost or orphaned when the stage is: an image's phash is stored only
# after its thumbnail is on the share, and its gallery stays claimed until then.
# Until a move, a finished gallery is a line in pending.jsonl:
#   {"t": time, "kind": "gallery"|"loose"|"thumbs", "key": id or folder,
#    "phashes": [[file_id, hex], ...], "thumbs": [relative path, ...], "bytes": n}
# A move renames pending.jsonl to moving-<n>.jsonl, copies its thumbnails (skipping
# ones already on the share), stores its phashes, releases its galleries and deletes
# the file. Every step can be repeated, so a move cut short by a crash is finished at
# the next start (recover()). If the stage is lost, the images still have no phash,
# so discovery finds them again; their stale claims are released after stale_claim_hours.
# A thumbnail-only run has no phashes to hold back: its galleries are released at once
# and recorded with kind "thumbs" (nothing to release at the move), and with
# max_minutes 0 only the size limit starts a move, so each folder visit carries as
# many thumbnails as possible.

import glob
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from helpers.image_hash import write_atomic

PENDING = "pending.jsonl"
MOVING = "moving-*.jsonl"
FILES = "thumbnails"
BACKLOG_FACTOR = 2           # hashing waits while a move runs and this many stage limits are pending


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _lock(path):
    """An exclusive lock on the stage folder for this process, or None if another process has it."""
    handle = open(path, "a+")
    try:
        if os.name == "posix":
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


class ThumbStage:
    """
    One per run. store(pairs) and release(gallery_ids) are the Stash calls a move
    makes (stash_utils.set_phashes and release_galleries).
    """

    def __init__(self, root, thumb_root, max_gb, max_minutes, threads, store, release):
        self.root = root
        self.files = os.path.join(root, FILES)
        self.thumb_root = thumb_root
        self.max_bytes = max(0.001, float(max_gb)) * 1024 ** 3
        self.max_seconds = max(0.0, float(max_minutes)) * 60
        self.threads = max(1, int(threads))
        self._store, self._release = store, release
        self._lock = threading.Lock()
        self._mover = None
        self._held = set()           # gallery ids waiting in the stage (pending or moving)
        self.bytes = 0               # pending bytes
        self.oldest = None           # time.time() of the oldest pending entry
        os.makedirs(self.files, exist_ok=True)
        self._lock_handle = _lock(os.path.join(root, ".lock"))
        if self._lock_handle is None:
            raise RuntimeError(f"another process is using the thumbnail stage {root}")
        for entry in self._read(os.path.join(root, PENDING)):
            self._count(entry)
        for path in glob.glob(os.path.join(root, MOVING)):
            for entry in self._read(path):
                if entry["kind"] == "gallery":
                    self._held.add(str(entry["key"]))

    # ── paths ─────────────────────────────────
    def local_path(self, thumb_path):
        """Where a worker writes the thumbnail that belongs at thumb_path on the share."""
        return os.path.join(self.files, os.path.relpath(thumb_path, self.thumb_root))

    def relative(self, thumb_path):
        return os.path.relpath(thumb_path, self.thumb_root)

    # ── adding ────────────────────────────────
    def holds(self, gallery_id):
        with self._lock:
            return str(gallery_id) in self._held

    def add(self, kind, key, phashes, thumbs):
        """A finished unit whose thumbnails (relative paths) are in the stage."""
        size = 0
        for rel in thumbs:
            try:
                size += os.path.getsize(os.path.join(self.files, rel))
            except OSError:
                pass
        entry = {"t": time.time(), "kind": kind, "key": str(key),
                 "phashes": [[str(f), v] for f, v in phashes], "thumbs": list(thumbs), "bytes": size}
        with self._lock:
            self._append(os.path.join(self.root, PENDING), [entry])
            self._count(entry)

    def _count(self, entry):
        self.bytes += entry.get("bytes", 0)
        if self.oldest is None or entry["t"] < self.oldest:
            self.oldest = entry["t"]
        if entry["kind"] == "gallery":
            self._held.add(str(entry["key"]))

    @staticmethod
    def _append(path, entries):
        with open(path, "a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")
            f.flush()
            os.fsync(f.fileno())

    @staticmethod
    def _read(path):
        entries = []
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        pass             # a line cut short by a crash: its unit is redone
        except FileNotFoundError:
            pass
        return entries

    # ── when to move ──────────────────────────
    def due(self, now=None):
        if not self.bytes and self.oldest is None:
            return False
        now = time.time() if now is None else now
        return self.bytes >= self.max_bytes or (self.max_seconds > 0 and self.oldest is not None
                                                and now - self.oldest >= self.max_seconds)

    def moving(self):
        return self._mover is not None and self._mover.is_alive()

    def backlogged(self):
        """A move is running and the stage has grown far past its limit meanwhile."""
        return self.moving() and self.bytes >= BACKLOG_FACTOR * self.max_bytes

    def start_move(self):
        """Move what is pending in a background thread. False if a move is running or nothing is pending."""
        if self.moving():
            return False
        path = self._rotate()
        if path is None:
            return False
        self._mover = threading.Thread(target=self._move, args=(path,), name="thumbnail-move", daemon=True)
        self._mover.start()
        return True

    def wait(self, timeout=None):
        if self._mover is not None:
            self._mover.join(timeout)
        return not self.moving()

    def _rotate(self):
        """pending.jsonl → moving-<n>.jsonl; None when nothing is pending."""
        with self._lock:
            pending = os.path.join(self.root, PENDING)
            if not os.path.exists(pending) or os.path.getsize(pending) == 0:
                self.bytes, self.oldest = 0, None
                return None
            path = os.path.join(self.root, f"moving-{time.time_ns()}.jsonl")
            os.replace(pending, path)
            self.bytes, self.oldest = 0, None
            return path

    def finish(self, say=print):
        """End of the run: wait for a running move, then move everything left."""
        if self.moving():
            say(f"[{_now()}] 📤 Waiting for the thumbnail move to finish...")
            self.wait()
        self.recover(say)

    def recover(self, say=print):
        """Move every journal in the stage now (leftovers of an earlier run, or the end of this one)."""
        self._rotate()
        for path in sorted(glob.glob(os.path.join(self.root, MOVING))):
            self._move(path, say)

    def close(self):
        if self._lock_handle is not None:
            self._lock_handle.close()
            self._lock_handle = None

    # ── moving ────────────────────────────────
    def _move(self, path, say=print):
        entries = self._read(path)
        rels = sorted({rel for e in entries for rel in e.get("thumbs") or []})
        start = time.monotonic()
        if rels:
            say(f"[{_now()}] 📤 Moving {len(rels)} staged thumbnail(s) of {len(entries)} galler(y/ies) to the share...")
        folders = {}
        for rel in rels:
            folders.setdefault(os.path.dirname(rel), []).append(rel)
        failed, moved, existed = set(), [0], [0]
        count_lock = threading.Lock()

        def move_folder(rels_in_folder):
            for rel in rels_in_folder:
                src, dst = os.path.join(self.files, rel), os.path.join(self.thumb_root, rel)
                try:
                    if not os.path.exists(src):
                        continue             # moved by a move that was cut short
                    if os.path.exists(dst):
                        with count_lock:
                            existed[0] += 1
                    else:
                        with open(src, "rb") as f:
                            write_atomic(dst, f.read())
                        with count_lock:
                            moved[0] += 1
                    os.remove(src)
                except OSError as e:
                    with count_lock:
                        if not failed:
                            say(f"[{_now()}] ⚠️ Could not move thumbnail {rel}: {e} (kept for the next move)")
                        failed.add(rel)

        with ThreadPoolExecutor(self.threads) as pool:
            list(pool.map(move_folder, [folders[k] for k in sorted(folders)]))
        moved_seconds = time.monotonic() - start

        done = [e for e in entries if not failed.intersection(e.get("thumbs") or [])]
        keep = [e for e in entries if failed.intersection(e.get("thumbs") or [])]
        pairs = [(f, v) for e in done for f, v in e.get("phashes") or []]
        galleries = [e["key"] for e in done if e["kind"] == "gallery"]
        try:
            self._store(pairs)
        except Exception as e:
            say(f"[{_now()}] ⚠️ Could not store {len(pairs)} phash(es) after moving their thumbnails: {e} "
                f"(kept for the next move)")
            keep, done, galleries = entries, [], []
        if galleries:
            self._release(galleries)
        with self._lock:
            if keep:
                self._append(os.path.join(self.root, PENDING), keep)
                for entry in keep:
                    self._count(entry)
            os.remove(path)
            for key in galleries:
                self._held.discard(str(key))
            for entry in keep:
                if entry["kind"] == "gallery":
                    self._held.add(str(entry["key"]))
        if rels or pairs:
            rate = (moved[0] + existed[0]) / moved_seconds if moved_seconds else 0
            say(f"[{_now()}] 📤 Moved {moved[0]} thumbnail(s)"
                + (f" ({existed[0]} already there)" if existed[0] else "")
                + f" into {len(folders)} folder(s) in {moved_seconds:.0f}s ({rate:.0f}/s); "
                f"stored {len(pairs)} phash(es), released {len(galleries)} galler(y/ies)"
                + (f"; {len(keep)} kept for the next move" if keep else ""))
