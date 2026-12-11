"""
Image phash and image thumbnails (generate_image_phash / generate_image_thumbnails):
the hash arithmetic, thumbnails, zip reading, discovery, the Stash writes, the
batch runner and how normal runs mix image batches with scene batches.
"""

import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import config_defaults  # noqa: F401  (fills in the image settings)
from helpers import (ffmpeg_utils, image_discovery, image_hash, image_processor, phash_generator, stash_utils,
                     thumb_stage, thumb_todo)
from helpers.statistics import image_stats


def _noise(w, h, seed=1):
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (h // 8 + 1, w // 8 + 1, 3), dtype=np.uint8)
    return Image.fromarray(base).resize((w, h), Image.BILINEAR)   # smooth-ish, like a photo


def _encode(img, fmt="JPEG", **kw):
    out = io.BytesIO()
    img.save(out, fmt, **kw)
    return out.getvalue()


class TestHashArithmetic(unittest.TestCase):
    def test_resize_matches_the_sprite_resize(self):
        for w, h in ((30, 20), (300, 200), (1000, 64), (64, 64), (701, 1203)):
            img = _noise(w, h, seed=w)
            ours = image_hash.resize64(np.asarray(img))
            theirs = phash_generator._nfnt_resize_bilinear(img, 64, 64)
            self.assertTrue((ours == theirs).all(), (w, h))

    def test_lossless_images_hash_like_a_sprite(self):
        img = _noise(900, 600)
        self.assertEqual(image_hash.phash_image(_encode(img, "PNG")), phash_generator._phash_from_sprite(img))

    def test_ycbcr_gray_follows_go(self):
        # color.YCbCr{100, 200, 50}.RGBA() = (0, 33616, 58361) in Go; pixel2Gray of that
        gray = image_hash.gray_from_ycbcr(np.array([[[100, 200, 50]]], dtype=np.uint8))[0, 0]
        self.assertAlmostEqual(gray, 0.299 * 0 + 0.587 * (33616 // 257) + 0.114 * (58361 // 256))
        # neutral chroma: the gray value is Y itself
        for y in (0, 1, 127, 254, 255):
            self.assertAlmostEqual(image_hash.gray_from_ycbcr(np.array([[[y, 128, 128]]], dtype=np.uint8))[0, 0], y)
        # out-of-range results clamp to 0 / 0xffff like Go
        self.assertAlmostEqual(image_hash.gray_from_ycbcr(np.array([[[255, 128, 255]]], dtype=np.uint8))[0, 0],
                         0.299 * (0xFFFF // 257) + 0.587 * (((255 * 0x10101 - 46802 * 127) >> 8) // 257)
                         + 0.114 * ((255 * 0x10101 >> 8) // 256))

    def test_jpeg_paths(self):
        img = _noise(1200, 800)
        jpeg = _encode(img, quality=90)
        value = image_hash.phash_image(jpeg)
        self.assertRegex(value, r"^[0-9a-f]{16}$")
        # the YCbCr path and the RGB path see the same picture: at most a bit pair apart
        rgb = phash_generator._phash_from_sprite(Image.open(io.BytesIO(jpeg)).convert("RGB"))
        self.assertLessEqual(bin(int(value, 16) ^ int(rgb, 16)).count("1"), 2)
        fast = image_hash.phash_image(jpeg, fast=True)
        self.assertLessEqual(bin(int(value, 16) ^ int(fast, 16)).count("1"), 6)
        # grayscale JPEGs take the RGB path
        gray = _encode(img.convert("L"))
        self.assertRegex(image_hash.phash_image(gray), r"^[0-9a-f]{16}$")

    def test_exif_rotation_is_ignored_like_go(self):
        img = _noise(800, 600)
        exif = Image.Exif()
        exif[0x0112] = 6
        self.assertEqual(image_hash.phash_image(_encode(img, exif=exif)), image_hash.phash_image(_encode(img)))

    def test_transparent_pixels_hash_premultiplied_like_go(self):
        # nfnt multiplies colour by alpha before resizing (*image.NRGBA): the
        # colour hidden under transparent pixels must not change the hash
        rgb = np.asarray(_noise(300, 200))
        alpha = np.zeros((200, 300, 1), np.uint8)
        alpha[:, 100:] = 255
        alpha[:, 60:100] = 128
        shown = np.concatenate([rgb, alpha], axis=2)
        hidden = shown.copy()
        hidden[:, :60, :3] = 255 - hidden[:, :60, :3]
        h1 = image_hash.phash_image(_encode(Image.fromarray(shown, "RGBA"), "PNG"))
        h2 = image_hash.phash_image(_encode(Image.fromarray(hidden, "RGBA"), "PNG"))
        self.assertEqual(h1, h2)
        premultiplied = (rgb.astype(np.uint16) * alpha // 255).astype(np.uint8)
        expected = image_hash.hash_from_gray(image_hash.gray_from_rgb8(image_hash.resize64(premultiplied)))
        self.assertEqual(h1, expected)

    def test_16_bit_grayscale_is_not_clipped(self):
        gray8 = np.asarray(_noise(300, 200).convert("L"))
        gray16 = gray8.astype(np.uint16) * 257
        h16 = image_hash.phash_image(_encode(Image.fromarray(gray16), "PNG"))
        h8 = image_hash.phash_image(_encode(Image.fromarray(gray8, "L"), "PNG"))
        white = image_hash.phash_image(_encode(Image.new("L", (300, 200), 255), "PNG"))
        self.assertNotEqual(h16, white)
        self.assertLessEqual(bin(int(h16, 16) ^ int(h8, 16)).count("1"), 2)

    def test_mpo_hashes_like_its_first_jpeg(self):
        first, second = _noise(400, 300, seed=1), _noise(400, 300, seed=2)
        out = io.BytesIO()
        first.save(out, "MPO", save_all=True, append_images=[second])
        self.assertEqual(Image.open(io.BytesIO(out.getvalue())).format, "MPO")
        jpeg = io.BytesIO()
        first.save(jpeg, "JPEG")
        self.assertEqual(image_hash.phash_image(out.getvalue()), image_hash.phash_image(jpeg.getvalue()))

    def test_huge_images_are_allowed(self):
        self.assertIsNone(Image.MAX_IMAGE_PIXELS)


class TestThumbnails(unittest.TestCase):
    def test_path_layout(self):
        md5 = "0123456789abcdef0123456789abcdef"
        self.assertEqual(image_hash.thumbnail_path("/gen/thumbnails", md5),
                         os.path.join("/gen/thumbnails", "01", "23", f"{md5}_640.jpg"))

    def test_which_images_get_one(self):
        self.assertTrue(image_hash.wants_thumbnail(641, 10, "jpeg"))
        self.assertFalse(image_hash.wants_thumbnail(640, 640, "jpeg"))
        self.assertFalse(image_hash.wants_thumbnail(4000, 3000, "gif"))

    def test_size_quality_rotation(self):
        thumb = Image.open(io.BytesIO(image_hash.thumbnail_jpeg(_encode(_noise(2000, 1000)))))
        self.assertEqual((thumb.format, thumb.size), ("JPEG", (640, 320)))
        self.assertNotIn("exif", thumb.info)
        exif = Image.Exif()
        exif[0x0112] = 6      # rotate 90: the thumbnail is upright, like vips makes it
        rotated = Image.open(io.BytesIO(image_hash.thumbnail_jpeg(_encode(_noise(2000, 1000), exif=exif))))
        self.assertEqual(rotated.size, (320, 640))
        png = Image.open(io.BytesIO(image_hash.thumbnail_jpeg(_encode(_noise(1000, 700).convert("RGBA"), "PNG"))))
        self.assertEqual(png.size, (640, 448))

    def test_animated_images_get_none(self):
        frames = [_noise(800, 700, seed=s) for s in (1, 2)]
        out = io.BytesIO()
        frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:])
        with self.assertRaises(image_hash.NotForThumbnail):
            image_hash.thumbnail_jpeg(out.getvalue())
        out = io.BytesIO()
        frames[0].save(out, "GIF")
        with self.assertRaises(image_hash.NotForThumbnail):
            image_hash.thumbnail_jpeg(out.getvalue())

    def test_other_multi_frame_images_get_their_first_frame(self):
        frames = [_noise(800, 700, seed=s) for s in (1, 2)]
        for fmt in ("PNG", "MPO", "TIFF"):
            out = io.BytesIO()
            frames[0].save(out, fmt, save_all=True, append_images=frames[1:])
            thumb = Image.open(io.BytesIO(image_hash.thumbnail_jpeg(out.getvalue())))
            self.assertEqual(thumb.size, (640, 560), fmt)

    def test_transparency_is_flattened_onto_black_and_16_bit_is_scaled(self):
        rgba = np.full((700, 1000, 4), 255, np.uint8)
        rgba[:, :500, 3] = 0              # left half transparent, hidden colour white
        thumb = np.asarray(Image.open(io.BytesIO(image_hash.thumbnail_jpeg(_encode(Image.fromarray(rgba, "RGBA"), "PNG")))))
        self.assertLess(thumb[:, :300].mean(), 10)
        self.assertGreater(thumb[:, -300:].mean(), 245)
        mid = Image.fromarray(np.full((700, 1000), 0x8000, np.uint16))
        thumb = np.asarray(Image.open(io.BytesIO(image_hash.thumbnail_jpeg(_encode(mid, "PNG")))))
        self.assertTrue(120 < thumb.mean() < 135)


class _RawNameInfo(zipfile.ZipInfo):
    """A zip entry whose name bytes are written as given, without the UTF-8 flag (old zip tools)."""
    raw = b""

    def _encodeFilenameFlags(self):
        return self.raw, self.flag_bits


class TestReadingImages(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.jpeg = _encode(_noise(900, 700))
        self.zip_path = os.path.join(self.dir, "gallery.zip")
        with zipfile.ZipFile(self.zip_path, "w") as zf:
            zf.writestr("sub/001.jpg", self.jpeg)
            info = _RawNameInfo("x")
            info.raw = "café 002.jpg".encode("utf-8")
            zf.writestr(info, self.jpeg)
        image_hash._zip_cache.close()

    def _job(self, **kw):
        job = {"image_id": "1", "file_id": "11", "zip_path": None, "member": None, "file_path": None,
               "phash": True, "thumb_path": None, "fast": False}
        job.update(kw)
        return job

    def test_zip_members_by_their_stash_names(self):
        expected = image_hash.phash_image(self.jpeg)
        for member in ("sub/001.jpg", "café 002.jpg"):
            result = image_hash.process_image(self._job(zip_path=self.zip_path, member=member))
            self.assertEqual(result["phash"], expected, member)
            self.assertIsNone(result["phash_error"])

    def test_missing_member_and_bad_data_are_errors_not_crashes(self):
        result = image_hash.process_image(self._job(zip_path=self.zip_path, member="nope.jpg"))
        self.assertIn("ZipMemberMissing", result["phash_error"])
        bad = os.path.join(self.dir, "bad.jpg")
        with open(bad, "wb") as f:
            f.write(b"not an image")
        thumb = os.path.join(self.dir, "t", "aa", "bb", "x_640.jpg")
        result = image_hash.process_image(self._job(file_path=bad, thumb_path=thumb))
        self.assertTrue(result["phash_error"] and result["thumb_error"])
        self.assertFalse(os.path.exists(thumb))

    def test_thumbnail_written_once_and_not_in_dry_run(self):
        src = os.path.join(self.dir, "a.jpg")
        with open(src, "wb") as f:
            f.write(self.jpeg)
        thumb = os.path.join(self.dir, "t", "aa", "bb", "x_640.jpg")
        dry = image_hash.process_image(self._job(file_path=src, phash=False, thumb_path=thumb, dry_run=True))
        self.assertEqual(dry["thumb"], "dry-run")
        self.assertFalse(os.path.exists(thumb))
        self.assertEqual(image_hash.process_image(self._job(file_path=src, phash=False, thumb_path=thumb))["thumb"], "written")
        self.assertEqual(Image.open(thumb).size, (640, 498))
        self.assertEqual(image_hash.process_image(self._job(file_path=src, phash=False, thumb_path=thumb))["thumb"], "exists")
        self.assertEqual([n for n in os.listdir(os.path.dirname(thumb)) if n.endswith(".tmp")], [])


def _image(image_id, path, phash=None, md5="ab" * 16, w=1000, h=800, tags=(), galleries=(), zip_path=None,
           typename="ImageFile", fmt="jpeg"):
    fps = [{"type": "md5", "value": md5}] + ([{"type": "phash", "value": phash}] if phash else [])
    return {"id": str(image_id), "tags": [{"id": str(t)} for t in tags],
            "galleries": [{"id": str(g)} for g in galleries],
            "visual_files": [{"__typename": typename, "id": f"f{image_id}", "path": path, "width": w, "height": h,
                              "format": fmt, "zip_file": {"path": zip_path} if zip_path else None,
                              "fingerprints": fps}]}


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        for p in (patch.object(config, "hashing_error_tag", 102), patch.object(config, "media_error_tag", 103),
                  patch.object(config, "image_paths", []), patch.object(config, "excluded_paths", []),
                  patch.object(config, "image_discovery", "scan", create=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_what_an_image_needs(self):
        jobs = image_discovery.image_jobs(_image(1, "/g/a.zip/1.jpg", zip_path="/g/a.zip"), True, self.root)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0]["phash"])
        self.assertEqual(jobs[0]["thumb_path"], image_hash.thumbnail_path(self.root, "ab" * 16))
        self.assertEqual(jobs[0]["zip_stash_path"], "/g/a.zip")
        # has a phash and the thumbnail exists: nothing to do
        os.makedirs(os.path.dirname(jobs[0]["thumb_path"]))
        open(jobs[0]["thumb_path"], "wb").close()
        self.assertEqual(image_discovery.image_jobs(_image(1, "/g/1.jpg", phash="ff"), True, self.root), [])
        # error tags stop the matching attempt only
        self.assertEqual(image_discovery.image_jobs(_image(2, "/g/2.jpg", tags=[102]), True, None), [])
        job = image_discovery.image_jobs(_image(2, "/g/2.jpg", md5="cd" * 16, tags=[102]), True, self.root)[0]
        self.assertFalse(job["phash"])
        self.assertTrue(job["thumb_path"])
        self.assertEqual(image_discovery.image_jobs(_image(3, "/g/3.jpg", phash="ff", md5="ef" * 16, tags=[103]),
                                                    True, self.root), [])
        # small images, GIFs and video-backed images
        self.assertEqual(image_discovery.image_jobs(_image(4, "/g/4.jpg", phash="ff", w=640, h=480), True, self.root), [])
        self.assertEqual(image_discovery.image_jobs(_image(5, "/g/5.gif", phash="ff", fmt="gif"), True, self.root), [])
        self.assertEqual(image_discovery.image_jobs(_image(6, "/g/6.mp4", typename="VideoFile"), True, self.root), [])

    def test_image_paths_and_exclusions(self):
        with patch.object(config, "image_paths", ["/keep/"]), patch.object(config, "excluded_paths", ["/keep/skip/"]):
            self.assertTrue(image_discovery.image_jobs(_image(1, "/keep/a.jpg"), True, None))
            self.assertFalse(image_discovery.image_jobs(_image(2, "/other/a.jpg"), True, None))
            self.assertFalse(image_discovery.image_jobs(_image(3, "/keep/skip/a.jpg"), True, None))
            f = image_discovery.image_filter()
        self.assertEqual(f["path"]["modifier"], "MATCHES_REGEX")
        self.assertEqual(f["AND"]["path"]["modifier"], "NOT_MATCHES_REGEX")

    def test_one_pass_from_a_random_start_with_galleries_once(self):
        pages = {
            ("GREATER_THAN", 49): [_image(50, "/g/a.zip/1.jpg", galleries=[7]), _image(51, "/g/a.zip/2.jpg", galleries=[7]),
                                   _image(52, "/loose/x.jpg"), _image(53, "/loose/y.jpg"), _image(54, "/done.jpg", phash="ff")],
            ("BETWEEN", 1): [_image(3, "/g/b.zip/1.jpg", phash="ff", galleries=[8]), _image(4, "/g/b.zip/2.jpg", galleries=[8])],
        }
        calls = []

        def find(f, find_filter):
            key = (f["id"]["modifier"], f["id"]["value"])
            calls.append((key, f["id"].get("value2")))
            return pages.get(key, [])

        with patch.object(image_discovery, "_find_images", side_effect=find), \
             patch.object(image_discovery, "max_image_id", return_value=60):
            units = list(image_discovery.iter_work_units(True, None, start_id=50, page_size=1000))
        self.assertEqual([(u[0], u[1]) for u in units], [("gallery", "7"), ("loose", "/loose"), ("gallery", "8")])
        self.assertEqual([j["image_id"] for j in units[1][2]], ["52", "53"])
        self.assertEqual(calls, [(("GREATER_THAN", 49), None), (("BETWEEN", 1), 49)])

    def test_path_filter_lists_matching_galleries_then_loose_images(self):
        gallery_images = {
            "7": [_image(1, "/g/Dane Jones/a.zip/1.jpg", galleries=[7], zip_path="/g/Dane Jones/a.zip")],
            "8": [_image(2, "/g/Dane Jones/b.zip/1.jpg", phash="ff", galleries=[8])],    # nothing to do
        }
        filters = []

        def find(f, find_filter):
            filters.append(f)
            if "galleries" in f and f["galleries"]["modifier"] == "INCLUDES":
                return gallery_images[f["galleries"]["value"][0]]
            self.assertEqual(f["galleries"]["modifier"], "IS_NULL")
            return [_image(9, "/loose/dane jones/x.jpg"), _image(10, "/loose/other/y.jpg")]

        with patch.object(config, "path_filter", ["Dane Jones"], create=True), \
             patch.object(image_discovery, "matching_gallery_ids", return_value=["7", "8"]), \
             patch.object(image_discovery, "_find_images", side_effect=find), \
             patch.object(image_discovery, "max_image_id", side_effect=AssertionError("no full scan")), \
             patch("builtins.print"):
            units = list(image_discovery.iter_work_units(True, None, page_size=1000))
        self.assertEqual([(u[0], u[1]) for u in units], [("gallery", "7"), ("loose", "/loose/dane jones")])
        self.assertEqual([j["image_id"] for j in units[1][2]], ["9"])     # client-side check drops y.jpg
        for f in filters:       # every image query carries the path regex
            self.assertEqual(f["path"], {"value": "(?i)(Dane\\ Jones)", "modifier": "MATCHES_REGEX"})

    def test_shutdown_stops_a_scan_over_finished_pages(self):
        # Every image already done: without a check the scan would read all pages
        calls = []

        def find(f, ff):
            calls.append(f["id"])
            if len(calls) == 2:
                ffmpeg_utils.shutdown_event.set()
            return [_image(i, f"/g/{i}.jpg", phash="ff") for i in range(len(calls) * 10, len(calls) * 10 + 10)]

        self.addCleanup(ffmpeg_utils.shutdown_event.clear)
        with patch.object(image_discovery, "_find_images", side_effect=find), \
             patch.object(image_discovery, "max_image_id", return_value=10**6):
            with self.assertRaises(ffmpeg_utils.ShutdownRequested):
                list(image_discovery.iter_work_units(True, None, start_id=1, page_size=10))
        self.assertEqual(len(calls), 2)

    def _sql_run(self, rows_by_call, images, start_id=50, page_size=3, fetch_size=2, want_phash=True,
                 shuffle=lambda keys: None):
        """Run iter_work_units on the sql path with fake querySQL rows and images; returns units and calls."""
        sql_calls, fetches = [], []

        def query(sql, args):
            sql_calls.append(args)
            if args == [0, 1]:
                return [[1, None]]                       # the availability probe
            return rows_by_call.pop(0) if rows_by_call else []

        def find(f, find_filter, ids=None):
            fetches.append(list(ids))
            return [images[i] for i in sorted(int(i) for i in ids) if i in images]   # Stash: id order

        with patch.object(config, "image_discovery", "auto"), \
             patch.object(image_discovery, "_query_sql", side_effect=query), \
             patch.object(image_discovery, "_find_images", side_effect=find), \
             patch.object(image_discovery, "FETCH_SIZE", fetch_size), \
             patch.object(image_discovery.random, "shuffle", side_effect=shuffle), \
             patch.object(image_discovery, "max_image_id", return_value=60):
            units = list(image_discovery.iter_work_units(want_phash, None, start_id=start_id, page_size=page_size))
        return units, sql_calls[1:], fetches

    def test_sql_discovery_fetches_only_missing_images_and_skips_seen_galleries(self):
        images = {50: _image(50, "/g/a.zip/1.jpg", galleries=[7]), 51: _image(51, "/g/a.zip/2.jpg", galleries=[7]),
                  52: _image(52, "/loose/x.jpg"), 55: _image(55, "/g/a.zip/3.jpg", galleries=[7]),
                  56: _image(56, "/g/c.zip/1.jpg", galleries=[9]), 4: _image(4, "/g/b.zip/2.jpg", galleries=[8])}
        rows = [[[50, 7], [51, 7], [52, None]],          # full page (page_size 3): ask again from 52
                [[55, 7], [56, 9]],                      # short page: end of the upper range
                [[4, 8]]]                                # wrapped: ids 1..49
        units, sql_calls, fetches = self._sql_run(rows, images)
        self.assertEqual([(u[0], u[1]) for u in units],
                         [("gallery", "7"), ("loose", "/loose"), ("gallery", "9"), ("gallery", "8")])
        self.assertEqual(sql_calls, [[49, 3], [52, 3], [0, 49, 3]])
        # Image 55 is not fetched: its gallery was already yielded. Fetches come in chunks of fetch_size
        self.assertEqual(fetches, [[50, 51], [52], [56], [4]])

    def test_sql_discovery_shuffles_galleries_within_a_page(self):
        images = {i: _image(i, f"/g/{g}.zip/{i}.jpg", galleries=[g]) for i, g in ((10, 7), (11, 7), (12, 8), (13, 9))}
        rows = [[[10, 7], [10, 7], [11, 7], [12, 8], [13, 9]]]   # image 10 has two files
        # Stash returns each chunk in id order; the units must follow the shuffled order
        units, _, fetches = self._sql_run(rows, images, page_size=10, fetch_size=10, shuffle=lambda keys: keys.reverse())
        self.assertEqual(fetches, [[13, 12, 10, 11]])
        self.assertEqual([u[1] for u in units], ["9", "8", "7"])

    def test_sql_discovery_falls_back_to_a_scan(self):
        scanned = []

        def find(f, find_filter, ids=None):
            scanned.append(f["id"]["modifier"])
            return []

        with patch.object(config, "image_discovery", "auto"), \
             patch.object(image_discovery, "_query_sql", side_effect=RuntimeError("querySQL refused")), \
             patch.object(image_discovery, "_find_images", side_effect=find), \
             patch.object(image_discovery, "max_image_id", return_value=60), patch("builtins.print") as out:
            self.assertEqual(list(image_discovery.iter_work_units(True, None, start_id=50)), [])
        self.assertEqual(scanned, ["GREATER_THAN", "BETWEEN"])
        self.assertIn("querySQL refused", out.call_args[0][0])

    def test_scan_when_asked_or_when_only_thumbnails_are_wanted(self):
        for setting, want_phash in (("scan", True), ("auto", False)):
            with patch.object(config, "image_discovery", setting), \
                 patch.object(image_discovery, "_query_sql", side_effect=AssertionError("no sql")), \
                 patch.object(image_discovery, "_find_images", return_value=[]) as find, \
                 patch.object(image_discovery, "max_image_id", return_value=60):
                list(image_discovery.iter_work_units(want_phash, self.root, start_id=50))
            self.assertEqual(find.call_count, 2)

    def test_sql_discovery_stops_on_shutdown(self):
        self.addCleanup(ffmpeg_utils.shutdown_event.clear)

        def rows(*_):
            ffmpeg_utils.shutdown_event.set()
            return [[50, 7]]

        with patch.object(config, "image_discovery", "auto"), \
             patch.object(image_discovery, "sql_discovery_works", return_value=True), \
             patch.object(image_discovery, "_query_sql", side_effect=rows), \
             patch.object(image_discovery, "_find_images", side_effect=AssertionError("fetched after shutdown")), \
             patch.object(image_discovery, "max_image_id", return_value=60):
            with self.assertRaises(ffmpeg_utils.ShutdownRequested):
                list(image_discovery.iter_work_units(True, None, start_id=50))


class TestPathFilter(unittest.TestCase):
    def test_texts_regex_and_client_check(self):
        from helpers import paths
        with patch.object(config, "path_filter", None, create=True):
            self.assertIsNone(paths.path_filter_regex())
            self.assertTrue(paths.matches_path_filter("/anything"))
        with patch.object(config, "path_filter", "Dane Jones", create=True):
            self.assertEqual(paths.path_filters(), ["Dane Jones"])
            self.assertTrue(paths.matches_path_filter("/x/DANE JONES/1.mp4"))
            self.assertFalse(paths.matches_path_filter("/x/Dane/1.mp4"))
        with patch.object(config, "path_filter", ["a.b", "(c)"], create=True):
            self.assertEqual(paths.path_filter_regex(), r"(?i)(a\.b|\(c\))")

    def test_scene_filter_chains_filemask_and_path_filter(self):
        with patch.object(config, "filemask", "*.mp4"), patch.object(config, "path_filter", ["Studio"], create=True), \
             patch.object(config, "excluded_paths", ["/skip/"]):
            f = stash_utils.pending_scene_filter()
            self.assertEqual(f["path"]["modifier"], "NOT_MATCHES_REGEX")
            self.assertIn("mp4", f["AND"]["path"]["value"])
            self.assertEqual(f["AND"]["AND"]["path"]["value"], "(?i)(Studio)")
            files = lambda *p: {"files": [{"path": x} for x in p]}
            self.assertTrue(stash_utils.scene_matches_local_filters(files("/a/studio/1.mp4")))
            self.assertFalse(stash_utils.scene_matches_local_filters(files("/a/other/1.mp4")))

    def test_cli_flag_repeats(self):
        from tests.test_followups import _parsed_args
        import phash_videohasher_main as main_mod
        with patch.object(config, "path_filter", None, create=True):     # main() applies the flags itself
            args = _parsed_args(["--path-filter", "A", "--path-filter", "B"])
            config.path_filter = None
            main_mod.apply_cli_args(args)
            self.assertEqual(config.path_filter, ["A", "B"])


class TestStashWrites(unittest.TestCase):
    def setUp(self):
        self.stash = MagicMock()
        for p in (patch.object(stash_utils, "stash", self.stash), patch.object(config, "dry_run", False),
                  patch.object(config, "hashing_tag", 101), patch.object(stash_utils, "_held_claims", {}),
                  patch.object(stash_utils, "_heartbeat_loop", lambda: None),
                  patch.object(config, "stale_claim_hours", 6)):
            p.start()
            self.addCleanup(p.stop)

    def test_phashes_go_out_in_batched_requests(self):
        pairs = [(str(i), f"{i:016x}") for i in range(stash_utils.PHASH_WRITE_CHUNK + 5)]
        stash_utils.set_phashes(pairs)
        self.assertEqual(self.stash.call_GQL.call_count, 2)
        query, variables = self.stash.call_GQL.call_args_list[1].args
        self.assertEqual(query.count("fileSetFingerprints"), 5)
        self.assertEqual(variables["i0"], {"id": str(stash_utils.PHASH_WRITE_CHUNK),
                                           "fingerprints": [{"type": "phash", "value": f"{100:016x}"}]})

    def test_gallery_claim_release_and_heartbeat(self):
        self.stash.call_GQL.return_value = {"findGallery": {"id": "7", "tags": [{"id": "101"}]}}
        self.assertFalse(stash_utils.claim_gallery("7"))       # another node holds it
        self.stash.call_GQL.return_value = {"findGallery": {"id": "7", "tags": []}}
        self.assertTrue(stash_utils.claim_gallery("7"))
        add = self.stash.call_GQL.call_args_list[-1].args
        self.assertIn("bulkGalleryUpdate", add[0])
        self.assertEqual(add[1]["input"], {"ids": ["7"], "tag_ids": {"ids": ["101"], "mode": "ADD"}})
        key = stash_utils.GALLERY_KEY + "7"
        self.assertIn(key, stash_utils._held_claims)
        self.stash.call_GQL.reset_mock()
        due = stash_utils._held_claims[key] + 6 * 3600 / 4
        self.assertEqual(stash_utils.refresh_held_claims(now=due), [key])
        self.assertEqual(self.stash.call_GQL.call_count, 1)       # REMOVE and ADD in one request
        query, variables = self.stash.call_GQL.call_args.args
        self.assertIn("bulkGalleryUpdate", query)
        self.assertNotIn("bulkSceneUpdate", query)
        self.assertEqual([(variables[k]["ids"], variables[k]["tag_ids"]["mode"]) for k in ("remove", "add")],
                         [(["7"], "REMOVE"), (["7"], "ADD")])
        self.stash.update_scenes.assert_not_called()
        stash_utils.release_gallery("7")
        self.assertNotIn(key, stash_utils._held_claims)
        self.assertEqual(self.stash.call_GQL.call_args_list[-1].args[1]["input"]["tag_ids"]["mode"], "REMOVE")

    def test_failures_tagged_per_tag_and_logged(self):
        with patch.object(stash_utils, "_append_error_log") as log:
            stash_utils.tag_images_error([("1", 102, "phash failed"), ("2", 102, "phash failed"), ("2", 103, "thumb failed")])
        self.assertEqual(log.call_count, 3)
        inputs = sorted((tuple(c.args[1]["input"]["ids"]), c.args[1]["input"]["tag_ids"]["ids"][0])
                        for c in self.stash.call_GQL.call_args_list)
        self.assertEqual(inputs, [(("1", "2"), "102"), (("2",), "103")])
        self.assertIn("bulkImageUpdate", self.stash.call_GQL.call_args_list[0].args[0])

    def test_dry_run_neither_tags_nor_logs(self):
        self.stash.call_GQL.reset_mock()
        with patch.object(stash_utils, "_append_error_log") as log, patch.object(config, "dry_run", True), \
             patch("builtins.print"):
            stash_utils.tag_images_error([("1", 102, "phash failed")])
        log.assert_not_called()
        self.stash.call_GQL.assert_not_called()


class TestImageWork(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.jpeg = _encode(_noise(1000, 800))
        self.zip_stash = "/stash/g/set.zip"
        self.zip_local = os.path.join(self.dir, "set.zip")
        with zipfile.ZipFile(self.zip_local, "w") as zf:
            zf.writestr("001.jpg", self.jpeg)
            zf.writestr("002.jpg", b"broken")
        image_hash._zip_cache.close()
        ffmpeg_utils.shutdown_event.clear()
        for p in (patch.object(config, "generate_image_phash", True), patch.object(config, "generate_image_thumbnails", True),
                  patch.object(config, "image_thumbnail_path", os.path.join(self.dir, "thumbs")),
                  patch.object(config, "image_batch_size", 5), patch.object(config, "image_workers", 2),
                  patch.object(config, "dry_run", False), patch.object(config, "hashing_error_tag", 102),
                  patch.object(config, "image_discovery", "scan", create=True),
                  patch.object(config, "media_error_tag", 103), patch.object(config, "image_paths", []),
                  patch.object(config, "excluded_paths", []),
                  patch.object(config, "translations", [{"orig": "/stash/", "local": self.dir + "/"}]),
                  patch.object(image_processor, "release_stale_gallery_claims", return_value=[])):
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(os.path.join(self.dir, "g"))
        shutil.move(self.zip_local, os.path.join(self.dir, "g", "set.zip"))
        self.images = [_image(1, self.zip_stash + "/001.jpg", md5="aa" * 16, galleries=[7], zip_path=self.zip_stash),
                       _image(2, self.zip_stash + "/002.jpg", md5="bb" * 16, galleries=[7], zip_path=self.zip_stash)]

    def _run(self, executor_factory, verbose=False):
        import contextlib
        self.out = io.StringIO()
        work = image_processor.ImageWork(executor_factory=executor_factory)
        with patch.object(image_discovery, "max_image_id", return_value=2), \
             patch.object(image_discovery, "_find_images",
                          side_effect=lambda f, ff: self.images if ("galleries" in f or f["id"]["modifier"] == "GREATER_THAN") else []), \
             patch.object(image_processor, "claim_gallery", return_value=True) as claim, \
             patch.object(image_processor, "release_gallery") as release, \
             patch.object(image_processor, "set_phashes") as stored, \
             patch.object(image_processor, "tag_images_error") as tagged, \
             patch.object(config, "verbose", verbose), \
             patch("builtins.print", side_effect=lambda *a, **k: self.out.write(" ".join(map(str, a)) + "\n")), \
             contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(io.StringIO()):
            with patch("random.randint", return_value=1):
                self.assertTrue(work.run_batch())
            self.assertFalse(work.run_batch())          # one pass: nothing left
            work.close()
        return claim, release, stored, tagged

    def test_gallery_end_to_end(self):
        claim, release, stored, tagged = self._run(lambda n: ThreadPoolExecutor(n))
        claim.assert_called_once_with("7")
        release.assert_called_once_with("7")
        (pairs,), _ = stored.call_args
        self.assertEqual(pairs, [("f1", image_hash.phash_image(self.jpeg))])
        failures = tagged.call_args.args[0]
        self.assertEqual(sorted((f[0], f[1]) for f in failures), [("2", 102), ("2", 103)])
        thumb = image_hash.thumbnail_path(config.image_thumbnail_path, "aa" * 16)
        self.assertEqual(Image.open(thumb).size, (640, 512))
        self.assertGreaterEqual(image_stats.run_failed, 1)
        self.assertIn("▶️ Gallery 7 (set.zip): 2 image file(s)", self.out.getvalue())
        self.assertIn("✅ Gallery 7:", self.out.getvalue())

    def test_thumbnail_stage_holds_phashes_and_claim_until_the_move(self):
        stage_dir = os.path.join(self.dir, "stage")
        with patch.object(config, "image_thumbnail_stage", True), \
             patch.object(config, "image_thumbnail_stage_path", stage_dir), \
             patch.object(image_processor, "release_galleries") as released, \
             patch.object(image_processor, "set_phashes") as moved_store:
            import contextlib
            self.out = io.StringIO()
            work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
            with patch.object(image_discovery, "max_image_id", return_value=2), \
                 patch.object(image_discovery, "_find_images",
                              side_effect=lambda f, ff: self.images if ("galleries" in f or f["id"]["modifier"] == "GREATER_THAN") else []), \
                 patch.object(image_processor, "claim_gallery", return_value=True), \
                 patch.object(image_processor, "release_gallery") as release, \
                 patch.object(image_processor, "tag_images_error"), \
                 patch("builtins.print", side_effect=lambda *a, **k: self.out.write(" ".join(map(str, a)) + "\n")), \
                 contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(io.StringIO()), \
                 patch("random.randint", return_value=1):
                self.assertTrue(work.run_batch())
                thumb = image_hash.thumbnail_path(config.image_thumbnail_path, "aa" * 16)
                self.assertFalse(os.path.exists(thumb))                 # staged, not on the share yet
                self.assertTrue(os.path.exists(work._stage.local_path(thumb)))
                moved_store.assert_not_called()                          # phash waits for the thumbnail
                release.assert_not_called()                              # the gallery stays claimed
                self.assertTrue(work._stage.holds("7"))
                self.assertIn("1 thumbnail(s) staged", self.out.getvalue())
                work.close()                                             # end of run: everything is moved
            self.assertEqual(Image.open(thumb).size, (640, 512))
            (pairs,), _ = moved_store.call_args
            self.assertEqual(pairs, [("f1", image_hash.phash_image(self.jpeg))])
            released.assert_called_once_with(["7"])
            self.assertFalse(image_discovery.skip_thumbnail_check)
            self.assertEqual(os.listdir(os.path.join(stage_dir, "thumbnails")), ["aa"])
            self.assertEqual(sorted(os.listdir(stage_dir)), [".lock", "thumbnails"])   # journals gone
            self.assertIn("📤 Moved 1 thumbnail(s)", self.out.getvalue())

    def test_interrupted_batch_still_goes_through_the_stage(self):
        """Ctrl+C mid-batch: the unfinished gallery is recorded in the stage, not stored with its thumbnail left behind."""
        import contextlib
        stage_dir = os.path.join(self.dir, "stage")
        self.out = io.StringIO()
        real_finish, real_result = image_processor.ImageWork._finish, image_processor.ImageWork._result
        calls = []

        def finish(work, unit):
            calls.append((work._stage is not None, unit.remaining))   # the stage must still be open
            return real_finish(work, unit)

        def result(work, future, job):
            ffmpeg_utils.shutdown_event.set()            # Ctrl+C after the first image: the second never starts
            return real_result(work, future, job)
        with patch.object(config, "image_thumbnail_stage", True), \
             patch.object(config, "image_thumbnail_stage_path", stage_dir), \
             patch.object(config, "image_workers", 1), \
             patch.object(image_processor.ImageWork, "_finish", autospec=True, side_effect=finish), \
             patch.object(image_processor.ImageWork, "_result", autospec=True, side_effect=result), \
             patch.object(image_processor, "release_galleries") as released, \
             patch.object(image_processor, "set_phashes") as stored, \
             patch.object(image_discovery, "max_image_id", return_value=2), \
             patch.object(image_discovery, "_find_images",
                          side_effect=lambda f, ff: self.images if ("galleries" in f or f["id"]["modifier"] == "GREATER_THAN") else []), \
             patch.object(image_processor, "claim_gallery", return_value=True), \
             patch.object(image_processor, "release_gallery") as release, \
             patch.object(image_processor, "tag_images_error"), \
             patch("builtins.print", side_effect=lambda *a, **k: self.out.write(" ".join(map(str, a)) + "\n")), \
             contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(io.StringIO()), \
             patch("random.randint", return_value=1):
            work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
            work.run_batch()
            self.assertEqual(calls, [(True, 1)])          # finished on the shutdown path, one image not done
            stored.assert_not_called()                   # nothing stored before its thumbnail is moved
            release.assert_not_called()
            work.close()                                 # the run's end: the move, then the phashes
        (pairs,), _ = stored.call_args
        self.assertEqual(pairs, [("f1", image_hash.phash_image(self.jpeg))])
        released.assert_called_once_with(["7"])
        self.assertTrue(os.path.exists(image_hash.thumbnail_path(config.image_thumbnail_path, "aa" * 16)))

    def test_verbose_shows_a_progress_bar_and_keeps_the_gallery_lines(self):
        with patch("tqdm.tqdm.update", autospec=True, side_effect=lambda bar, n=1: setattr(bar, "n", bar.n + n)) as update:
            self._run(lambda n: ThreadPoolExecutor(n), verbose=True)
        self.assertEqual(update.call_count, 2)                  # one tick per image file
        self.assertIn("▶️ Gallery 7 (set.zip)", self.out.getvalue())

    def _batch(self, free=1000.0, write_error=None, verbose=False):
        """One batch of the two-image gallery with patched free space; returns (work, mocks)."""
        import contextlib
        self.out = io.StringIO()
        work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
        writes = []

        def write(path, data):
            if write_error:
                raise write_error
            writes.append(path)

        with patch.object(image_discovery, "max_image_id", return_value=2), \
             patch.object(image_discovery, "_find_images",
                          side_effect=lambda f, ff: self.images if ("galleries" in f or f["id"]["modifier"] == "GREATER_THAN") else []), \
             patch.object(image_processor, "claim_gallery", return_value=True), \
             patch.object(image_processor, "release_gallery") as release, \
             patch.object(image_processor, "set_phashes") as stored, \
             patch.object(image_processor, "tag_images_error") as tagged, \
             patch.object(image_processor, "free_gb", return_value=free), \
             patch.object(image_hash, "write_atomic", side_effect=write), \
             patch.object(config, "verbose", verbose), \
             patch("builtins.print", side_effect=lambda *a, **k: self.out.write(" ".join(map(str, a)) + "\n")), \
             contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(io.StringIO()), \
             patch("random.randint", return_value=1):
            worked = work.run_batch()
            work.close()
        return work, worked, writes, stored, tagged, release

    def test_low_space_stops_thumbnails_before_the_batch(self):
        with patch.object(config, "image_thumbnail_min_free_gb", 20):
            work, worked, writes, stored, tagged, _ = self._batch(free=5.0)
        self.assertTrue(worked)
        self.assertEqual(writes, [])                               # no thumbnail written
        self.assertIsNone(work.thumb_root)
        self.assertEqual([p[0] for p in stored.call_args.args[0]], ["f1"])   # phashes still stored
        self.assertIn("Image thumbnails stopped for this run: only 5.0 GB is free", self.out.getvalue())
        failures = tagged.call_args.args[0] if tagged.call_args else []
        self.assertNotIn(103, [f[1] for f in failures])            # no media error tags

    def test_low_space_with_thumbnails_only_ends_image_work(self):
        with patch.object(config, "image_thumbnail_min_free_gb", 20), \
             patch.object(config, "generate_image_phash", False):
            work, worked, writes, *_ = self._batch(free=5.0)
        self.assertFalse(worked)
        self.assertTrue(work.exhausted)
        self.assertEqual(writes, [])

    def test_zero_limit_and_enough_space_change_nothing(self):
        for limit, free in ((0, 0.1), (20, 500.0)):
            with patch.object(config, "image_thumbnail_min_free_gb", limit):
                work, worked, writes, *_ = self._batch(free=free)
            self.assertEqual(len(writes), 1, (limit, free))        # 001.jpg; 002.jpg is broken
            self.assertIsNotNone(work.thumb_root)

    def test_full_disk_is_not_an_image_error(self):
        import errno
        with patch.object(config, "image_thumbnail_min_free_gb", 0), \
             patch.object(config, "image_workers", 1):
            work, worked, writes, stored, tagged, release = self._batch(
                write_error=OSError(errno.ENOSPC, "No space left on device"))
        self.assertIsNone(work.thumb_root)
        self.assertIn("is full", self.out.getvalue())
        failures = tagged.call_args.args[0] if tagged.call_args else []
        self.assertEqual([(f[0], f[1]) for f in failures], [("2", 102)])   # only the broken file's phash
        release.assert_called_once_with("7")

    def test_dropping_jobs_mid_batch_closes_their_gallery(self):
        work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
        unit = image_processor._Unit("gallery", "7", [
            {"image_id": "1", "file_id": "f1", "phash": False, "thumb_path": "/t/1.jpg", "sent": True},
            {"image_id": "2", "file_id": "f2", "phash": False, "thumb_path": "/t/2.jpg"}])
        unit.results.append({"image_id": "1", "file_id": "f1", "thumb": "written"})
        work._pending, work._units = deque([(unit, unit.jobs[1])]), [unit]
        with patch.object(work, "_finish") as finish, patch("builtins.print"):
            work._stop_thumbnails("test")
        self.assertEqual(len(unit.jobs), 1)
        self.assertEqual(list(work._pending), [])
        finish.assert_called_once_with(unit)

    def test_real_worker_processes(self):
        # the spawn pool really runs image_hash.process_image in child processes
        claim, release, stored, tagged = self._run(None)
        self.assertEqual(stored.call_args.args[0], [("f1", image_hash.phash_image(self.jpeg))])

    def test_big_images_take_more_slots(self):
        work = image_processor.ImageWork(executor_factory=lambda n: None)
        work.capacity = 4
        self.assertEqual(work._slots({"pixels": 10_000_000}), 1)
        self.assertEqual(work._slots({"pixels": 108_000_000}), 3)
        self.assertEqual(work._slots({"pixels": 500_000_000}), 4)

    def test_worker_count(self):
        with patch.object(config, "image_workers", None), patch("os.cpu_count", return_value=16):
            with patch.object(ffmpeg_utils, "available_memory_mb", return_value=(64000, 65000)):
                self.assertEqual(image_processor.worker_count(), 15)
            with patch.object(ffmpeg_utils, "available_memory_mb", return_value=(4000, 8000)):
                self.assertEqual(image_processor.worker_count(), 2)
        with patch.object(config, "image_workers", 3):
            self.assertEqual(image_processor.worker_count(), 3)

    def test_zip_member_paths(self):
        payload = image_processor.job_payload({"image_id": "1", "file_id": "2", "phash": True, "thumb_path": None,
                                               "stash_path": self.zip_stash + "/sub/x.jpg", "zip_stash_path": self.zip_stash})
        self.assertEqual(payload["zip_path"], os.path.join(self.dir, "g", "set.zip"))
        self.assertEqual(payload["member"], "sub/x.jpg")
        self.assertIsNone(payload["file_path"])


class TestThumbStage(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.share = os.path.join(self.dir, "share")
        self.stored, self.released = [], []
        self.stage = self._open()
        self.addCleanup(self.stage.close)

    def _open(self, store=None):
        return thumb_stage.ThumbStage(os.path.join(self.dir, "stage"), self.share, 1, 60, 4,
                                      store=store or self.stored.extend, release=self.released.extend)

    def _thumb(self, md5, data=b"jpeg"):
        """A worker's staged thumbnail; returns its path on the share."""
        path = image_hash.thumbnail_path(self.share, md5)
        image_hash.write_atomic(self.stage.local_path(path), data)
        return path

    def test_move_puts_thumbnails_on_the_share_then_stores_and_releases(self):
        a, b = self._thumb("ab" * 16), self._thumb("cd" * 16)
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a)])
        self.stage.add("loose", "/x", [("f2", "bbb")], [self.stage.relative(b)])
        self.assertTrue(self.stage.holds("7"))
        self.assertTrue(self.stage.start_move())
        self.assertTrue(self.stage.wait(10))
        for p in (a, b):
            with open(p, "rb") as f:
                self.assertEqual(f.read(), b"jpeg")
            self.assertFalse(os.path.exists(self.stage.local_path(p)))
        self.assertEqual(sorted(self.stored), [("f1", "aaa"), ("f2", "bbb")])
        self.assertEqual(self.released, ["7"])
        self.assertFalse(self.stage.holds("7"))
        self.assertEqual(glob_journals(self.stage.root), [])

    def test_thumbnail_already_on_the_share_is_kept(self):
        a = self._thumb("ab" * 16, b"new")
        image_hash.write_atomic(a, b"old")
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a)])
        self.stage.recover()
        with open(a, "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(self.stored, [("f1", "aaa")])

    def test_phash_waits_when_its_thumbnail_cannot_be_moved(self):
        a, b = self._thumb("ab" * 16), self._thumb("cd" * 16)
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a)])
        self.stage.add("gallery", 8, [("f2", "bbb")], [self.stage.relative(b)])
        real = thumb_stage.write_atomic
        with patch.object(thumb_stage, "write_atomic",
                          side_effect=lambda p, d: (_ for _ in ()).throw(OSError("share gone")) if "cdcd" in p else real(p, d)):
            self.stage.recover(say=lambda m: None)
        self.assertEqual(self.stored, [("f1", "aaa")])
        self.assertEqual(self.released, ["7"])
        self.assertTrue(self.stage.holds("8"))                    # still claimed, waiting for the next move
        self.stage.recover(say=lambda m: None)
        self.assertEqual(self.stored, [("f1", "aaa"), ("f2", "bbb")])
        self.assertEqual(self.released, ["7", "8"])

    def test_phashes_kept_when_stash_is_down(self):
        a = self._thumb("ab" * 16)
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a)])
        with patch.object(self.stage, "_store", side_effect=RuntimeError("Stash down")):
            self.stage.recover(say=lambda m: None)
        self.assertTrue(os.path.exists(a))                       # the thumbnail is on the share...
        self.assertEqual(self.released, [])                      # ...but the gallery waits for its phash
        self.stage.recover(say=lambda m: None)
        self.assertEqual(self.stored, [("f1", "aaa")])
        self.assertEqual(self.released, ["7"])

    def test_a_move_cut_short_is_finished_at_the_next_start(self):
        a, b = self._thumb("ab" * 16), self._thumb("cd" * 16)
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a), self.stage.relative(b)])
        moving = self.stage._rotate()                            # the move started...
        image_hash.write_atomic(a, b"jpeg"); os.remove(self.stage.local_path(a))   # ...one file was moved, then a crash
        self.stage.close()
        stage = self._open()
        self.addCleanup(stage.close)
        self.assertTrue(stage.holds("7"))
        stage.recover(say=lambda m: None)
        self.assertTrue(os.path.exists(b))
        self.assertEqual(self.stored, [("f1", "aaa")])
        self.assertFalse(os.path.exists(moving))

    def test_no_age_limit_when_minutes_is_zero(self):
        import time
        stage = thumb_stage.ThumbStage.__new__(thumb_stage.ThumbStage)
        stage.bytes, stage.oldest, stage.max_bytes, stage.max_seconds = 10, time.time() - 99999, 100, 0
        self.assertFalse(stage.due())

    def test_due_by_size_or_age(self):
        import time
        self.assertFalse(self.stage.due())
        a = self._thumb("ab" * 16)
        self.stage.add("gallery", 7, [], [self.stage.relative(a)])
        self.assertFalse(self.stage.due())
        self.assertTrue(self.stage.due(now=time.time() + 3601))
        self.stage.bytes = 2 * 1024 ** 3
        self.assertTrue(self.stage.due())

    def test_a_line_cut_short_by_a_crash_is_ignored(self):
        a = self._thumb("ab" * 16)
        self.stage.add("gallery", 7, [("f1", "aaa")], [self.stage.relative(a)])
        with open(os.path.join(self.stage.root, thumb_stage.PENDING), "a") as f:
            f.write('{"t": 1, "kind": "gall')
        self.stage.recover(say=lambda m: None)
        self.assertEqual(self.stored, [("f1", "aaa")])

    @unittest.skipUnless(os.name == "posix", "flock")
    def test_one_process_per_stage(self):
        with self.assertRaises(RuntimeError):
            self._open()

    def test_discovery_skips_the_share_check_only_for_images_that_need_a_phash(self):
        root = os.path.join(self.dir, "thumbs")
        image = _image(1, "/g/a.jpg", w=2000, h=1500)
        done = _image(2, "/g/b.jpg", phash="ff", w=2000, h=1500, md5="cd" * 16)
        for md5 in ("ab" * 16, "cd" * 16):
            image_hash.write_atomic(image_hash.thumbnail_path(root, md5), b"x")
        with patch.object(config, "hashing_error_tag", 102), patch.object(config, "media_error_tag", 103), \
             patch.object(config, "image_paths", []):
            self.assertIsNone(image_discovery.image_jobs(image, True, root)[0]["thumb_path"])
            with patch.object(image_discovery, "skip_thumbnail_check", True):
                self.assertIsNotNone(image_discovery.image_jobs(image, True, root)[0]["thumb_path"])
                self.assertEqual(image_discovery.image_jobs(done, True, root), [])   # thumbnail-only: still checked


