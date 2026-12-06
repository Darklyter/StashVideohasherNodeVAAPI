"""
Batch 5 enhancements:
- stale in-process claims are released by age at startup; live claims are kept
- --clear-hashing-tags asks for confirmation when interactive
- --status, whole-run totals, exit code 1 when every item of a run failed
- VAAPI sprite frames are grabbed in batches (hw_extract_frames)
- opt-in keyframe-only sprite seeking, with exact-frame fallback
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import phash_videohasher_main as main_mod
from helpers import ffmpeg_utils, stash_utils, vaapi_utils
from helpers.statistics import BatchStatistics
from helpers.video_sprite_generator import VideoSpriteGenerator

FFMPEG = shutil.which("ffmpeg")
VAAPI_DEVICE = "/dev/dri/renderD128"
HAVE_VAAPI = bool(FFMPEG) and os.path.exists(VAAPI_DEVICE) and vaapi_utils.vaapi_available()[0]


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True, timeout=300)


class TestStaleClaims(unittest.TestCase):
    NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone(timedelta(hours=-5)))

    def _scenes(self):
        return [{"id": "1", "updated_at": "2026-12-06T11:30:00-05:00"},   # 0.5 h: live
                {"id": "2", "updated_at": "2026-12-06T02:00:00-05:00"},   # 10 h: stale
                {"id": "3", "updated_at": "2026-12-01T17:00:00Z"},        # days: stale
                {"id": "4", "updated_at": None}]                          # unknown: keep

    def test_only_old_claims_are_stale(self):
        with patch.object(stash_utils, "get_hashing_scenes", return_value=self._scenes()):
            stale = stash_utils.stale_claims(6, now=self.NOW)
        self.assertEqual([sid for sid, _ in stale], ["2", "3"])

    def test_release_clears_only_stale_in_one_request(self):
        fake = MagicMock()
        with patch.object(stash_utils, "get_hashing_scenes", return_value=self._scenes()), \
             patch.object(stash_utils, "stash", fake), patch.object(config, "dry_run", False), \
             patch.object(config, "stale_claim_hours", 6, create=True), \
             patch.object(stash_utils, "datetime", MagicMock(now=lambda: MagicMock(astimezone=lambda: self.NOW),
                                                             fromisoformat=datetime.fromisoformat)):
            released = stash_utils.release_stale_claims()
        self.assertEqual([sid for sid, _ in released], ["2", "3"])
        fake.update_scenes.assert_called_once()
        self.assertEqual(fake.update_scenes.call_args.args[0]["ids"], ["2", "3"])

    def test_disabled_with_zero(self):
        with patch.object(config, "stale_claim_hours", 0, create=True), \
             patch.object(stash_utils, "get_hashing_scenes") as get:
            self.assertEqual(stash_utils.release_stale_claims(), [])
        get.assert_not_called()

    def test_runs_release_stale_claims_and_survive_errors(self):
        ffmpeg_utils.shutdown_event.clear()
        with patch.object(main_mod, "release_stale_claims", side_effect=ConnectionError("down")) as rel, \
             patch.object(main_mod, "get_total_scene_count", return_value=0), \
             patch.object(main_mod.ffmpeg_utils, "clean_tmp"):
            self.assertEqual(main_mod.run_scenes(MagicMock(retry_errors=False), False, None), 0)
        rel.assert_called_once()


class TestClearHashingTagsConfirmation(unittest.TestCase):
    def _args(self, argv):
        captured = {}
        with patch.object(main_mod, "_run", side_effect=lambda a: captured.setdefault("args", a) and 0), \
             patch.object(main_mod.signal, "signal"), patch.object(main_mod.ffmpeg_utils, "clean_tmp"), \
             patch.object(main_mod, "reset_terminal"), patch.object(sys, "argv", ["prog"] + argv):
            with self.assertRaises(SystemExit):
                main_mod.main()
        return captured["args"]

    def test_interactive_needs_yes(self):
        args = self._args(["--clear-hashing-tags"])
        clear = MagicMock()
        with patch("helpers.vaapi_utils.vaapi_available", return_value=(False, None)), \
             patch.object(main_mod, "get_hashing_scenes", return_value=[{"id": "1"}]), \
             patch.object(main_mod, "clear_hashing_tags", clear), \
             patch.object(main_mod.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", return_value="no"):
            self.assertEqual(main_mod._run(args), 1)
        clear.assert_not_called()


class TestRunTotalsAndStatus(unittest.TestCase):
    def test_exit_code_when_everything_failed(self):
        stats = BatchStatistics()
        stats.start_batch(2)
        stats.record_failure()
        stats.record_failure()
        self.assertEqual(stats.run_exit_code(), 1)
        stats.start_batch(1)
        stats.record_success(1.0)
        self.assertEqual(stats.run_exit_code(), 0)
        self.assertIn("1 succeeded, 2 failed in 2 batch(es)", stats.run_summary())

    def test_nothing_ran_is_success(self):
        self.assertEqual(BatchStatistics().run_exit_code(), 0)
        self.assertIsNone(BatchStatistics().run_summary())

    def test_status(self):
        fake = MagicMock()
        fake.find_scenes.return_value = (3, [])
        with patch.object(main_mod, "stash", fake), \
             patch.object(main_mod, "get_total_scene_count", return_value=12), \
             patch.object(main_mod, "stale_claims", return_value=[("1", 0.5), ("2", 9.0)]), \
             patch.object(config, "stale_claim_hours", 6, create=True), \
             patch.object(config, "hashing_tag", 101), patch.object(config, "hashing_error_tag", 102), \
             patch.object(config, "cover_error_tag", 103), patch.object(config, "media_error_tag", 104, create=True), \
             patch("builtins.print") as out:
            self.assertEqual(main_mod.show_status(), 0)
        text = "\n".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("waiting for a phash: 12", text)
        self.assertIn("In process now: 2 (oldest 9.0h, 1 older than 6h", text)
        self.assertIn("phash errors", text)


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class TestSpriteExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.clip = os.path.join(cls.dir, "clip.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=8", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", cls.clip)
        # 14 minutes at 2 fps with a 150 s GOP: frames are 10.4 s apart, and the
        # last ones fall after the last keyframe
        cls.long = os.path.join(cls.dir, "long.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=160x120:r=2:d=840", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "300", cls.long)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        for p in (patch.object(config, "verbose", False), patch.object(ffmpeg_utils, "cuda_decode", False)):
            p.start()
            self.addCleanup(p.stop)

    def _generate(self, video, name, **kw):
        sprite = os.path.join(self.dir, f"{name}_sprite.jpg")
        vtt = os.path.join(self.dir, f"{name}_thumbs.vtt")
        gen = VideoSpriteGenerator(video, sprite, vtt, name, "ffmpeg", "ffprobe", **kw)
        gen.generate_sprite()
        with open(vtt) as f:
            return gen, f.read()

    @unittest.skipUnless(HAVE_VAAPI, "needs a VAAPI device")
    def test_vaapi_frames_are_batched(self):
        with patch.object(ffmpeg_utils, "hw_extract_frames", wraps=ffmpeg_utils.hw_extract_frames) as batched:
            gen, vtt = self._generate(self.clip, "vaapi", use_vaapi=True, vaapi_device=VAAPI_DEVICE)
        batched.assert_called_once()
        self.assertEqual(gen.hw_decode, "vaapi")
        self.assertEqual(vtt.count("#xywh="), 81)

    def test_fast_seek_uses_keyframes_and_falls_back_for_missing_frames(self):
        commands = []
        real_run = ffmpeg_utils.run

        def recording_run(cmd, **kw):
            commands.append(cmd)
            return real_run(cmd, **kw)

        with patch.object(config, "sprite_fast_seek", True, create=True), \
             patch.object(ffmpeg_utils, "run", recording_run):
            _, vtt = self._generate(self.long, "fast")
        self.assertEqual(vtt.count("#xywh="), 81)
        grabs = [c for c in commands if "-frames:v" in c]
        fast = [c for c in grabs if "-skip_frame" in c]
        self.assertEqual(len(fast), 81)
        self.assertGreater(len(grabs), 81, "frames after the last keyframe should be re-grabbed exactly")

    def test_fast_seek_not_used_for_short_videos(self):
        commands = []
        real_run = ffmpeg_utils.run

        def recording_run(cmd, **kw):
            commands.append(cmd)
            return real_run(cmd, **kw)

        with patch.object(config, "sprite_fast_seek", True, create=True), \
             patch.object(ffmpeg_utils, "run", recording_run):
            self._generate(self.clip, "short")
        self.assertFalse(any("-skip_frame" in c for c in commands))


if __name__ == "__main__":
    unittest.main()
