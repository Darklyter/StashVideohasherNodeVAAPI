# helpers/image_discovery.py
#
# Finds images that need a phash and/or a thumbnail.
#
# Stash cannot filter images by "has no phash": its image phash filter uses an
# inner join, so IS_NULL never matches. Two ways to find work, both in id order
# (keyset paging: fast at any depth) from a random start id, wrapping around, so
# nodes started together work on different parts of the library. One pass per run.
#
#   sql:  Stash's querySQL lists the ids of images with no phash (an index-only
#         query: ~0.1 s per 1,000, however much finished library lies between).
#         Only those images are fetched. Used when phashes are wanted and
#         image_discovery is "auto"; an image that has a phash but no thumbnail
#         is not found this way (image_discovery = "scan" finds those).
#   scan: every image is read, 1,000 per page, and checked here. Finished parts
#         of the library are read too, which takes hours once much of it is done.
#
# Work units: a gallery (all its images, fetched again after the gallery is
# claimed, so the state is current), or a group of images that are in no
# gallery (one folder or zip on one page; not claimed, re-doing one is harmless).
#
# With --path-filter, galleries whose path contains the text are listed first
# (one query), then images outside galleries are searched by path. That second
# search makes Stash read every image path, which takes minutes on a large library.

import os
import random
import re

import config
from helpers.ffmpeg_utils import ShutdownRequested, shutdown_event
from helpers.image_hash import thumbnail_path, wants_thumbnail
from helpers.paths import is_excluded, matches_path_filter, path_filter_regex, path_filters
from helpers.stash_utils import and_criteria, stash, media_error_tag

PAGE_SIZE = 1000
mode = None         # how the current pass finds work: "sql", "scan", "todo" or "filter" (set when it starts)

SQL_PAGE_SIZE = 5000 # image ids per querySQL call: ~35 galleries to shuffle, ~1 s
FETCH_SIZE = 200     # images fetched per findImages call in sql discovery

# Image ids with no phash fingerprint on any of their files, with the image's
# first gallery (NULL when in none). Both joins use covering indexes.
_MISSING_PHASH_SQL = (
    "SELECT imf.image_id, (SELECT MIN(gi.gallery_id) FROM galleries_images gi WHERE gi.image_id = imf.image_id) "
    "FROM images_files imf LEFT JOIN files_fingerprints ff ON ff.file_id = imf.file_id AND ff.type = 'phash' "
    "WHERE ff.file_id IS NULL AND imf.image_id > ?{upper} ORDER BY imf.image_id LIMIT ?"
)

IMAGE_FRAGMENT = (
    "id tags { id } galleries { id } "
    "visual_files { __typename ... on ImageFile { id path width height format "
    "zip_file { path } fingerprints { type value } } }"
)

_FIND_IMAGES = ("query($f: ImageFilterType, $ff: FindFilterType) { findImages(image_filter: $f, filter: $ff) "
                "{ images { " + IMAGE_FRAGMENT + " } } }")


def _check_shutdown():
    """Stop a scan promptly on Ctrl+C / SIGTERM: a pass over finished parts of the
    library can run for many minutes without reaching the batch loop's checks."""
    if shutdown_event.is_set():
        raise ShutdownRequested()


def image_filter():
    """Server-side part of the image selection: image_paths, excluded_paths and --path-filter."""
    criteria = []
    if config.image_paths:
        criteria.append({"path": {"value": "^(" + "|".join(re.escape(p) for p in config.image_paths) + ")",
                                  "modifier": "MATCHES_REGEX"}})
    if config.excluded_paths:
        criteria.append({"path": {"value": "^(" + "|".join(re.escape(p) for p in config.excluded_paths) + ")",
                                  "modifier": "NOT_MATCHES_REGEX"}})
    if path_filter_regex():
        criteria.append({"path": {"value": path_filter_regex(), "modifier": "MATCHES_REGEX"}})
    return and_criteria(dict(criteria[0]), criteria[1:]) if criteria else {}


def in_image_paths(stash_path):
    """Client-side check of image_paths / excluded_paths / --path-filter (the same rules as image_filter)."""
    if is_excluded(stash_path) or not matches_path_filter(stash_path):
        return False
    return not config.image_paths or any(stash_path.startswith(p) for p in config.image_paths)


def _find_images(f, find_filter, ids=None):
    query, variables = _FIND_IMAGES, {"f": f, "ff": find_filter}
    if ids is not None:
        query = query.replace("$ff: FindFilterType)", "$ff: FindFilterType, $ids: [ID!])").replace(
            "filter: $ff)", "filter: $ff, ids: $ids)")
        variables["ids"] = [str(i) for i in ids]
    found = stash.call_GQL(query, variables)
    return ((found or {}).get("findImages") or {}).get("images") or []


def _query_sql(sql, args):
    found = stash.call_GQL("mutation($s: String!, $a: [Any]) { querySQL(sql: $s, args: $a) { rows } }",
                           {"s": sql, "a": args})
    return ((found or {}).get("querySQL") or {}).get("rows") or []


