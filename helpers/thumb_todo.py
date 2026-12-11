# helpers/thumb_todo.py
#
# The thumbnail to-do list (--find-missing-thumbnails) and the thumbnail pass that
# works from it (image_thumbnail_todo).
#
# Knowing which images lack a thumbnail means looking in Stash's thumbnail folders,
# and on a large NAS share each look at a folder that is not in the NAS's memory costs
# a cold read (seconds under load). Checking one image at a time touches a random
# folder per image; the sweep instead reads every image's md5 from Stash's database in
# id order (~25 min for 55M images), files them locally by md5 prefix, and then lists
# each of the 65,536 thumbnail folders once. The result is one file per md5 prefix,
# <todo>/<aa>.tsv, of "image_id<TAB>gallery_id" lines (gallery_id empty when none),
# and <todo>/COMPLETE when every prefix is done. The sweep resumes after a stop.
#
# A thumbnail-only image run (phashes off) then finds its work in that list instead
# of scanning the library: galleries in id order from a random start, each gallery's
# listed images only, with no per-image check of the share (the thumbnail stage's
# move skips thumbnails that are already there). Each node appends the galleries
# (and loose images) it finished to <todo>/done-<host>.txt; nodes read each other's
# done files, so a gallery is not made twice. Delete the to-do folder (or run the
# sweep again) to start over.

import os
import random
import shutil
import socket
import threading
import time
from array import array
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import config
from helpers.ffmpeg_utils import ShutdownRequested, shutdown_event
from helpers.image_hash import thumbnail_path, wants_thumbnail

COMPLETE = "COMPLETE"
SQL_PAGE = 50_000            # images per querySQL page in the sweep (~1-1.5 s each)

# Every image's primary file md5, size and format, its first gallery and whether it
# has media_error_tag, in image id order (covering indexes; no md5-order lookups).
_SWEEP_SQL = (
    "SELECT imf.image_id, ff.fingerprint, imgf.width, imgf.height, imgf.format, "
    "(SELECT MIN(gi.gallery_id) FROM galleries_images gi WHERE gi.image_id = imf.image_id), "
    "EXISTS (SELECT 1 FROM images_tags it WHERE it.image_id = imf.image_id AND it.tag_id = ?) "
    "FROM images_files imf "
    "JOIN files_fingerprints ff ON ff.file_id = imf.file_id AND ff.type = 'md5' "
    "JOIN image_files imgf ON imgf.file_id = imf.file_id "
    "WHERE imf.\"primary\" = 1 AND imf.image_id > ? ORDER BY imf.image_id LIMIT ?"
)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def todo_dir(thumb_root):
    """image_thumbnail_todo_path, or thumbnail-todo/ beside the thumbnail folder (on the share)."""
    return config.image_thumbnail_todo_path or os.path.join(
        os.path.dirname(os.path.normpath(thumb_root)), "thumbnail-todo")


def _prefixes():
    return [f"{i:02x}" for i in range(256)]