class TestThumbTodo(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.thumbs = os.path.join(self.dir, "generated", "thumbnails")
        os.makedirs(self.thumbs)
        ffmpeg_utils.shutdown_event.clear()
        self.addCleanup(ffmpeg_utils.shutdown_event.clear)
        p = patch.object(config, "image_thumbnail_todo_path", None, create=True)
        p.start(); self.addCleanup(p.stop)
        # id, md5, w, h, format, gallery, has media error
        self.rows = [
            [1, "ab" + "0" * 30, 2000, 1500, "jpeg", 7, 0],      # missing
            [2, "ab" + "1" * 30, 2000, 1500, "jpeg", 7, 0],      # thumbnail exists
            [3, "cd" + "2" * 30, 500, 400, "jpeg", 8, 0],        # small: no thumbnail wanted
            [4, "cd" + "3" * 30, 2000, 1500, "gif", 8, 0],       # GIF: none
            [5, "cd" + "4" * 30, 2000, 1500, "jpeg", 8, 1],      # media error tag
            [6, "ef" + "5" * 30, 2000, 1500, "png", None, 0],    # missing, in no gallery
        ]
        image_hash.write_atomic(image_hash.thumbnail_path(self.thumbs, "ab" + "1" * 30), b"x")

    def _query(self, page=2):
        calls = []
        def query(sql, args):
            calls.append(args)
            tag, cursor, limit = args
            return [r for r in self.rows if r[0] > cursor][:min(limit, page)]
        return query, calls

    def _sweep(self, **kw):
        query, calls = self._query()
        with patch.object(thumb_todo, "SQL_PAGE", 2):
            total = thumb_todo.sweep(self.thumbs, os.path.join(self.dir, "work"), threads=4,
                                     query_sql=query, media_error_tag=103, say=lambda m: None, **kw)
        return total, calls

    def test_sweep_lists_only_missing_thumbnails(self):
        total, calls = self._sweep()
        self.assertEqual(total, 2)
        out = thumb_todo.todo_dir(self.thumbs)
        self.assertEqual(out, os.path.join(self.dir, "generated", "thumbnail-todo"))
        with open(os.path.join(out, "ab.tsv")) as f:
            self.assertEqual(f.read(), "1\t7\n")
        with open(os.path.join(out, "ef.tsv")) as f:
            self.assertEqual(f.read(), "6\t\n")
        self.assertEqual(os.path.getsize(os.path.join(out, "cd.tsv")), 0)
        self.assertTrue(thumb_todo.Todo.available(out))
        self.assertEqual([c[1] for c in calls], [0, 2, 4, 6])               # id-order pages
        self.assertFalse(os.path.exists(os.path.join(self.dir, "work", "thumbnail-sweep")))

    def test_sweep_goes_on_where_it_stopped(self):
        out = thumb_todo.todo_dir(self.thumbs)
        os.makedirs(out)
        with open(os.path.join(out, "ab.tsv"), "w") as f:
            f.write("99\t9\n")                                   # listed before the stop
        total, _ = self._sweep()
        with open(os.path.join(out, "ab.tsv")) as f:
            self.assertEqual(f.read(), "99\t9\n")
        self.assertEqual(total, 2)                                 # 99 + image 6

    def test_a_new_sweep_replaces_a_complete_list(self):
        self._sweep()
        out = thumb_todo.todo_dir(self.thumbs)
        with open(os.path.join(out, "done-x.txt"), "w") as f:
            f.write("g7\n")
        self._sweep()
        self.assertFalse(os.path.exists(os.path.join(out, "done-x.txt")))

    def test_todo_pages_skip_galleries_other_nodes_did(self):
        self._sweep()
        self.rows.append([7, "ab" + "9" * 30, 2000, 1500, "jpeg", 9, 0])
        out = thumb_todo.todo_dir(self.thumbs)
        with open(os.path.join(out, "ab.tsv"), "a") as f:
            f.write("7\t9\n8\t9\n")
        todo = thumb_todo.Todo(out, host="me")
        self.assertEqual(len(todo), 4)
        self.assertIn(1, todo); self.assertIn("6", todo); self.assertNotIn(2, todo)
        with open(os.path.join(out, "done-other.txt"), "w") as f:
            f.write("g7\ng9")                                     # "g9" still being written
        todo.refresh()
        self.assertTrue(todo.is_done("7")); self.assertFalse(todo.is_done("9"))
        fetched = []
        pages = list(todo.pages(1, set(), lambda ids: (fetched.append(list(ids)), [{"id": str(i)} for i in ids])[1],
                                page_size=10))
        self.assertEqual(sorted(i for chunk in fetched for i in chunk), [6, 7, 8])   # gallery 7 skipped
        with open(os.path.join(out, "done-other.txt"), "a") as f:
            f.write("\n")
        todo.refresh()
        self.assertTrue(todo.is_done("9"))
        todo.mark_done(image_ids=["6"])
        self.assertEqual(todo.remaining(), 0)
        with open(os.path.join(out, "done-me.txt")) as f:
            self.assertEqual(f.read(), "i6\n")

    def test_thumbnail_only_run_from_the_list(self):
        self.rows = [[1, "aa" * 16, 1000, 800, "jpeg", 7, 0], [2, "bb" * 16, 1000, 800, "jpeg", 7, 0]]
        work_dir = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, work_dir)
        jpeg = _encode(_noise(1000, 800))
        zip_stash = "/stash/g/set.zip"
        os.makedirs(os.path.join(work_dir, "g"))
        with zipfile.ZipFile(os.path.join(work_dir, "g", "set.zip"), "w") as zf:
            zf.writestr("001.jpg", jpeg); zf.writestr("002.jpg", jpeg)
        images = [_image(1, zip_stash + "/001.jpg", phash="ff", md5="aa" * 16, galleries=[7], zip_path=zip_stash),
                  _image(2, zip_stash + "/002.jpg", phash="ff", md5="bb" * 16, galleries=[7], zip_path=zip_stash)]
        # image 2's thumbnail is on the share: not on the list, and its job is skipped
        image_hash.write_atomic(image_hash.thumbnail_path(self.thumbs, "bb" * 16), b"old")
        self._sweep()
        out = io.StringIO()
        import contextlib
        image_hash._zip_cache.close()
        settings = dict(generate_image_phash=False, generate_image_thumbnails=True, image_thumbnail_path=self.thumbs,
                        image_batch_size=5, image_workers=2, dry_run=False, hashing_error_tag=102,
                        media_error_tag=103, image_paths=[], excluded_paths=[],
                        image_thumbnail_stage=True, image_thumbnail_stage_path=os.path.join(work_dir, "stage"),
                        translations=[{"orig": "/stash/", "local": work_dir + "/"}])
        with contextlib.ExitStack() as stack:
            for name, value in settings.items():
                stack.enter_context(patch.object(config, name, value))
            stack.enter_context(patch.object(image_processor, "release_stale_gallery_claims", return_value=[]))
            stack.enter_context(patch.object(image_discovery, "_find_images",
                                             side_effect=lambda f, ff, ids=None: [i for i in images if ids is None or int(i["id"]) in ids]))
            stack.enter_context(patch.object(image_processor, "claim_gallery", return_value=True))
            release = stack.enter_context(patch.object(image_processor, "release_gallery"))
            stored = stack.enter_context(patch.object(image_processor, "set_phashes"))
            stack.enter_context(patch.object(image_processor, "tag_images_error"))
            stack.enter_context(patch("builtins.print", side_effect=lambda *a, **k: out.write(" ".join(map(str, a)) + "\n")))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
            self.assertTrue(work.run_batch())
            release.assert_called_once_with("7")                  # released at once: nothing waits
            self.assertEqual(image_discovery.mode, "todo")
            self.assertFalse(work.run_batch())                    # gallery 7 is done
            work.close()
        self.assertIn("📋 Thumbnail to-do list: 1 image(s), 1 not done yet", out.getvalue())
        self.assertIn("1 thumbnail(s) staged", out.getvalue())
        self.assertEqual(Image.open(image_hash.thumbnail_path(self.thumbs, "aa" * 16)).size, (640, 512))
        with open(image_hash.thumbnail_path(self.thumbs, "bb" * 16), "rb") as f:
            self.assertEqual(f.read(), b"old")
        stored.assert_called_once_with([])                        # no phashes in a thumbnail-only run
        with open(os.path.join(thumb_todo.todo_dir(self.thumbs), f"done-{__import__('socket').gethostname()}.txt")) as f:
            self.assertEqual(f.read(), "g7\n")
        self.assertIsNone(image_discovery.thumbnail_todo)


