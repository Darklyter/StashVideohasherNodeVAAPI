"""
Batch 4: GPU detection and the internal phash backend.
- VAAPI detection only accepts devices that can encode H.264; an auto-detected
  device that fails a test encode is dropped instead of aborting the run
- internal phash: rotated videos and multi-stream files hash like software decode
  even with GPU decode; GPU failures are reported and switch the GPU off after
  repeated failures; a frame grab with no output gives a clear error
- the binary backend works without numpy/scipy installed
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
from helpers import ffmpeg_utils, phash_generator, vaapi_utils

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FFMPEG = shutil.which("ffmpeg")
VAAPI_DEVICE = "/dev/dri/renderD128"
HAVE_VAAPI = bool(FFMPEG) and os.path.exists(VAAPI_DEVICE) and vaapi_utils.vaapi_available()[0]


def _ffmpeg(*args):
    subprocess.run([FFMPEG, "-v", "error", "-y", *args], check=True, timeout=120)


class TestVaapiDetection(unittest.TestCase):
    DECODE_ONLY = "VA-API version: 1.20\nDriver version: Mesa\n  VAProfileH264Main : VAEntrypointVLD\n"
    LOW_POWER = "VA-API version: 1.20\nDriver version: iHD\n  VAProfileH264High : VAEntrypointEncSliceLP\n"

    def _detect(self, outputs):
        devices = list(outputs)

        def fake_run(cmd, **kw):
            return MagicMock(stdout=outputs[cmd[-1]].encode())

        with patch.object(vaapi_utils.glob, "glob", side_effect=lambda p: devices if "renderD" in p else []), \
             patch.object(vaapi_utils.subprocess, "run", side_effect=fake_run):
            return vaapi_utils.vaapi_available()

    def test_decode_only_device_is_skipped(self):
        self.assertEqual(self._detect({"/dev/dri/renderD128": self.DECODE_ONLY,
                                       "/dev/dri/renderD129": self.LOW_POWER}),
                         (True, "/dev/dri/renderD129"))

    def test_no_encoder_means_no_vaapi(self):
        self.assertEqual(self._detect({"/dev/dri/renderD128": self.DECODE_ONLY}), (False, None))

    def test_auto_detected_device_that_cannot_encode_is_dropped(self):
        import phash_videohasher_main as main_mod
        captured = {}
        with patch.object(main_mod, "_run", side_effect=lambda a: captured.setdefault("args", a) and 0), \
             patch.object(main_mod.signal, "signal"), patch.object(main_mod.ffmpeg_utils, "clean_tmp"), \
             patch.object(main_mod, "reset_terminal"), patch.object(sys, "argv", ["prog", "--health-check"]):
            with self.assertRaises(SystemExit):
                main_mod.main()
        health = MagicMock(return_value=(True, []))
        with patch("helpers.vaapi_utils.vaapi_available", return_value=(True, "/dev/dri/renderD128")), \
             patch("helpers.health_check.check_vaapi_encoding", return_value=(False, "no entrypoint")), \
             patch.object(main_mod, "run_health_check", health), \
             patch.object(config, "vaapi", True), patch.object(config, "vaapi_override", None, create=True), \
             patch.object(config, "windows", False):
            self.assertEqual(main_mod._run(captured["args"]), 0)
        health.assert_called_once_with(None)


@unittest.skipUnless(FFMPEG, "needs ffmpeg")
class TestPhashFrames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.base = os.path.join(cls.dir, "base.mp4")
        _ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=6", "-pix_fmt", "yuv420p",
                "-c:v", "libx264", "-preset", "ultrafast", cls.base)
        cls.rotated = os.path.join(cls.dir, "rot.mp4")
        _ffmpeg("-display_rotation", "90", "-i", cls.base, "-c", "copy", cls.rotated)
        # Two video streams; the default flag on the second, so ffmpeg (and the
        # software path / Stash's binary) picks the second one
        cls.two = os.path.join(cls.dir, "two.mp4")
        _ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=64x48:r=25:d=6", "-i", cls.base,
                "-map", "0:v", "-map", "1:v", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-disposition:v:0", "0", "-disposition:v:1", "default", cls.two)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        phash_generator._gpu_failures = 0
        phash_generator._gpu_disabled = False
        phash_generator._gpu_reported = False

    def test_single_video_stream(self):
        self.assertTrue(ffmpeg_utils.single_video_stream(self.base))
        self.assertFalse(ffmpeg_utils.single_video_stream(self.two))

    def test_frame_past_the_end_gives_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "produced no frame"):
            phash_generator._extract_frame(self.base, 60.0)

    @unittest.skipUnless(HAVE_VAAPI, "needs a VAAPI device")
    def test_rotated_video_hashes_like_software_with_gpu_scale(self):
        software = phash_generator.compute_phash(self.rotated, hw="cpu")["phash"]
        gpu = phash_generator.compute_phash(self.rotated, hw="vaapi", device=VAAPI_DEVICE, gpu_scale=True)["phash"]
        self.assertEqual(gpu, software)

    @unittest.skipUnless(HAVE_VAAPI, "needs a VAAPI device")
    def test_multi_stream_file_hashes_like_software(self):
        software = phash_generator.compute_phash(self.two, hw="cpu")["phash"]
        gpu = phash_generator.compute_phash(self.two, hw="vaapi", device=VAAPI_DEVICE)["phash"]
        self.assertEqual(gpu, software)

    def test_repeated_gpu_failures_switch_to_software(self):
        from PIL import Image
        frame = Image.new("RGB", (160, 120))
        with patch.object(phash_generator, "_extract_frames_hw", side_effect=RuntimeError("driver broken")) as hw, \
             patch.object(phash_generator, "_extract_frame", return_value=frame), \
             patch.object(phash_generator, "_get_duration", return_value=10.0), \
             patch.object(ffmpeg_utils, "probe_rotation", return_value=0):
            for _ in range(phash_generator.GPU_FAILURE_LIMIT + 2):
                phash_generator.compute_phash("/x.mp4", hw="vaapi", device=VAAPI_DEVICE)
        self.assertTrue(phash_generator._gpu_disabled)
        self.assertEqual(hw.call_count, phash_generator.GPU_FAILURE_LIMIT)


class TestBinaryBackendWithoutNumpy(unittest.TestCase):
    def test_version_runs_without_numpy_and_scipy(self):
        stub = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, stub, ignore_errors=True)
        for name in ("numpy", "scipy"):
            os.makedirs(os.path.join(stub, name))
            with open(os.path.join(stub, name, "__init__.py"), "w") as f:
                f.write("raise ImportError('not installed')\n")
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [stub, os.environ.get("PYTHONPATH")])))
        result = subprocess.run([sys.executable, os.path.join(REPO, "phash_videohasher_main.py"), "--version"],
                                capture_output=True, text=True, env=env, cwd=REPO, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