def sql_discovery_works():
    """True when Stash answers the missing-phash query (querySQL can be unavailable or refused)."""
    try:
        _query_sql(_MISSING_PHASH_SQL.format(upper=""), [0, 1])
        return True
    except ShutdownRequested:
        raise
    except Exception as e:
        print(f"⚠️ Stash SQL query not available ({e}); finding images by reading the whole library instead.")
        return False


def iter_missing_phash_pages(start_id, seen, page_size=SQL_PAGE_SIZE, fetch_size=None):
    """
    Pages of images with no phash, in id order from start_id, then from the start
    up to start_id. Images of galleries in `seen` (already yielded) are not fetched.
    Within each page of ids the galleries come in random order: nodes walking the
    same stretch then rarely reach a gallery at the same moment, which is when
    both can see it unclaimed (claiming is a check and a write, not atomic).
    """
    fetch_size = fetch_size or FETCH_SIZE
    for low, high in ((start_id, None), (1, start_id - 1)):
        cursor = low - 1
        while high is None or cursor < high:
            _check_shutdown()
            if high is None:
                rows = _query_sql(_MISSING_PHASH_SQL.format(upper=""), [cursor, page_size])
            else:
                rows = _query_sql(_MISSING_PHASH_SQL.format(upper=" AND imf.image_id <= ?"),
                                  [cursor, high, page_size])
            if not rows:
                break
            groups = {}      # gallery id (None: in no gallery) -> image ids, in id order
            for image_id, gallery_id in rows:
                key = None if gallery_id is None else str(gallery_id)
                if key in seen:
                    continue
                ids = groups.setdefault(key, [])
                if not ids or ids[-1] != image_id:      # an image with several files comes once per file
                    ids.append(image_id)
            keys = list(groups)
            random.shuffle(keys)
            wanted = [image_id for key in keys for image_id in groups[key]]
            for i in range(0, len(wanted), fetch_size):
                chunk = wanted[i:i + fetch_size]
                _check_shutdown()
                page = _find_images(image_filter(), {"per_page": -1, "sort": "id", "direction": "ASC"}, ids=chunk)
                position = {str(image_id): n for n, image_id in enumerate(chunk)}
                page.sort(key=lambda image: position.get(str(image.get("id")), len(chunk)))
                if page:
                    yield page
            cursor = int(rows[-1][0])
            if len(rows) < page_size:
                break


def max_image_id():
    images = stash.call_GQL("query { findImages(filter: {per_page: 1, sort: \"id\", direction: DESC}) "
                            "{ images { id } } }")
    images = ((images or {}).get("findImages") or {}).get("images") or []
    return int(images[0]["id"]) if images else 0


def iter_image_pages(start_id, page_size=PAGE_SIZE, base=None):
    """Pages of images in id order: from start_id up to the end, then from the start up to start_id."""
    base = image_filter() if base is None else base
    ranges = [(start_id, None), (1, start_id - 1)]
    for low, high in ranges:
        cursor = low - 1
        while True:
            if high is None:
                ids = {"value": cursor, "modifier": "GREATER_THAN"}
            elif cursor + 1 > high:
                break
            else:
                ids = {"value": cursor + 1, "value2": high, "modifier": "BETWEEN"}
            _check_shutdown()
            page = _find_images(dict(base, id=ids), {"per_page": page_size, "sort": "id", "direction": "ASC"})
            if not page:
                break
            yield page
            cursor = int(page[-1]["id"])
            if len(page) < page_size:
                break


# The thumbnail stage (image_thumbnail_stage) sets this: an image that needs a phash
# gets a thumbnail job without checking the share for its thumbnail first. On a large
# NAS that check reads a cold folder (one random folder per image, ~100 ms under load);
# the stage's move skips thumbnails that are already there, in folder order.
skip_thumbnail_check = False

# A thumbnail-only run with a to-do list (helpers/thumb_todo.py) sets this to its
# Todo: images get a thumbnail job when they are on the list, without a check of the
# share, and work units come from the list.
thumbnail_todo = None


def image_jobs(image, want_phash, thumb_root):
    """
    The work one image needs, as a list of jobs (one per image file that needs
    something): dicts with image_id, file_id, stash_path, zip_stash_path, phash
    (bool), thumb_path (local path or None), pixels.
    Images tagged with hashing_error_tag get no phash attempt, images tagged with
    media_error_tag no thumbnail attempt. Video-backed images are skipped.
    """
    tags = {str(t.get("id")) for t in image.get("tags") or []}
    files = [f for f in image.get("visual_files") or [] if f.get("__typename", "ImageFile") == "ImageFile"]
    jobs = []
    for index, f in enumerate(files):
        path = f.get("path") or ""
        if not path or not in_image_paths(path):
            continue
        fingerprints = {fp.get("type"): fp.get("value") for fp in f.get("fingerprints") or []}
        phash = bool(want_phash and "phash" not in fingerprints and str(config.hashing_error_tag) not in tags)
        thumb = None
        md5 = fingerprints.get("md5")
        # The thumbnail belongs to the image (named after its primary file's md5): first file only
        if (index == 0 and thumb_root and md5 and str(media_error_tag()) not in tags
                and wants_thumbnail(f.get("width"), f.get("height"), f.get("format"))):
            candidate = thumbnail_path(thumb_root, md5)
            if thumbnail_todo is not None:
                if str(image["id"]) in thumbnail_todo:
                    thumb = candidate
            elif (phash and skip_thumbnail_check) or not os.path.exists(candidate):
                thumb = candidate
        if phash or thumb:
            jobs.append({
                "image_id": str(image["id"]),
                "file_id": str(f["id"]),
                "stash_path": path,
                "zip_stash_path": (f.get("zip_file") or {}).get("path"),
                "phash": phash,
                "thumb_path": thumb,
                "pixels": (f.get("width") or 0) * (f.get("height") or 0),
            })
    return jobs


