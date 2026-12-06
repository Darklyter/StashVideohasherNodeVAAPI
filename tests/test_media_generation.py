"""
Batch 3: generated media is correct. Uses real ffmpeg on small synthetic clips.
- sprites work on very short clips and on files whose audio outlasts the video
- previews are planned from the video stream's length; clips without video are dropped
- rotated (phone) videos are never GPU-decoded for previews or marker clips
- standalone modes claim scenes (counted per scene) and scan from a random page
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import ffmpeg_utils, stash_utils
from helpers.marker_generator import MarkerGenerator
from helpers.preview_video_generator import PreviewVideoGenerator
from helpers.video_sprite_generator import VideoSpriteGenerator

FFMPEG = shutil.which("ffmpeg")


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True, timeout=120)


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "needs ffmpeg/ffprobe")
class TestMediaFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        d = cls.dir
        cls.short = os.path.join(d, "short.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=2", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", cls.short)
        cls.long_audio = os.path.join(d, "long_audio.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=4", "-f", "lavfi", "-i", "sine=d=10",
                "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", cls.long_audio)
        cls.mkv = os.path.join(d, "video.mkv")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=3", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", cls.mkv)
        cls.landscape = os.path.join(d, "land.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=6", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", cls.landscape)
        cls.rotated = os.path.join(d, "rot.mp4")
        _ffmpeg("-display_rotation", "90", "-i", cls.landscape, "-c", "copy", cls.rotated)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        for p in (patch.object(config, "verbose", False), patch.object(config, "max_workers", 4),
                  patch.object(ffmpeg_utils, "cuda_decode", False)):
            p.start()
            self.addCleanup(p.stop)

    # ── durations ──
    def test_video_duration_ignores_longer_audio(self):
        self.assertAlmostEqual(ffmpeg_utils.probe_duration(self.long_audio), 10, delta=0.2)
        self.assertAlmostEqual(ffmpeg_utils.probe_video_duration(self.long_audio), 4, delta=0.2)

    def test_video_duration_of_mkv(self):
        self.assertAlmostEqual(ffmpeg_utils.probe_video_duration(self.mkv), 3, delta=0.2)

    def test_has_video_frames(self):
        audio_only = os.path.join(self.dir, "audio_only.mp4")
        _ffmpeg("-ss", "6", "-i", self.long_audio, "-t", "1", "-c:a", "aac", "-vn", audio_only)
        self.assertTrue(ffmpeg_utils.has_video_frames(self.short))
        self.assertFalse(ffmpeg_utils.has_video_frames(audio_only))

    # ── sprites ──
    def _sprite(self, video, name):
        sprite = os.path.join(self.dir, f"{name}_sprite.jpg")
        vtt = os.path.join(self.dir, f"{name}_thumbs.vtt")
        VideoSpriteGenerator(video, sprite, vtt, name, "ffmpeg", "ffprobe").generate_sprite()
        from PIL import Image
        with Image.open(sprite) as img, open(vtt) as f:
            return img.size, f.read()

    def test_sprite_of_very_short_clip(self):
        size, vtt = self._sprite(self.short, "short")
        self.assertEqual(size, (160 * 9, 120 * 9))
        self.assertEqual(vtt.count("#xywh="), 81)

    def test_sprite_when_audio_outlasts_video(self):
        size, vtt = self._sprite(self.long_audio, "longaudio")
        self.assertEqual(vtt.count("#xywh="), 81)
        h, m, sec = [line for line in vtt.splitlines() if "-->" in line][-1].split(" --> ")[1].split(":")
        self.assertAlmostEqual(int(h) * 3600 + int(m) * 60 + float(sec), 4.0, delta=0.1)

    # ── previews ──
    def test_preview_with_audio_outlasting_video(self):
        out = os.path.join(self.dir, "preview_longaudio.mp4")
        PreviewVideoGenerator(self.long_audio, out, "pla", preview_clips=6, clip_length=0.5,
                              skip_seconds=0, include_audio=True).generate_preview()
        self.assertTrue(ffmpeg_utils.has_video_frames(out))
        self.assertLessEqual(ffmpeg_utils.probe_video_duration(out), 3.5)

    def test_rotated_video_is_not_gpu_decoded_for_previews(self):
        fake_hw = (["-hwaccel", "x"], ["-c:v", "x"])
        with patch.object(ffmpeg_utils, "h264_hw_decode_args", return_value=fake_hw):
            self.assertFalse(PreviewVideoGenerator(self.rotated, "/tmp/x.mp4", "r").hw_decode)
            self.assertTrue(PreviewVideoGenerator(self.landscape, "/tmp/x.mp4", "l").hw_decode)

    def test_rotated_video_is_not_gpu_decoded_for_marker_clips(self):
        commands = []
        real_run = ffmpeg_utils.run

        def recording_run(cmd, **kw):
            commands.append(cmd)
            return real_run(cmd, **kw)

        fake_hw = (["-hwaccel", "doesnotexist"], ["-c:v", "libx264"])
        out_base = os.path.join(self.dir, "markers_out")
        with patch.object(ffmpeg_utils, "h264_hw_decode_args", return_value=fake_hw), \
             patch.object(ffmpeg_utils, "run", recording_run):
            gen = MarkerGenerator(self.rotated, 1.0, "rot", out_base, preview_duration=1,
                                  thumbnail_enabled=False, screenshot_enabled=False)
            self.assertIsNone(gen.generate_preview())
        self.assertFalse(any("-hwaccel" in cmd for cmd in commands), commands)


class TestStandaloneClaims(unittest.TestCase):
    def setUp(self):
        stash_utils._work_claims.clear()

    def test_claims_are_counted_per_scene(self):
        with patch.object(stash_utils, "is_scene_claimed", return_value=False), \
             patch.object(stash_utils, "claim_scene") as claim, \
             patch.object(stash_utils, "release_scene") as release:
            self.assertTrue(stash_utils.claim_for_work(7))
            self.assertTrue(stash_utils.claim_for_work(7))
            stash_utils.release_work(7)
            release.assert_not_called()
            stash_utils.release_work(7)
        claim.assert_called_once_with(7)
        release.assert_called_once_with(7)

    def test_scene_claimed_by_another_node_is_skipped(self):
        with patch.object(stash_utils, "is_scene_claimed", return_value=True), \
             patch.object(stash_utils, "claim_scene") as claim:
            self.assertFalse(stash_utils.claim_for_work(8))
        claim.assert_not_called()

    def test_standalone_sprite_skips_claimed_scene(self):
        import phash_videohasher_main as main_mod
        scene = {"scene_id": "8", "oshash": "zz", "scene_title": "t", "video_path": "/nope.mp4"}
        with patch.object(config, "dry_run", False), patch.object(config, "sprite_path", tempfile.gettempdir()), \
             patch.object(main_mod, "claim_for_work", return_value=False), \
             patch("helpers.video_sprite_generator.VideoSpriteGenerator") as gen:
            out = main_mod.process_sprite(scene, 1, 1, False, None)
        self.assertTrue(out.get("skipped"))
        gen.assert_not_called()

    def test_scan_visits_every_page_once_from_a_random_start(self):
        pages_seen = []

        def find_scenes(f, filter, fragment, get_count=False):
            if get_count:
                return 250, []
            pages_seen.append(filter["page"])
            return []

        fake = MagicMock()
        fake.find_scenes.side_effect = find_scenes
        with patch.object(stash_utils, "stash", fake), patch.object(stash_utils.random, "randint", return_value=2):
            list(stash_utils.iter_scenes_with_files(page_size=100))
        self.assertEqual(pages_seen, [2, 3, 1])


if __name__ == "__main__":
    unittest.main()
