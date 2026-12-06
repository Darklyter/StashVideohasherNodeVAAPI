"""
Batch 2: the right scenes get processed.
- every file of a scene without a phash is hashed; files that have one are not
- a scene is processed at most once per run
- sprite/preview failures use media_error_tag and do not block markers
- error retry/clear and the standalone scans respect excluded_paths and --filemask
- --filemask means the same thing client-side and server-side
- tag ids are validated; batch-size flags reject values below 1
"""

import os
import re
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import scene_discovery, scene_processor, stash_utils


def _file(fid, path, phash=None):
    fps = [{"type": "oshash", "value": "abc" + fid}]
    if phash:
        fps.append({"type": "phash", "value": phash})
    return {"id": fid, "path": path, "fingerprints": fps}


class _SceneTest(unittest.TestCase):
    def setUp(self):
        stash_utils._failed_this_run.clear()
        stash_utils._done_this_run.clear()
        self.dir = tempfile.mkdtemp()
        self.paths = []
        for name in ("a.mp4", "b.mp4"):
            path = os.path.join(self.dir, name)
            open(path, "wb").close()
            self.paths.append(path)
        self.updates = []
        self.tags = []
        for p in (patch.object(scene_processor, "translate_path", side_effect=lambda p: p),
                  patch.object(scene_processor, "is_scene_claimed", return_value=False),
                  patch.object(scene_processor, "claim_scene"),
                  patch.object(scene_processor, "release_scene"),
                  patch.object(scene_processor, "log_scene_failure"),
                  patch.object(scene_processor, "_compute_phash", return_value="feedface"),
                  patch.object(scene_processor, "update_phash",
                               side_effect=lambda fid, h: self.updates.append(fid)),
                  patch.object(scene_processor, "tag_scene_error",
                               side_effect=lambda sid, tag, msg=None: self.tags.append(tag)),
                  patch.object(config, "dry_run", False),
                  patch.object(config, "generate_sprite", False),
                  patch.object(config, "generate_preview", False),
                  patch.object(config, "generate_markers", False)):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def scene(self, *files):
        return {"id": "5", "files": list(files), "paths": {"screenshot": None}}


class TestMultiFileScenes(_SceneTest):
    def test_only_unhashed_files_are_hashed(self):
        out = scene_processor.process_scene(self.scene(_file("1", self.paths[0], "aaaa"), _file("2", self.paths[1])))
        self.assertTrue(out["success"])
        self.assertEqual(self.updates, ["2"])

    def test_all_unhashed_files_are_hashed(self):
        scene_processor.process_scene(self.scene(_file("1", self.paths[0]), _file("2", self.paths[1])))
        self.assertEqual(self.updates, ["1", "2"])

    def test_cover_only_retry_does_not_rehash(self):
        out = scene_processor.process_scene(self.scene(_file("1", self.paths[0], "aaaa")))
        self.assertTrue(out["success"])
        self.assertEqual(self.updates, [])

    def test_missing_secondary_file_is_an_error(self):
        missing = os.path.join(self.dir, "gone.mp4")
        out = scene_processor.process_scene(self.scene(_file("1", self.paths[0]), _file("2", missing)))
        self.assertFalse(out["success"])
        self.assertEqual(self.updates, ["1"])
        self.assertEqual(self.tags, [config.hashing_error_tag])

    def test_excluded_secondary_file_is_skipped(self):
        skip = os.path.join(self.dir, "skip") + os.sep
        with patch.object(config, "excluded_paths", [skip]):
            out = scene_processor.process_scene(
                self.scene(_file("1", self.paths[0]), _file("2", os.path.join(skip, "c.mp4"))))
        self.assertTrue(out["success"])
        self.assertEqual(self.updates, ["1"])
        self.assertEqual(self.tags, [])

    def test_scene_is_processed_once_per_run(self):
        scene = self.scene(_file("1", self.paths[0]))
        scene_processor.process_scene(scene)
        self.assertTrue(stash_utils.skip_this_run("5"))
        fake = MagicMock()
        fake.find_scenes.return_value = [scene]
        with patch.object(scene_discovery, "stash", fake), \
             patch.object(scene_discovery, "scene_matches_local_filters", return_value=True):
            self.assertEqual(scene_discovery.discover_scenes(total_count=1), [])


class TestMediaErrorTag(_SceneTest):
    def test_sprite_failure_uses_media_tag_and_markers_still_run(self):
        markers = MagicMock(return_value=[])
        with patch.object(config, "generate_sprite", True), \
             patch.object(config, "generate_markers", True), \
             patch.object(config, "sprite_path", self.dir), \
             patch.object(config, "media_error_tag", 15700, create=True), \
             patch.object(scene_processor, "VideoSpriteGenerator", side_effect=RuntimeError("bad frame")), \
             patch("helpers.stash_utils.get_scene_markers_with_files", markers):
            out = scene_processor.process_scene(self.scene(_file("1", self.paths[0])))
        self.assertFalse(out["success"])
        self.assertEqual(self.tags, [15700])
        markers.assert_called_once()

    def test_media_error_is_tagged_after_the_markers(self):
        # Tagging the error drops the claim, so it must wait for the markers
        order = []
        markers = MagicMock(side_effect=lambda sid: order.append("markers") or [])
        scene_processor.tag_scene_error.side_effect = lambda sid, tag, msg=None: order.append(("tag", tag, msg))
        with patch.object(config, "generate_sprite", True), \
             patch.object(config, "generate_preview", True), \
             patch.object(config, "generate_markers", True), \
             patch.object(config, "sprite_path", self.dir), \
             patch.object(config, "preview_path", self.dir), \
             patch.object(config, "media_error_tag", 15700, create=True), \
             patch.object(scene_processor, "VideoSpriteGenerator", side_effect=RuntimeError("bad frame")), \
             patch.object(scene_processor, "PreviewVideoGenerator", side_effect=RuntimeError("bad clip")), \
             patch("helpers.stash_utils.get_scene_markers_with_files", markers):
            scene_processor.process_scene(self.scene(_file("1", self.paths[0])))
        self.assertEqual(order, ["markers", ("tag", 15700, "sprite: bad frame; preview: bad clip")])

    def test_media_tag_falls_back_to_hashing_error_tag(self):
        with patch.object(config, "media_error_tag", None, create=True):
            self.assertEqual(stash_utils.media_error_tag(), config.hashing_error_tag)


