"""
A scene that fails is tried at most once per run, even when the error tag
cannot be written to Stash or nothing is written (--dry-run).
"""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import scene_discovery, scene_processor, stash_utils


def _scene(scene_id, path="/data/video.mp4"):
    return {"id": str(scene_id),
            "files": [{"id": "f" + str(scene_id), "path": path,
                       "fingerprints": [{"type": "oshash", "value": "abc123"}]}]}


class TestFailedThisRun(unittest.TestCase):
    def setUp(self):
        stash_utils._failed_this_run.clear()
        self.log = tempfile.NamedTemporaryFile(delete=False)
        self.log.close()
        self.patches = [patch.object(config, "error_log_path", self.log.name)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.unlink(self.log.name)
        stash_utils._failed_this_run.clear()

    def test_tagging_failure_does_not_raise_and_marks_scene(self):
        fake = MagicMock()
        fake.update_scenes.side_effect = ConnectionError("Stash down")
        with patch.object(stash_utils, "stash", fake), patch.object(config, "dry_run", False):
            stash_utils.tag_scene_error(7, 99, "boom")
        self.assertTrue(stash_utils.failed_this_run(7))
        self.assertTrue(stash_utils.failed_this_run("7"))
        with open(self.log.name, encoding="utf-8") as f:
            self.assertIn("Scene 7: boom", f.read())

    def test_dry_run_marks_scene(self):
        with patch.object(config, "dry_run", True):
            stash_utils.tag_scene_error(8, 99)
        self.assertTrue(stash_utils.failed_this_run(8))

    def test_discovery_skips_failed_scenes(self):
        fake = MagicMock()
        fake.find_scenes.return_value = [_scene(1), _scene(2), _scene(3)]
        stash_utils.mark_failed_this_run(2)
        with patch.object(scene_discovery, "stash", fake), \
             patch.object(scene_discovery, "scene_matches_local_filters", return_value=True):
            batch = scene_discovery.discover_scenes(total_count=3)
        self.assertEqual([s["id"] for s in batch], ["1", "3"])

    def test_missing_file_error_names_both_paths(self):
        tagged = []
        with patch.object(scene_processor, "translate_path", return_value="/mnt/media/gone.mp4"), \
             patch.object(scene_processor, "log_scene_failure"), \
             patch.object(scene_processor, "tag_scene_error",
                          side_effect=lambda sid, tag, msg=None: tagged.append(msg)):
            out = scene_processor.process_scene(_scene(5, "/data/gone.mp4"))
        self.assertFalse(out["success"])
        self.assertIn("/data/gone.mp4", tagged[0])
        self.assertIn(os.path.normpath("/mnt/media/gone.mp4"), tagged[0])


if __name__ == "__main__":
    unittest.main()
