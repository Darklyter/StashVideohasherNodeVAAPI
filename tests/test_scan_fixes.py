"""
Regression tests for the fixes from the project scan:
- CLI flags / config values are read live (dry-run really is dry)
- CLI flags only override config.py when actually passed
- Path translation is prefix-anchored with an existence fallback
- Filemask → Stash regex conversion
- ffmpeg wrapper: timeouts, shutdown handling, atomic outputs
- Short videos still get a preview plan
"""

import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import ffmpeg_utils, paths, stash_utils
from helpers.preview_video_generator import PreviewVideoGenerator


class TestDryRunIsLive(unittest.TestCase):
    """--dry-run is applied after modules are imported; it must still take effect."""

    def test_no_stash_writes_in_dry_run(self):
        fake = MagicMock()
        with patch.object(stash_utils, "stash", fake), patch.object(config, "dry_run", True):
            stash_utils.claim_scene(1)
            stash_utils.release_scene(1)
            stash_utils.tag_scene_error(1, 99, "boom")
            stash_utils.clear_error_tags([1, 2])
            stash_utils.clear_hashing_tags([1, 2])
            stash_utils.update_phash(1, "abc")
            stash_utils.update_cover(1, "data")
        self.assertEqual(fake.mock_calls, [])

    def test_writes_happen_without_dry_run(self):
        fake = MagicMock()
        with patch.object(stash_utils, "stash", fake), patch.object(config, "dry_run", False):
            stash_utils.claim_scene(1)
        fake.update_scenes.assert_called_once()


class TestCliOverrides(unittest.TestCase):
    def _args(self, argv):
        import phash_videohasher_main as main_mod
        captured = {}
        with patch.object(main_mod, "_run", side_effect=lambda a: captured.setdefault("args", a) and 0), \
             patch.object(main_mod.signal, "signal"), \
             patch.object(main_mod.ffmpeg_utils, "clean_tmp"), \
             patch.object(main_mod, "reset_terminal"), \
             patch.object(sys, "argv", ["prog"] + argv):
            with self.assertRaises(SystemExit):
                main_mod.main()
        return captured["args"]

    def test_config_values_survive_when_flag_absent(self):
        with patch.object(config, "generate_markers", True), patch.object(config, "verbose", True), \
             patch.object(config, "dry_run", False):
            self._args([])
            self.assertTrue(config.generate_markers)
            self.assertTrue(config.verbose)
            self.assertFalse(config.dry_run)

    def test_flags_override_config(self):
        with patch.object(config, "dry_run", False), patch.object(config, "nvenc", False), \
             patch.object(config, "max_workers", 4):
            self._args(["--dry-run", "--nvenc", "--max-workers", "2"])
            self.assertTrue(config.dry_run)
            self.assertTrue(config.nvenc)
            self.assertEqual(config.max_workers, 2)

    def test_nvenc_flag_reaches_encoder_selection(self):
        with patch.object(config, "nvenc", True):
            _, out = ffmpeg_utils.h264_encode_args(False, None)
        self.assertIn("h264_nvenc", out)


class TestTranslatePath(unittest.TestCase):
    def test_prefix_only(self):
        tr = [{'orig': '/data/', 'local': '/mnt/a/'}, {'orig': '/xerxes/', 'local': '/mnt/x/'}]
        with patch.object(config, "translations", tr):
            self.assertEqual(paths.translate_path('/data/v.mp4'), '/mnt/a/v.mp4')
            # '/data/' in the middle of a path must not be rewritten
            self.assertEqual(paths.translate_path('/xerxes/data/v.mp4'), '/mnt/x/data/v.mp4')
            self.assertEqual(paths.translate_path('/other/data/v.mp4'), '/other/data/v.mp4')

    def test_alternative_mounts_use_the_one_that_exists(self):
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, "Real") + os.sep
            os.makedirs(real)
            open(os.path.join(real, "v.mp4"), "w").close()
            tr = [{'orig': '/s/', 'local': os.path.join(d, "missing") + os.sep},
                  {'orig': '/s/', 'local': real}]
            with patch.object(config, "translations", tr):
                self.assertEqual(paths.translate_path('/s/v.mp4'), os.path.join(real, "v.mp4"))
                # nothing exists → first candidate
                self.assertEqual(paths.translate_path('/s/nope.mp4'),
                                 os.path.join(d, "missing", "nope.mp4"))