def glob_journals(root):
    import glob
    return glob.glob(os.path.join(root, "*.jsonl"))


@unittest.skipUnless(os.name == "posix", "parent watch is POSIX only")
class TestCrowdedJump(unittest.TestCase):
    """A node whose batch is mostly galleries other nodes hold or just finished moves to a new place."""

    def setUp(self):
        for p in (patch.object(config, "generate_image_phash", True),
                  patch.object(config, "generate_image_thumbnails", False),   # no disk checks
                  patch.object(config, "image_workers", 1), patch.object(config, "dry_run", False)):
            p.start()
            self.addCleanup(p.stop)

    def _batch(self, held, finished=0, found=10, mode="sql", jumps=0):
        """Galleries 1..held are claimed by other nodes, the next `finished` have no work left."""
        work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
        work._jumps = jumps
        work.units = iter([])                        # a pass in progress
        out = io.StringIO()
        with patch.object(image_discovery, "mode", mode), \
             patch.object(image_discovery, "gallery_jobs",
                          side_effect=lambda g, *a: [] if int(g) <= held + finished else [{"image_id": g}]), \
             patch.object(image_processor, "claim_gallery", side_effect=lambda g: int(g) > held), \
             patch.object(image_processor, "release_gallery"), \
             patch("builtins.print", side_effect=lambda *a, **k: out.write(" ".join(map(str, a)) + "\n")):
            units = work._prepare([("gallery", str(g), None) for g in range(1, found + 1)])
            work._jump_if_crowded()
        work.close()
        self.assertEqual(len(units), found - held - finished)
        return work, out.getvalue()

    def test_mostly_taken_batch_moves_to_a_new_place(self):
        work, out = self._batch(held=6)
        self.assertIsNone(work.units)            # the next batch starts a new pass at a random id
        self.assertEqual(work._jumps, 1)
        self.assertIn("6 of 10 galleries were being done or just done by other nodes", out)

    def test_galleries_finished_meanwhile_count_as_crowded(self):
        work, out = self._batch(held=2, finished=3)
        self.assertEqual(work._jumps, 1)
        self.assertIn("5 of 10 galleries", out)

    def test_no_jump_below_half_or_below_the_minimum_or_in_a_scan(self):
        for held, finished, found, mode, jumps in ((2, 2, 10, "sql", 0), (4, 0, 5, "sql", 0), (8, 0, 10, "scan", 0),
                                                   (8, 0, 10, "filter", 0),
                                                   (8, 0, 10, "sql", image_processor.MAX_JUMPS)):
            work, out = self._batch(held=held, finished=finished, found=found, mode=mode, jumps=jumps)
            self.assertIsNotNone(work.units, (held, finished, found, mode, jumps))
            self.assertNotIn("🔀", out)

    def test_run_batch_jumps_and_does_not_announce_the_new_search(self):
        work = image_processor.ImageWork(executor_factory=lambda n: ThreadPoolExecutor(n))
        out = io.StringIO()
        passes = [iter([("gallery", str(g), None) for g in range(1, 11)]), iter([])]
        with patch.object(image_discovery, "iter_work_units", side_effect=lambda *a: passes.pop(0)), \
             patch.object(image_discovery, "mode", "sql"), \
             patch.object(image_processor, "release_stale_gallery_claims"), \
             patch.object(image_processor, "claim_gallery", return_value=False), \
             patch.object(config, "image_batch_size", 10), \
             patch("builtins.print", side_effect=lambda *a, **k: out.write(" ".join(map(str, a)) + "\n")):
            self.assertTrue(work.run_batch())        # all ten held by others: jump
            self.assertFalse(work.run_batch())       # the new pass: nothing left
        work.close()
        self.assertEqual(passes, [])
        self.assertEqual(out.getvalue().count("Looking for images"), 1)
        self.assertIn("🔀 10 of 10", out.getvalue())


