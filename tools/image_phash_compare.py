#!/usr/bin/env python3
"""
tools/image_phash_compare.py

Read-only check of the image phash against the phashes Stash itself stored
(Stash → Tasks → Generate → Image phashes). Nothing is written to Stash or to
the generated folders. Needs numpy, scipy and Pillow.

It takes images that already have a phash in Stash, hashes them the way this
tool does (exact, with --fast also the image_fast_decode way, and with --go
also with the Go helper of image_phash_backend = "go") and prints how many
match exactly and how far the others are off (Hamming distance), with the
CPU time of each way.
With --thumbnails it also checks that the thumbnail this tool would write has
the same size as the one Stash made.

Examples:
  python tools/image_phash_compare.py                       # up to 500 images with a phash
  python tools/image_phash_compare.py --limit 0 --fast      # all of them, both decode modes
  python tools/image_phash_compare.py --go                  # also the Go helper (bin/imagephash-*)
  python tools/image_phash_compare.py --path /mnt/gomorrah/Galleries --thumbnails
"""

import argparse
import collections
import io
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
import multiprocessing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from helpers import config_defaults  # noqa: E402,F401  (fills in missing settings)
from helpers import image_hash  # noqa: E402
from helpers.image_discovery import IMAGE_FRAGMENT  # noqa: E402
from helpers.image_processor import job_payload  # noqa: E402
from helpers.stash_utils import stash  # noqa: E402


def fetch(limit, path):
    """Images whose first file has a phash in Stash: [(job, stash_phash_int, md5)]."""
    f = {"phash_distance": {"value": "", "modifier": "NOT_NULL"}}
    if path:
        f["path"] = {"value": path, "modifier": "INCLUDES"}
    query = ("query($f: ImageFilterType, $ff: FindFilterType) { findImages(image_filter: $f, filter: $ff) "
             "{ images { " + IMAGE_FRAGMENT + " } } }")
    out, page = [], 1
    while True:
        found = stash.call_GQL(query, {"f": f, "ff": {"per_page": 500, "page": page, "sort": "id"}})
        images = found["findImages"]["images"]
        for image in images:
            files = [x for x in image["visual_files"] if x.get("__typename") == "ImageFile"]
            if not files:
                continue
            file = files[0]
            fps = {x["type"]: x["value"] for x in file["fingerprints"]}
            if "phash" not in fps:
                continue
            job = {"image_id": image["id"], "file_id": file["id"], "stash_path": file["path"],
                   "zip_stash_path": (file.get("zip_file") or {}).get("path"), "phash": True,
                   "thumb_path": None, "pixels": file["width"] * file["height"]}
            out.append((job, int(fps["phash"], 16), fps.get("md5"), file))
            if limit and len(out) >= limit:
                return out
        if len(images) < 500:
            return out
        page += 1


def hash_one(args):
    payload, modes, go_binary, thumbs = args
    start = time.monotonic()
    result = {"error": None, "thumb_size": None, "times": {}}
    ways = {"exact": lambda data: image_hash.phash_image(data),
            "fast": lambda data: image_hash.phash_image(data, fast=True),
            "go": lambda data: image_hash.phash_for_job(data, {"backend": "go", "go_binary": go_binary})}
    try:
        data = image_hash.read_source(payload["zip_path"], payload["member"], payload["file_path"])
        for mode in modes:
            began = time.monotonic()
            result[mode] = int(ways[mode](data), 16)
            result["times"][mode] = time.monotonic() - began
        if thumbs:
            from PIL import Image
            began = time.monotonic()
            jpeg = image_hash.thumbnail_jpeg(data)
            result["times"]["thumbnail"] = time.monotonic() - began
            result["thumb_size"] = Image.open(io.BytesIO(jpeg)).size
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
    result["seconds"] = time.monotonic() - start
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--limit", type=int, default=500, help="images to check (0 = all with a phash)")
    parser.add_argument("--path", help="only images whose Stash path contains this text")
    parser.add_argument("--fast", action="store_true", help="also check image_fast_decode")
    parser.add_argument("--go", action="store_true",
                        help="also check the Go helper (image_phash_backend = \"go\", image_phash_go_binary)")
    parser.add_argument("--thumbnails", action="store_true", help="also compare thumbnail sizes with Stash's")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    args = parser.parse_args()

    modes = ["exact"] + (["fast"] if args.fast else []) + (["go"] if args.go else [])
    go_binary = os.path.abspath(config.image_phash_go_binary)
    if args.go and not os.path.exists(go_binary):
        print(f"Go helper not found: {go_binary} (build it with tools/imagephash/build.sh)")
        return 1
    print(f"Fetching images with a phash from Stash at {config.stash_host}:{config.stash_port}...")
    items = fetch(args.limit, args.path)
    if not items:
        print("No images with a phash found. Generate some in Stash first (Tasks → Generate → Image phashes).")
        return 1
    print(f"Hashing {len(items)} images with {args.workers} worker(s)...")
    work = [(job_payload(job), modes, go_binary, args.thumbnails) for job, _, _, _ in items]
    with ProcessPoolExecutor(args.workers, mp_context=multiprocessing.get_context("spawn"),
                             initializer=image_hash.worker_init, initargs=(os.getpid(),)) as pool:
        results = list(pool.map(hash_one, work, chunksize=4))

    distances = {m: collections.Counter() for m in modes}
    errors, misses, thumb_checked, thumb_diff, thumb_unreadable = [], [], 0, [], 0
    seconds = sum(r["seconds"] for r in results)
    for (job, stash_value, md5, file), r in zip(items, results):
        if r["error"]:
            errors.append((job["image_id"], r["error"]))
            continue
        for m in modes:
            d = bin(r[m] ^ stash_value).count("1")
            distances[m][d] += 1
            if d:
                misses.append((d, m, job["image_id"], f"{file['width']}x{file['height']}", job["stash_path"]))
        if r["thumb_size"] and md5:
            stash_thumb = image_hash.thumbnail_path(config.image_thumbnail_path, md5)
            if os.path.exists(stash_thumb):
                from PIL import Image
                try:
                    theirs = Image.open(stash_thumb).size
                except OSError:
                    thumb_unreadable += 1
                    continue
                thumb_checked += 1
                if theirs != tuple(r["thumb_size"]):
                    thumb_diff.append((job["image_id"], theirs, r["thumb_size"]))

    checked = len(items) - len(errors)
    print(f"\nChecked {checked} images ({seconds / max(1, len(items)):.2f} s CPU per image)")
    ok = [r for r in results if not r["error"]]
    for m in modes:
        hist = dict(sorted(distances[m].items()))
        per_image = sum(r["times"][m] for r in ok) / max(1, len(ok))
        print(f"  {m:5s}: {distances[m][0]}/{checked} exact; Hamming distances {hist}; {per_image:.3f} s per image")
    if args.thumbnails and ok:
        print(f"  thumbnail: {sum(r['times'].get('thumbnail', 0) for r in ok) / len(ok):.3f} s per image")
    for d, m, image_id, size, path in sorted(misses, reverse=True)[:20]:
        print(f"  {m} differs by {d}: image {image_id} {size} {path}")
    if args.thumbnails:
        print(f"Thumbnails: {thumb_checked} compared with Stash's, {len(thumb_diff)} differ in size"
              + (f", {thumb_unreadable} could not be read" if thumb_unreadable else ""))
        for item in thumb_diff[:10]:
            print(f"  image {item[0]}: Stash {item[1]}, ours {item[2]}")
    for image_id, error in errors[:20]:
        print(f"  error: image {image_id}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