class TestFilemaskRegex(unittest.TestCase):
    def test_glob_conversion(self):
        import re
        rx = re.compile(stash_utils._glob_to_regex("JoonMali*"))
        self.assertTrue(rx.search("/data/x/JoonMali 2024.mp4"))
        self.assertFalse(rx.search("/data/JoonMali/other.mp4"))
        self.assertFalse(rx.search("/data/x/NotJoonMali.mp4"))
        rx = re.compile(stash_utils._glob_to_regex("*.mp4"))
        self.assertTrue(rx.search("/a/b (1).mp4"))
        self.assertFalse(rx.search("/a/b.mp4.bak"))

    def test_case_is_ignored(self):
        import re
        rx = re.compile(stash_utils._glob_to_regex("joonmali*.MP4"))
        self.assertTrue(rx.search("/data/x/JoonMali 2024.mp4"))
        with patch.object(config, "filemask", "*.MKV"):
            self.assertTrue(stash_utils.matches_filemask("/a/b.mkv"))

    def test_filter_includes_exclusions_and_mask(self):
        with patch.object(config, "excluded_paths", ["/mnt/archive/"]), patch.object(config, "filemask", "A*"):
            f = stash_utils.pending_scene_filter()
        self.assertEqual(f["path"]["modifier"], "NOT_MATCHES_REGEX")
        self.assertEqual(f["AND"]["path"]["modifier"], "MATCHES_REGEX")


class TestRunWrapper(unittest.TestCase):
    def tearDown(self):
        ffmpeg_utils.shutdown_event.clear()

    def test_success_and_failure(self):
        ok = ffmpeg_utils.run([sys.executable, "-c", "print('hi')"], timeout=20)
        self.assertEqual(ok.stdout.strip(), b"hi")
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            ffmpeg_utils.run([sys.executable, "-c", "import sys; sys.stderr.write('bad\\n'); sys.exit(3)"], timeout=20)
        self.assertEqual(ffmpeg_utils.error_detail(ctx.exception), "bad")

    def test_timeout_kills_child(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            ffmpeg_utils.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)

    def test_shutdown_stops_running_child_without_error(self):
        import threading, time
        outcome = {}

        def worker():
            try:
                ffmpeg_utils.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=60)
            except BaseException as e:  # noqa
                outcome["exc"] = e

        t = threading.Thread(target=worker)
        start = time.time()
        t.start()
        time.sleep(0.5)
        ffmpeg_utils.request_shutdown()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertLess(time.time() - start, 8)
        self.assertIsInstance(outcome["exc"], ffmpeg_utils.ShutdownRequested)
        # An interrupted job must not be catchable as an ordinary failure
        self.assertNotIsInstance(outcome["exc"], Exception)

    def test_no_new_children_after_shutdown(self):
        ffmpeg_utils.shutdown_event.set()
        with self.assertRaises(ffmpeg_utils.ShutdownRequested):
            ffmpeg_utils.run([sys.executable, "-c", "pass"], timeout=5)


class TestAtomicOutput(unittest.TestCase):
    def test_renamed_on_success(self):
        with tempfile.TemporaryDirectory() as d:
            final = os.path.join(d, "out.mp4")
            with ffmpeg_utils.atomic_output(final) as tmp:
                self.assertTrue(tmp.endswith("out.mp4"))
                with open(tmp, "w") as f:
                    f.write("x")
            self.assertTrue(os.path.exists(final))
            self.assertEqual(os.listdir(d), ["out.mp4"])

    def test_nothing_left_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            final = os.path.join(d, "out.mp4")
            with self.assertRaises(ValueError):
                with ffmpeg_utils.atomic_output(final) as tmp:
                    with open(tmp, "w") as f:
                        f.write("partial")
                    raise ValueError("ffmpeg died")
            self.assertEqual(os.listdir(d), [])

    def test_existing_file_kept_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            final = os.path.join(d, "out.mp4")
            with open(final, "w") as f:
                f.write("good")
            with self.assertRaises(RuntimeError):
                with ffmpeg_utils.atomic_output(final):
                    pass  # produced nothing
            with open(final) as f:
                self.assertEqual(f.read(), "good")


class TestShortVideoPlan(unittest.TestCase):
    def _gen(self):
        return PreviewVideoGenerator("/fake/v.mp4", "/fake/o.mp4", "abc", preview_clips=15,
                                     clip_length=1, skip_seconds=15, include_audio=False)

    def test_normal_video(self):
        plan = self._gen().plan_clips(600)
        self.assertEqual(len(plan), 15)
        self.assertTrue(all(length == 1 for _, length in plan))

    def test_short_video_gets_single_clip(self):
        self.assertEqual(self._gen().plan_clips(8.0), [(0, 8.0)])

    def test_zero_duration_raises(self):
        with self.assertRaises(RuntimeError):
            self._gen().plan_clips(0)