class TestErrorScenesAndFilters(unittest.TestCase):
    def setUp(self):
        stash_utils._failed_this_run.clear()

    def test_error_scenes_respect_filters_and_include_media_tag(self):
        fake = MagicMock()
        fake.find_scenes.return_value = [
            {"id": "1", "files": [{"path": "/data/keep/x.mp4"}]},
            {"id": "2", "files": [{"path": "/data/skip/y.mp4"}]},
            {"id": "3", "files": [{"path": "/data/keep/other.mkv"}]},
        ]
        with patch.object(stash_utils, "stash", fake), \
             patch.object(config, "excluded_paths", ["/data/skip/"]), \
             patch.object(config, "filemask", "*.mp4"), \
             patch.object(config, "media_error_tag", 15700, create=True):
            scenes = stash_utils.get_error_scenes()
        self.assertEqual([s["id"] for s in scenes], ["1"])
        self.assertIn(15700, fake.find_scenes.call_args.kwargs["f"]["tags"]["value"])

    def test_clear_error_tags_removes_every_error_tag(self):
        fake = MagicMock()
        with patch.object(stash_utils, "stash", fake), patch.object(config, "dry_run", False), \
             patch.object(config, "media_error_tag", 15700, create=True):
            stash_utils.clear_error_tags(["1", "2"])
        removed = {c.args[0]["tag_ids"]["ids"] for c in fake.update_scenes.call_args_list}
        self.assertEqual(removed, {config.hashing_error_tag, config.cover_error_tag, 15700})
        self.assertTrue(all(c.args[0]["ids"] == ["1", "2"] for c in fake.update_scenes.call_args_list))

    def test_filemask_brackets_agree_with_server_regex(self):
        with patch.object(config, "filemask", "[1080p]*"):
            server = stash_utils._glob_to_regex(config.filemask)
            for path, expected in (("/v/[1080p] movie.mp4", True), ("/v/1 movie.mp4", False),
                                   ("/v/p movie.mp4", False)):
                self.assertEqual(stash_utils.matches_filemask(path), expected, path)
                self.assertEqual(re.search(server, path) is not None, expected, path)

    def test_standalone_scan_skips_media_errors_failed_and_masked(self):
        def scene(sid, path, tags=()):
            return {"id": sid, "tags": [{"id": t} for t in tags],
                    "files": [{"path": path, "fingerprints": [{"type": "oshash", "value": "h" + sid}]}]}
        library = [scene("1", "/v/a.mp4"), scene("2", "/v/b.mp4", [15700]),
                   scene("3", "/v/c.mp4"), scene("4", "/v/d.mkv")]
        fake = MagicMock()
        fake.find_scenes.side_effect = lambda f, filter, fragment, get_count=False: \
            (len(library), []) if get_count else library
        stash_utils.mark_failed_this_run("3")
        with patch.object(stash_utils, "stash", fake), patch.object(config, "filemask", "*.mp4"), \
             patch.object(config, "media_error_tag", 15700, create=True):
            ids = [s["id"] for s, *_ in stash_utils.iter_scenes_with_files(page_size=100)]
        self.assertEqual(ids, ["1"])


class TestCheckTags(unittest.TestCase):
    def _check(self, known, **tags):
        fake = MagicMock()
        fake.call_GQL.side_effect = lambda q, v: {"findTag": {"id": v["id"]} if v["id"] in known else None}
        values = dict(hashing_tag=1, hashing_error_tag=2, cover_error_tag=3, media_error_tag=None)
        values.update(tags)
        patches = [patch.object(config, k, v, create=True) for k, v in values.items()]
        for p in patches:
            p.start()
        try:
            with patch.object(stash_utils, "stash", fake):
                return stash_utils.check_tags()
        finally:
            for p in patches:
                p.stop()

    def test_valid(self):
        self.assertEqual(self._check({1, 2, 3}), [])

    def test_unset_duplicate_and_unknown(self):
        problems = self._check({1, 2}, hashing_error_tag=0, cover_error_tag=1, media_error_tag=9)
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(any("not set" in p for p in problems))
        self.assertTrue(any("both 1" in p for p in problems))
        self.assertTrue(any("no tag with that id" in p for p in problems))


class TestBatchSizeFlags(unittest.TestCase):
    def test_zero_or_negative_rejected(self):
        import phash_videohasher_main as main_mod
        for flag in ("--sprite-batch-size", "--preview-batch-size"):
            for value in ("0", "-3"):
                args = MagicMock(windows=False, generate_sprite=False, generate_preview=False,
                                 dry_run=None, verbose=None, once=None, debug=None, generate_markers=None,
                                 batch_size=None, max_workers=None, marker_batch_size=None,
                                 batch_sleep=None, filemask=None, sprite_batch_size=None,
                                 preview_batch_size=None)
                setattr(args, flag.lstrip("-").replace("-", "_"), int(value))
                with self.assertRaises(SystemExit):
                    main_mod.apply_cli_args(args)


if __name__ == "__main__":
    unittest.main()
