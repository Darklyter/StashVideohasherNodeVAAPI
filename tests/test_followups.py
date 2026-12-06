"""
Follow-ups to 1.5.0:
- files with several video streams do not count as GPU phash failures
- --status, --clear-error-tags and --clear-hashing-tags report a Stash error
  cleanly (exit 1) instead of a traceback
- the health check covers the output folders of the standalone modes being run
- claims this process holds are refreshed while the work runs, so a long job
  is not released by another node's stale-claim recovery
"""

import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import phash_videohasher_main as main_mod
from helpers import ffmpeg_utils, health_check, phash_generator, stash_utils


def _parsed_args(argv):
    """The argparse namespace main() would hand to _run for `argv`."""
    captured = {}
    with patch.object(main_mod, "_run", side_effect=lambda a: captured.setdefault("args", a) and 0), \
         patch.object(main_mod.signal, "signal"), patch.object(main_mod.ffmpeg_utils, "clean_tmp"), \
         patch.object(main_mod, "reset_terminal"), patch.object(sys, "argv", ["prog"] + argv):
        with contextlib.suppress(SystemExit):
            main_mod.main()
    return captured["args"]


def _run(argv):
    args = _parsed_args(argv)
    with patch("helpers.vaapi_utils.vaapi_available", return_value=(False, None)), \
         patch.object(config, "nvenc", False), patch.object(config, "cuda_decode", False, create=True):
        return main_mod._run(args)


class TestMultiStreamIsNotAGpuFailure(unittest.TestCase):
    def setUp(self):
        phash_generator._gpu_failures = 0
        phash_generator._gpu_disabled = False
        phash_generator._gpu_reported = False

    def test_hw_extract_raises_its_own_error(self):
        with patch.object(ffmpeg_utils, "single_video_stream", return_value=False):
            with self.assertRaises(ffmpeg_utils.NotSingleVideoStream):
                ffmpeg_utils.hw_extract_frames("/x.mkv", [(1.0, "/tmp/a.bmp")], 160, "vaapi", device="/dev/dri/renderD128")

    def test_many_multi_stream_files_keep_the_gpu_on(self):
        from PIL import Image
        frame = Image.new("RGB", (160, 120))
        with patch.object(phash_generator, "_extract_frames_hw",
                          side_effect=ffmpeg_utils.NotSingleVideoStream("several video streams")), \
             patch.object(phash_generator, "_extract_frame", return_value=frame) as software, \
             patch.object(phash_generator, "_get_duration", return_value=10.0), \
             patch.object(ffmpeg_utils, "probe_rotation", return_value=0), \
             patch("builtins.print") as out:
            for _ in range(phash_generator.GPU_FAILURE_LIMIT + 2):
                phash_generator.compute_phash("/x.mkv", hw="vaapi", device="/dev/dri/renderD128")
        self.assertFalse(phash_generator._gpu_disabled)
        self.assertEqual(phash_generator._gpu_failures, 0)
        self.assertGreater(software.call_count, 0)
        self.assertFalse(any("decode failed" in str(c) for c in out.call_args_list))


class TestGpuFailureCounting(unittest.TestCase):
    def setUp(self):
        phash_generator._gpu_failures = 0
        phash_generator._gpu_disabled = False
        phash_generator._gpu_reported = False
        self.addCleanup(setattr, phash_generator, "_gpu_disabled", False)
        self.addCleanup(setattr, phash_generator, "_gpu_failures", 0)

    def _hash(self, software):
        with patch.object(phash_generator, "_extract_frames_hw", side_effect=RuntimeError("decode error")), \
             patch.object(phash_generator, "_extract_frame", software), \
             patch.object(phash_generator, "_get_duration", return_value=10.0), \
             patch.object(ffmpeg_utils, "probe_rotation", return_value=0), \
             patch("builtins.print"):
            return phash_generator.compute_phash("/x.mkv", hw="vaapi", device="/dev/dri/renderD128")

    def test_file_that_fails_in_software_too_is_not_a_gpu_failure(self):
        for _ in range(phash_generator.GPU_FAILURE_LIMIT + 1):
            with self.assertRaises(RuntimeError):
                self._hash(MagicMock(side_effect=RuntimeError("past the end")))
        self.assertEqual(phash_generator._gpu_failures, 0)
        self.assertFalse(phash_generator._gpu_disabled)

    def test_gpu_failure_with_working_software_counts(self):
        from PIL import Image
        self._hash(MagicMock(return_value=Image.new("RGB", (160, 120))))
        self.assertEqual(phash_generator._gpu_failures, 1)
        self.assertEqual(phash_generator.last_decoder, "software")


class TestUtilityCommandsWithStashDown(unittest.TestCase):
    def _assert_clean_failure(self, argv, target):
        with patch.object(main_mod, target, side_effect=ConnectionError("Connection refused")), \
             patch("builtins.print") as out:
            self.assertEqual(_run(argv), 1)
        text = "\n".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn("Stash request failed", text)
        self.assertIn("Connection refused", text)

    def test_status(self):
        self._assert_clean_failure(["--status"], "get_total_scene_count")

    def test_clear_error_tags(self):
        self._assert_clean_failure(["--clear-error-tags"], "get_error_scenes")

    def test_clear_hashing_tags(self):
        self._assert_clean_failure(["--clear-hashing-tags"], "get_hashing_scenes")