if __name__ == '__main__':
    unittest.main()


def test_preview_clip_limits_input_duration():
    """-t must precede -i (input option) or VAAPI clips die with ENOMEM / exit 244."""
    from helpers.preview_video_generator import PreviewVideoGenerator
    for vaapi in (True, False):
        gen = PreviewVideoGenerator('/v/a.mp4', '/o/a.mp4', 'abc',
                                    use_vaapi=vaapi, vaapi_device='/dev/dri/renderD128')
        cmd = gen._clip_command(12.5, 1, '/tmp/clip.mp4')
        assert cmd.index('-ss') < cmd.index('-t') < cmd.index('-i')


def test_old_config_gets_defaults(monkeypatch):
    """A config.py that predates newer settings must not raise AttributeError."""
    import config
    from helpers import config_defaults
    for name in ('batch_sleep', 'max_ffmpeg_procs', 'marker_batch_size'):
        monkeypatch.delattr(config, name, raising=False)
    filled = config_defaults.apply_defaults()
    assert {'batch_sleep', 'max_ffmpeg_procs', 'marker_batch_size'} <= set(filled)
    assert config.batch_sleep == 5 and config.max_ffmpeg_procs == 0


def test_defaults_cover_every_setting_the_code_reads():
    import re, glob
    from helpers import config_defaults
    used = set()
    for path in ['phash_videohasher_main.py'] + glob.glob('helpers/*.py'):
        used |= set(re.findall(r'\bconfig\.([a-z_][a-z_0-9]*)', open(path, encoding='utf-8').read()))
    used -= {'py'}
    known = set(config_defaults.DEFAULTS) | set(config_defaults.REQUIRED) | {"marker_path", "image_thumbnail_path"}
    assert used <= known, sorted(used - known)


def test_preview_falls_back_to_cpu_decode(monkeypatch, tmp_path):
    """A clip that fails with GPU decode is retried with CPU decode, and the rest skip the GPU attempt."""
    import config
    from helpers import ffmpeg_utils
    from helpers.preview_video_generator import PreviewVideoGenerator
    monkeypatch.setattr(config, 'hw_decode', True, raising=False)
    calls = []

    def fake_run(cmd, timeout=None, check=True):
        hw = '-hwaccel' in cmd
        calls.append(hw)
        assert cmd.index('-ss') < cmd.index('-t') < cmd.index('-i')
        if hw:
            raise RuntimeError('gpu cannot decode')
        open(cmd[-1], 'wb').write(b'x')

    monkeypatch.setattr(ffmpeg_utils, 'run', fake_run)
    monkeypatch.setattr(ffmpeg_utils, 'probe_duration', lambda path: 600.0)
    monkeypatch.setattr(ffmpeg_utils, 'probe_video_duration', lambda path: 600.0)
    monkeypatch.setattr(ffmpeg_utils, 'probe_rotation', lambda path: 0)
    monkeypatch.setattr(ffmpeg_utils, 'has_video_frames', lambda path: True)
    gen = PreviewVideoGenerator('/v/a.mp4', str(tmp_path / 'a.mp4'), 'abc', preview_clips=3,
                                use_vaapi=True, vaapi_device='/dev/dri/renderD128')
    gen.temp_dir = str(tmp_path / 'clips')
    monkeypatch.setattr(config, 'max_workers', 1)
    assert gen.hw_decode is True
    clips = gen.generate_clips()
    assert len(clips) == 3
    assert calls == [True, False, False, False]


def test_hw_decoders_per_process_shrink_with_frame_size():
    assert ffmpeg_utils.hw_frames_per_process(1920 * 1080) == 8
    assert ffmpeg_utils.hw_frames_per_process(2560 * 1440) == 4
    assert ffmpeg_utils.hw_frames_per_process(3840 * 2160) == 2
    assert ffmpeg_utils.hw_frames_per_process(None) == 2