def gallery_jobs(gallery_id, want_phash, thumb_root):
    """Jobs for every image of a gallery, read fresh from Stash."""
    f = dict(image_filter(), galleries={"value": [str(gallery_id)], "modifier": "INCLUDES"})
    jobs = []
    for image in _find_images(f, {"per_page": -1, "sort": "id", "direction": "ASC"}):
        jobs.extend(image_jobs(image, want_phash, thumb_root))
    return jobs


def iter_work_units(want_phash, thumb_root, start_id=None, page_size=None):
    """
    Yield work units, one pass over the library:
      ("gallery", gallery_id, None)  — claim it, then fetch its jobs with gallery_jobs()
      ("loose", folder_or_zip, jobs) — images in no gallery, jobs ready to run
    """
    global mode
    if path_filters():
        mode = "filter"
        yield from _filtered_units(want_phash, thumb_root, page_size or PAGE_SIZE)
        return
    if thumbnail_todo is not None and not want_phash:
        mode = "todo"
        seen = set()
        fetch = lambda ids: _find_images(image_filter(), {"per_page": -1, "sort": "id", "direction": "ASC"}, ids=ids)
        yield from _units_from_pages(
            thumbnail_todo.pages(start_id or thumbnail_todo.random_start(), seen, fetch,
                                 page_size or SQL_PAGE_SIZE, FETCH_SIZE, _check_shutdown),
            want_phash, thumb_root, seen=seen)
        return
    top = max_image_id()
    if not top:
        return
    start = start_id or random.randint(1, top)
    if want_phash and getattr(config, "image_discovery", "auto") != "scan" and sql_discovery_works():
        mode = "sql"
        seen = set()
        yield from _units_from_pages(iter_missing_phash_pages(start, seen, page_size or SQL_PAGE_SIZE),
                                     want_phash, thumb_root, seen=seen)
        return
    mode = "scan"
    yield from _units_from_pages(iter_image_pages(start, page_size or PAGE_SIZE), want_phash, thumb_root)


def matching_gallery_ids():
    """Ids of the galleries whose path (folder or zip) matches --path-filter."""
    found = stash.call_GQL(
        "query($f: GalleryFilterType) { findGalleries(gallery_filter: $f, filter: {per_page: -1}) "
        "{ galleries { id } } }",
        {"f": {"path": {"value": path_filter_regex(), "modifier": "MATCHES_REGEX"}}})
    return [str(g["id"]) for g in ((found or {}).get("findGalleries") or {}).get("galleries") or []]


def _filtered_units(want_phash, thumb_root, page_size):
    """--path-filter: matching galleries in random order, then matching images in no gallery."""
    note = " | ".join(path_filters())
    galleries = matching_gallery_ids()
    random.shuffle(galleries)       # nodes started together take different galleries first
    print(f"🔎 Path filter '{note}': {len(galleries)} matching galleries")
    for gallery_id in galleries:
        _check_shutdown()
        # Read-only look first: claiming a gallery that needs nothing would still write to it
        if gallery_jobs(gallery_id, want_phash, thumb_root):
            yield ("gallery", gallery_id, None)
    print(f"🔎 Path filter '{note}': searching images outside galleries "
          f"(Stash reads every image path; this can take several minutes)...")
    loose_filter = dict(image_filter(), galleries={"value": [], "modifier": "IS_NULL"})
    yield from _units_from_pages(iter_image_pages(1, page_size, base=loose_filter), want_phash, thumb_root)


def _units_from_pages(pages, want_phash, thumb_root, seen=None):
    seen = set() if seen is None else seen
    for page in pages:
        loose = {}
        for image in page:
            galleries = image.get("galleries") or []
            gallery_id = str(galleries[0]["id"]) if galleries else None
            if gallery_id in seen:
                continue
            jobs = image_jobs(image, want_phash, thumb_root)
            if not jobs:
                continue
            if gallery_id:
                seen.add(gallery_id)
                yield ("gallery", gallery_id, None)
            else:
                job = jobs[0]
                key = job["zip_stash_path"] or os.path.dirname(job["stash_path"])
                loose.setdefault(key, []).extend(jobs)
        for key, jobs in loose.items():
            yield ("loose", key, jobs)