# ─────────────────────────────────────────────
# The sweep
# ─────────────────────────────────────────────
def sweep(thumb_root, work_dir, threads=16, query_sql=None, media_error_tag=None, say=print):
    """
    Write the to-do list for thumb_root. work_dir: a local folder for the md5 buckets
    (about 3 GB for 55M images). Returns the number of images that lack a thumbnail.
    """
    if query_sql is None:
        from helpers.image_discovery import _query_sql as query_sql
    if media_error_tag is None:
        from helpers.stash_utils import media_error_tag as _tag
        media_error_tag = _tag()
    out = todo_dir(thumb_root)
    if os.path.exists(os.path.join(out, COMPLETE)):
        say(f"🧹 Removing the previous to-do list in {out} (it was complete) and starting a new one")
        shutil.rmtree(out)
    os.makedirs(out, exist_ok=True)
    buckets = os.path.join(work_dir, "thumbnail-sweep")
    if not os.path.exists(os.path.join(buckets, COMPLETE)):
        _read_library(buckets, query_sql, media_error_tag, say)
    todo = [p for p in _prefixes() if not os.path.exists(os.path.join(out, f"{p}.tsv"))]
    say(f"[{_now()}] 📂 Listing thumbnail folders for {len(todo)} of 256 md5 prefixes ({threads} threads)...")
    start = time.monotonic()
    counts = {"missing": 0, "done": 256 - len(todo)}
    lock = threading.Lock()

    def one(prefix):
        if shutdown_event.is_set():
            return
        missing = _missing_for_prefix(thumb_root, os.path.join(buckets, f"{prefix}.tsv"), prefix)
        if shutdown_event.is_set():
            return               # cut short: this prefix is listed again next time
        tmp = os.path.join(out, f"{prefix}.tsv.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(f"{image_id}\t{gallery}\n" for image_id, gallery in missing)
        os.replace(tmp, os.path.join(out, f"{prefix}.tsv"))
        with lock:
            counts["missing"] += len(missing)
            counts["done"] += 1
            if counts["done"] % 16 == 0:
                rate = (counts["done"] - (256 - len(todo))) / (time.monotonic() - start)
                say(f"[{_now()}] 📂 {counts['done']}/256 prefixes, {counts['missing']} missing so far"
                    + (f", ~{(256 - counts['done']) / rate / 60:.0f} min left" if rate else ""))

    with ThreadPoolExecutor(max(1, threads)) as pool:
        list(pool.map(one, todo))
    if shutdown_event.is_set():
        raise ShutdownRequested()
    total = sum(1 for p in _prefixes() for _ in open(os.path.join(out, f"{p}.tsv"), encoding="utf-8"))
    with open(os.path.join(out, COMPLETE), "w", encoding="utf-8") as f:
        f.write(f"{_now()} {total}\n")
    shutil.rmtree(buckets, ignore_errors=True)
    say(f"[{_now()}] ✅ Thumbnail to-do list complete: {total} image(s) lack a thumbnail ({out})")
    return total


def _read_library(buckets, query_sql, media_error_tag, say):
    """Every image that should have a thumbnail, filed by md5 prefix: <buckets>/<aa>.tsv of md5, image id, gallery."""
    shutil.rmtree(buckets, ignore_errors=True)
    os.makedirs(buckets)
    files = {p: open(os.path.join(buckets, f"{p}.tsv"), "w", encoding="utf-8") for p in _prefixes()}
    cursor, seen, kept, start = 0, 0, 0, time.monotonic()
    say(f"[{_now()}] 📚 Reading every image's md5 from Stash, {SQL_PAGE} at a time...")
    try:
        while True:
            if shutdown_event.is_set():
                raise ShutdownRequested()
            rows = query_sql(_SWEEP_SQL, [str(media_error_tag), cursor, SQL_PAGE])
            if not rows:
                break
            for image_id, md5, width, height, fmt, gallery, has_error in rows:
                seen += 1
                if not md5 or has_error or not wants_thumbnail(width, height, fmt):
                    continue
                md5 = str(md5).lower()
                files[md5[:2]].write(f"{md5}\t{image_id}\t{gallery or ''}\n")
                kept += 1
            cursor = int(rows[-1][0])
            if seen % (SQL_PAGE * 40) < SQL_PAGE:
                say(f"[{_now()}] 📚 {seen} images read (up to id {cursor}), {kept} should have a thumbnail")
            if len(rows) < SQL_PAGE:
                break
    finally:
        for f in files.values():
            f.close()
    with open(os.path.join(buckets, COMPLETE), "w", encoding="utf-8") as f:
        f.write(f"{seen} {kept}\n")
    say(f"[{_now()}] 📚 {seen} images read in {(time.monotonic() - start) / 60:.0f} min; "
        f"{kept} should have a thumbnail")


def _missing_for_prefix(thumb_root, bucket, prefix):
    """[(image_id, gallery)] of the bucket whose thumbnail is not in its folder: one listing per folder."""
    by_folder = {}
    with open(bucket, encoding="utf-8") as f:
        for line in f:
            md5, image_id, gallery = line.rstrip("\n").split("\t")
            by_folder.setdefault(md5[2:4], []).append((md5, image_id, gallery))
    missing = []
    for sub in sorted(by_folder):
        if shutdown_event.is_set():
            return missing
        folder = os.path.join(thumb_root, prefix, sub)
        try:
            present = set(os.listdir(folder))
        except FileNotFoundError:
            present = set()
        for md5, image_id, gallery in by_folder[sub]:
            if os.path.basename(thumbnail_path(thumb_root, md5)) not in present:
                missing.append((int(image_id), gallery))
    missing.sort()
    return missing


# ─────────────────────────────────────────────
# The thumbnail pass
# ─────────────────────────────────────────────
class Todo:
    """
    The to-do list in memory: image ids (sorted) and each one's first gallery (0 = none),
    as numpy arrays (8 bytes per image), plus the done galleries/images of every node.
    """

    def __init__(self, folder, host=None):
        import numpy as np
        self.folder = folder
        self.host = host or socket.gethostname()
        ids, galleries = array("L"), array("L")
        for prefix in _prefixes():
            with open(os.path.join(folder, f"{prefix}.tsv"), encoding="utf-8") as f:
                for line in f:
                    image_id, gallery = line.rstrip("\n").split("\t")
                    ids.append(int(image_id))
                    galleries.append(int(gallery or 0))
        ids = np.array(ids, dtype=np.uint32)
        galleries = np.array(galleries, dtype=np.uint32)
        order = np.argsort(ids, kind="stable")
        self.ids, self.galleries = ids[order], galleries[order]
        self.done_galleries, self.done_images = set(), set()
        self._offsets = {}           # done file -> bytes read
        self._lock = threading.Lock()
        self.refresh()

    @staticmethod
    def available(folder):
        return os.path.exists(os.path.join(folder, COMPLETE))

    def __len__(self):
        return len(self.ids)

    def __contains__(self, image_id):
        image_id = int(image_id)
        i = int(self.ids.searchsorted(image_id))
        return i < len(self.ids) and int(self.ids[i]) == image_id

    # ── done galleries ────────────────────────
    def refresh(self):
        """Read what every node added to its done file since the last call."""
        try:
            names = [n for n in os.listdir(self.folder) if n.startswith("done-") and n.endswith(".txt")]
        except OSError:
            return
        with self._lock:
            for name in names:
                path = os.path.join(self.folder, name)
                try:
                    with open(path, encoding="utf-8") as f:
                        f.seek(self._offsets.get(path, 0))
                        data = f.read()
                except OSError:
                    continue
                end = data.rfind("\n") + 1          # a line still being written waits for the next call
                self._offsets[path] = self._offsets.get(path, 0) + len(data[:end].encode("utf-8"))
                for line in data[:end].splitlines():
                    if line.startswith("g"):
                        self.done_galleries.add(line[1:])
                    elif line.startswith("i"):
                        self.done_images.add(line[1:])

    def mark_done(self, gallery=None, image_ids=()):
        lines = ([f"g{gallery}\n"] if gallery is not None else []) + [f"i{i}\n" for i in image_ids]
        if not lines:
            return
        with self._lock:
            with open(os.path.join(self.folder, f"done-{self.host}.txt"), "a", encoding="utf-8") as f:
                f.writelines(lines)
            if gallery is not None:
                self.done_galleries.add(str(gallery))
            self.done_images.update(str(i) for i in image_ids)

    def is_done(self, gallery_id):
        return str(gallery_id) in self.done_galleries

    # ── pages for discovery ───────────────────
    def pages(self, start_id, seen, fetch_images, page_size=5000, fetch_size=200, check_shutdown=None):
        """
        Pages of images (as fetch_images returns them) from the list, in id order from
        start_id and then from the start: like image_discovery.iter_missing_phash_pages.
        Galleries in `seen` or done by any node are skipped.
        """
        start = int(self.ids.searchsorted(int(start_id)))
        for low, high in ((start, len(self.ids)), (0, start)):
            for page_start in range(low, high, page_size):
                if check_shutdown:
                    check_shutdown()
                self.refresh()
                groups = {}
                end = min(page_start + page_size, high)
                for image_id, gallery in zip(self.ids[page_start:end].tolist(), self.galleries[page_start:end].tolist()):
                    key = str(gallery) if gallery else None
                    if key is not None and (key in seen or key in self.done_galleries):
                        continue
                    if key is None and str(image_id) in self.done_images:
                        continue
                    groups.setdefault(key, []).append(image_id)
                keys = list(groups)
                random.shuffle(keys)
                wanted = [image_id for key in keys for image_id in groups[key]]
                for i in range(0, len(wanted), fetch_size):
                    chunk = wanted[i:i + fetch_size]
                    if check_shutdown:
                        check_shutdown()
                    page = fetch_images(chunk)
                    position = {str(image_id): n for n, image_id in enumerate(chunk)}
                    page.sort(key=lambda image: position.get(str(image.get("id")), len(chunk)))
                    if page:
                        yield page

    def random_start(self):
        return int(self.ids[random.randrange(len(self.ids))]) if len(self.ids) else 1

    def remaining(self):
        """Images not yet done by any node (galleries and loose images)."""
        import numpy as np
        done_g = np.array([int(g) for g in self.done_galleries], dtype=np.uint32)
        done_i = np.array([int(i) for i in self.done_images], dtype=np.uint32)
        done = np.where(self.galleries != 0, np.isin(self.galleries, done_g), np.isin(self.ids, done_i))
        return int(len(self.ids) - done.sum())