def test_hw_extract_4k_uses_two_single_threaded_decoders_per_process(tmp_path, monkeypatch):
    commands = []

    def fake_run(cmd, timeout, check=True):
        commands.append(cmd)
        for arg in cmd:
            if str(arg).endswith('.bmp'):
                with open(arg, 'wb') as handle:
                    handle.write(b'x')

    monkeypatch.setattr(ffmpeg_utils, 'run', fake_run)
    monkeypatch.setattr(ffmpeg_utils, 'probe_frame_pixels', lambda path: 3840 * 2160)
    monkeypatch.setattr(ffmpeg_utils, 'single_video_stream', lambda path: True)
    jobs = [(float(n), str(tmp_path / f'f{n}.bmp')) for n in range(5)]
    ffmpeg_utils.hw_extract_frames('video.mkv', jobs, 160, 'cuda')
    assert [cmd.count('-i') for cmd in commands] == [2, 2, 1]
    assert all(cmd.count('-threads') == cmd.count('-i') for cmd in commands)


def test_low_memory_threshold_defaults_to_tenth_of_ram_within_bounds(monkeypatch):
    monkeypatch.setattr(config, 'low_memory_mb', None, raising=False)
    assert ffmpeg_utils.low_memory_limit_mb(8000) == 1024
    assert ffmpeg_utils.low_memory_limit_mb(16000) == 1600
    assert ffmpeg_utils.low_memory_limit_mb(62000) == 4096
    monkeypatch.setattr(config, 'low_memory_mb', 0, raising=False)
    assert ffmpeg_utils.low_memory_limit_mb(62000) == 0


def test_low_memory_runs_one_process_at_a_time(monkeypatch):
    import threading, time
    monkeypatch.setattr(config, 'low_memory_mb', 4096, raising=False)
    monkeypatch.setattr(ffmpeg_utils, 'available_memory_mb', lambda: (3000, 62000))
    monkeypatch.setattr(ffmpeg_utils, '_low_memory_warned', time.time())
    running, peak = [], []

    class FakeProc:
        returncode = 0
        def communicate(self, timeout=None):
            running.append(1); peak.append(len(running)); time.sleep(0.05); running.pop()
            return b'', b''

    monkeypatch.setattr(ffmpeg_utils.subprocess, 'Popen', lambda cmd, **kw: FakeProc())
    threads = [threading.Thread(target=ffmpeg_utils.run, args=(['x'], 5)) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert max(peak) == 1
    assert not ffmpeg_utils._low_memory_lock.locked()


def test_enough_memory_keeps_processes_parallel(monkeypatch):
    import threading, time
    monkeypatch.setattr(config, 'low_memory_mb', 4096, raising=False)
    monkeypatch.setattr(ffmpeg_utils, 'available_memory_mb', lambda: (30000, 62000))
    running, peak = [], []

    class FakeProc:
        returncode = 0
        def communicate(self, timeout=None):
            running.append(1); peak.append(len(running)); time.sleep(0.1); running.pop()
            return b'', b''

    monkeypatch.setattr(ffmpeg_utils.subprocess, 'Popen', lambda cmd, **kw: FakeProc())
    threads = [threading.Thread(target=ffmpeg_utils.run, args=(['x'], 5)) for _ in range(4)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert max(peak) > 1


def test_critically_low_memory_pauses_then_proceeds(monkeypatch):
    import time
    monkeypatch.setattr(config, 'low_memory_mb', 4096, raising=False)
    monkeypatch.setattr(ffmpeg_utils, 'LOW_MEMORY_MAX_WAIT', 1.5)
    monkeypatch.setattr(ffmpeg_utils, 'available_memory_mb', lambda: (500, 62000))
    monkeypatch.setattr(ffmpeg_utils, '_low_memory_warned', time.time())

    class FakeProc:
        returncode = 0
        def communicate(self, timeout=None):
            return b'', b''

    monkeypatch.setattr(ffmpeg_utils.subprocess, 'Popen', lambda cmd, **kw: FakeProc())
    started = time.time()
    ffmpeg_utils.run(['x'], 5)
    assert 1.4 <= time.time() - started < 4
    assert not ffmpeg_utils._low_memory_lock.locked()


def test_phash_rejected_when_duration_is_zero(monkeypatch):
    import pytest
    from helpers import phash_generator, scene_processor
    parse = scene_processor.phash_from_binary_output
    assert parse(b'{"duration": 12.5, "phash": "abc"}') == 'abc'
    for bad in (b'{"duration": 0, "phash": "abc"}', b'{"phash": "abc"}'):
        with pytest.raises(ValueError):
            parse(bad)
    monkeypatch.setattr(ffmpeg_utils, 'probe_duration', lambda path: 0.0)
    with pytest.raises(RuntimeError):
        phash_generator._get_duration('x.mkv')