class TestOrphanedWorkers(unittest.TestCase):
    def test_workers_exit_when_the_main_process_dies(self):
        import subprocess
        import time
        project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script = "\n".join([
            "import os, sys, multiprocessing",
            "from concurrent.futures import ProcessPoolExecutor, wait",
            f"sys.path.insert(0, {project!r})",
            "from helpers import image_hash",
            "if __name__ == '__main__':",
            "    pool = ProcessPoolExecutor(2, mp_context=multiprocessing.get_context('spawn'),",
            "                               initializer=image_hash.worker_init, initargs=(os.getpid(),))",
            "    futures = [pool.submit(os.getpid) for _ in range(6)]",
            "    # more workers may still be starting when the main process dies below",
            "    print(' '.join(sorted({str(f.result()) for f in futures})), flush=True)",
            "    os._exit(0)    # like a forced quit: no pool shutdown",
        ])
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
        pids = {int(p) for p in out.stdout.split()}
        self.assertTrue(pids, out.stderr)
        deadline = time.monotonic() + 15      # workers check every PARENT_CHECK_SECONDS (2 s)
        while time.monotonic() < deadline and any(_alive(p) for p in pids):
            time.sleep(0.2)
        self.assertFalse([p for p in pids if _alive(p)])


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return True


class TestNormalRunOrder(unittest.TestCase):
    """image_order: 'alternate' puts an image batch after every scene batch, 'after' waits for the scenes."""

    def _run(self, order, scene_batches=2, image_batches=2, once=False, counts=None, image_error=False):
        import phash_videohasher_main as main_mod
        events = []
        # Scenes waiting, one value per get_total_scene_count call; 0 once used up
        counts = iter(counts if counts is not None else [5] * scene_batches)

        class FakeImages:
            exhausted = False

            def __init__(self):
                self.left = image_batches

            def run_batch(self):
                if image_error:
                    events.append("image-error")
                    raise ConnectionError("database is locked")
                if self.left == 0:
                    self.exhausted = True
                    events.append("images-done")
                    return False
                self.left -= 1
                events.append("images")
                return True

            def close(self):
                pass

        args = MagicMock(retry_errors=False)
        with patch.object(config, "image_order", order), patch.object(config, "once", once), \
             patch.object(config, "dry_run", False), patch.object(config, "batch_sleep", 0), \
             patch.object(config, "filemask", None), \
             patch.object(main_mod, "_normal_run_images", return_value=FakeImages()), \
             patch.object(main_mod, "_release_stale_claims"), \
             patch.object(main_mod, "get_total_scene_count", side_effect=lambda: next(counts, 0)), \
             patch.object(main_mod, "discover_scenes", return_value=[{"id": "1"}]), \
             patch.object(main_mod, "run_batch", side_effect=lambda *a, **k: events.append("scenes")), \
             patch.object(main_mod.StashOutage, "FIRST_WAIT", 0), \
             patch.object(main_mod.ffmpeg_utils, "clean_tmp"), patch("builtins.print"):
            self.exit_code = main_mod.run_scenes(args, False, None)
        return events

    def test_alternate(self):
        self.assertEqual(self._run("alternate"), ["scenes", "images", "scenes", "images", "images-done"])

    def test_after(self):
        self.assertEqual(self._run("after"), ["scenes", "scenes", "images", "images", "images-done"])

    def test_once(self):
        self.assertEqual(self._run("alternate", once=True), ["scenes", "images"])
        self.assertEqual(self._run("after", once=True), ["scenes"])
        self.assertEqual(self._run("after", scene_batches=0, once=True), ["images"])

    def test_new_scenes_come_back_before_the_next_image_batch(self):
        # 5 waiting, then none (images start), none, then 2 new ones arrive
        events = self._run("after", image_batches=3, counts=[5, 0, 0, 2, 2])
        self.assertEqual(events, ["scenes", "images", "images", "scenes", "images", "images-done"])

    def test_image_error_still_honours_once(self):
        self.assertEqual(self._run("alternate", once=True, image_error=True), ["scenes", "image-error"])

    def test_image_errors_are_not_reset_by_working_scene_batches(self):
        import phash_videohasher_main as main_mod
        limit = main_mod.StashOutage.MAX_FAILURES
        events = self._run("alternate", counts=[5] * (limit + 5), image_error=True)
        self.assertEqual(events.count("image-error"), limit)
        self.assertEqual(self.exit_code, 1)

    def test_images_mode_needs_image_work_enabled(self):
        import phash_videohasher_main as main_mod
        from tests.test_followups import _run
        with patch.object(config, "generate_image_phash", False), \
             patch.object(config, "generate_image_thumbnails", False), patch("builtins.print"):
            self.assertEqual(_run(["--images"]), 1)
        with patch.object(config, "generate_image_phash", False), patch("builtins.print"):
            self.assertEqual(_run(["--images", "--standalone-sprites", "--generate-image-phash"]), 1)


if __name__ == "__main__":
    unittest.main()