class TestHealthCheckCoversStandaloneOutputs(unittest.TestCase):
    def test_missing_sprite_path_fails_when_sprites_are_made(self):
        missing = os.path.join(tempfile.gettempdir(), "phash-test-no-such-dir")
        # Nothing else is made, so this node's own preview/marker paths don't matter
        with patch.object(config, "sprite_path", missing), patch.object(config, "generate_sprite", False), \
             patch.object(config, "generate_preview", False), patch.object(config, "generate_markers", False):
            self.assertTrue(health_check.check_output_paths()[0])
            ok, message = health_check.check_output_paths({"sprite"})
        self.assertFalse(ok)
        self.assertIn(missing, message)

    def test_standalone_run_checks_its_own_outputs(self):
        health = MagicMock(return_value=(False, []))
        with patch.object(main_mod, "run_health_check", health), patch.object(config, "dry_run", False), \
             patch("builtins.print"):
            self.assertEqual(_run(["--standalone-sprites", "--standalone-markers"]), 1)
        self.assertEqual(health.call_args.kwargs["media"], {"sprite", "marker"})

    def test_normal_run_follows_the_generate_settings(self):
        health = MagicMock(return_value=(False, []))
        with patch.object(main_mod, "run_health_check", health), patch.object(config, "dry_run", False), \
             patch("builtins.print"):
            _run([])
        self.assertIsNone(health.call_args.kwargs["media"])


class TestClaimHeartbeat(unittest.TestCase):
    def setUp(self):
        self.stash = MagicMock()
        for p in (patch.object(stash_utils, "stash", self.stash),
                  patch.object(stash_utils, "_heartbeat_loop", lambda: None),
                  patch.object(stash_utils, "_held_claims", {}),
                  patch.object(config, "dry_run", False),
                  patch.object(config, "hashing_tag", 101),
                  patch.object(config, "stale_claim_hours", 6, create=True)):
            p.start()
            self.addCleanup(p.stop)
        self.interval = 6 * 3600 / 4

    def _tag_calls(self):
        calls = []
        for c in self.stash.call_GQL.call_args_list:
            self.assertIn("RefreshClaims", c.args[0])     # REMOVE and ADD go in one request
            v = c.args[1]
            calls += [(v[k]["ids"], v[k]["tag_ids"]["mode"]) for k in ("remove", "add")]
        return calls

    def test_only_old_claims_are_refreshed_remove_then_add(self):
        stash_utils.claim_scene("1")
        time.sleep(0.01)
        stash_utils.claim_scene("2")
        claimed_2 = stash_utils._held_claims["2"]
        self.stash.call_GQL.reset_mock()
        now = claimed_2 + self.interval - 0.001     # "1" is due, "2" not yet
        self.assertEqual(stash_utils.refresh_held_claims(now=now), ["1"])
        self.assertEqual(self.stash.call_GQL.call_count, 1)
        self.assertEqual(self._tag_calls(), [(["1"], "REMOVE"), (["1"], "ADD")])
        self.stash.call_GQL.reset_mock()
        self.assertEqual(stash_utils.refresh_held_claims(now=now), [])   # "1" just refreshed, "2" not due
        self.stash.call_GQL.assert_not_called()

    def test_released_or_errored_scenes_are_not_reclaimed(self):
        stash_utils.claim_scene("1")
        stash_utils.claim_scene("2")
        stash_utils.release_scene("1")
        stash_utils.tag_scene_error("2", 102)
        self.stash.call_GQL.reset_mock()
        self.assertEqual(stash_utils.refresh_held_claims(now=time.monotonic() + self.interval * 2), [])
        self.stash.call_GQL.assert_not_called()

    def test_standalone_claims_are_refreshed_until_the_last_release(self):
        with patch.object(stash_utils, "is_scene_claimed", return_value=False), \
             patch.object(stash_utils, "_work_claims", {}):
            self.assertTrue(stash_utils.claim_for_work("5"))
            self.assertTrue(stash_utils.claim_for_work("5"))   # a second marker of the same scene
            stash_utils.release_work("5")
            self.assertIn("5", stash_utils._held_claims)
            stash_utils.release_work("5")
        self.assertNotIn("5", stash_utils._held_claims)

    def test_failed_refresh_is_retried(self):
        stash_utils.claim_scene("1")
        later = time.monotonic() + self.interval
        self.stash.call_GQL.side_effect = ConnectionError("down")
        with self.assertRaises(ConnectionError):
            stash_utils.refresh_held_claims(now=later)
        self.stash.call_GQL.side_effect = None
        self.assertEqual(stash_utils.refresh_held_claims(now=later), ["1"])

    def test_nothing_held_when_recovery_is_off_or_dry_run(self):
        with patch.object(config, "stale_claim_hours", 0):
            stash_utils.claim_scene("1")
        with patch.object(config, "dry_run", True):
            stash_utils.claim_scene("2")
        self.assertEqual(stash_utils._held_claims, {})

    def test_heartbeat_thread_refreshes_and_stops_on_shutdown(self):
        ffmpeg_utils.shutdown_event.clear()
        self.addCleanup(ffmpeg_utils.shutdown_event.clear)
        refreshed = threading.Event()
        with patch.object(stash_utils, "HEARTBEAT_CHECK_SECONDS", 0.01), \
             patch.object(stash_utils, "refresh_held_claims", side_effect=lambda: refreshed.set() or []):
            # the real loop (setUp replaced the module's with a stub)
            thread = threading.Thread(target=_real_heartbeat_loop, daemon=True)
            thread.start()
            self.assertTrue(refreshed.wait(2))
            ffmpeg_utils.shutdown_event.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())


# Keep a reference to the real loop before any test patches it
_real_heartbeat_loop = getattr(stash_utils, "_heartbeat_loop", None)


if __name__ == "__main__":
    unittest.main()
