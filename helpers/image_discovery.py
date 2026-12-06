# helpers/image_discovery.py
#
# Finds images that need a phash and/or a thumbnail.
#
# Stash cannot filter images by "has no phash": its image phash filter uses an
# inner join, so IS_NULL never matches. The library is therefore read page by
# page in id order (keyset paging: fast at any depth) and checked here. Each
# node starts at a random id and wraps around, so nodes started together work
# on different parts of the library. One pass per run.
#
# Work units: a gallery (all its images, fetched again after the gallery is
# claimed, so the state is current), or a group of images that are in no
# gallery (one folder or zip on one page; not claimed, re-doing one is harmless).

import os
import random
import re

import config
from helpers.image_hash import thumbnail_path, wants_thumbnail
from helpers.paths import is_excluded
from helpers.stash_utils import stash, media_error_tag

PAGE_SIZE = 1000

IMAGE_FRAGMENT = (
    "id tags { id } galleries { id } "
    "visual_files { __typename ... on ImageFile { id path width height format "
    "zip_file { path } fingerprints { type value } } }"
)

_FIND_IMAGES = ("query($f: ImageFilterType, $ff: FindFilterType) { findImages(image_filter: $f, filter: $ff) "
                "{ images { " + IMAGE_FRAGMENT + " } } }")


def image_filter():
    """Server-side part of the image selection: image_paths and excluded_paths."""
    f = {}
    if config.image_paths:
        f["path"] = {"value": "^(" + "|".join(re.escape(p) for p in config.image_paths) + ")",
                     "modifier": "MATCHES_REGEX"}
    if config.excluded_paths:
        exclude = {"path": {"value": "^(" + "|".join(re.escape(p) for p in config.excluded_paths) + ")",
                            "modifier": "NOT_MATCHES_REGEX"}}
        if f:
            f["AND"] = exclude
        else:
            f = exclude
    return f


def in_image_paths(stash_path):
    """Client-side check of image_paths / excluded_paths (the same rules as image_filter)."""
    if is_excluded(stash_path):
        return False
    return not config.image_paths or any(stash_path.startswith(p) for p in config.image_paths)


def _find_images(f, find_filter):
    found = stash.call_GQL(_FIND_IMAGES, {"f": f, "ff": find_filter})
    return ((found or {}).get("findImages") or {}).get("images") or []


def max_image_id():
    images = stash.call_GQL("query { findImages(filter: {per_page: 1, sort: \"id\", direction: DESC}) "
                            "{ images { id } } }")
    images = ((images or {}).get("findImages") or {}).get("images") or []
    return int(images[0]["id"]) if images else 0


def iter_image_pages(start_id, page_size=PAGE_SIZE):
    """Pages of images in id order: from start_id up to the end, then from the start up to start_id."""
    base = image_filter()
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
            page = _find_images(dict(base, id=ids), {"per_page": page_size, "sort": "id", "direction": "ASC"})
            if not page:
                break
            yield page
            cursor = int(page[-1]["id"])
            if len(page) < page_size:
                break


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
            if not os.path.exists(candidate):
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


def iter_work_units(want_phash, thumb_root, start_id=None, page_size=PAGE_SIZE):
    """
    Yield work units, one pass over the library:
      ("gallery", gallery_id, None)  — claim it, then fetch its jobs with gallery_jobs()
      ("loose", folder_or_zip, jobs) — images in no gallery, jobs ready to run
    """
    top = max_image_id()
    if not top:
        return
    start = start_id or random.randint(1, top)
    seen = set()
    for page in iter_image_pages(start, page_size):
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
