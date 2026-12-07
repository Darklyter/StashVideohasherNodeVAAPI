"""
image_phash_backend = "go": the client for the Go helper (tools/imagephash) in
the image workers, the job payload, the health check, and, when the helper has
been built into bin/, the helper itself.
"""

import io
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from helpers import config_defaults  # noqa: F401  (fills in the image settings)
from helpers import health_check, image_hash, image_processor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_HELPER = os.path.join(ROOT, "bin", "imagephash-windows.exe" if os.name == "nt" else "imagephash-linux")

# A stand-in for `imagephash -serve`: answers each request according to the
# first word of the "mode" file beside it, so a test can change its behaviour.
FAKE_HELPER = textwrap.dedent('''\
    #!{python}
    import os, struct, sys
    mode_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mode")
    starts = os.path.join(os.path.dirname(os.path.abspath(__file__)), "starts")
    with open(starts, "a") as f:
        f.write("x")
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    while True:
        size = stdin.read(4)
        if len(size) < 4:
            sys.exit(0)
        data = stdin.read(struct.unpack(">I", size)[0])
        mode = open(mode_file).read().split()[0]
        if mode == "die-once":
            open(mode_file, "w").write("ok")
            sys.exit(3)
        if mode == "die":
            sys.exit(3)
        answer = {{"ok": "OK 0123456789ABCDEF", "format": "FORMAT image: unknown format",
                   "err": "ERR unexpected EOF", "bad": "what?"}}[mode]
        stdout.write((answer + "\\n").encode())
        stdout.flush()
''')


def _jpeg(w=800, h=600, seed=3, fmt="JPEG"):
    rng = np.random.default_rng(seed)
    base = rng.integers(0, 256, (h // 8 + 1, w // 8 + 1, 3), dtype=np.uint8)
    img = Image.fromarray(base).resize((w, h), Image.BILINEAR)
    out = io.BytesIO()
    img.save(out, fmt)
    return out.getvalue()


def _distance(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


@unittest.skipIf(os.name == "nt", "the fake helper is a #! script")
class TestGoHasherClient(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.binary = os.path.join(self.dir, "fake-imagephash")
        with open(self.binary, "w") as f:
            f.write(FAKE_HELPER.format(python=sys.executable))
        os.chmod(self.binary, os.stat(self.binary).st_mode | stat.S_IXUSR)
        self.mode("ok")
        self.job = {"backend": "go", "go_binary": self.binary}
        self.hasher = image_hash.GoHasher(self.binary)
        image_hash._go_hasher = None

    def tearDown(self):
        self.hasher.close()
        if image_hash._go_hasher is not None:
            image_hash._go_hasher.close()
            image_hash._go_hasher = None
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def mode(self, value):
        with open(os.path.join(self.dir, "mode"), "w") as f:
            f.write(value)

    def starts(self):
        path = os.path.join(self.dir, "starts")
        return len(open(path).read()) if os.path.exists(path) else 0

    def test_one_process_answers_many_requests(self):
        for _ in range(3):
            self.assertEqual(self.hasher.phash(b"image"), ("OK", "0123456789abcdef"))
        self.assertEqual(self.starts(), 1)

    def test_format_and_err_answers_are_passed_on(self):
        self.mode("format")
        self.assertEqual(self.hasher.phash(b"x"), ("FORMAT", "image: unknown format"))
        self.mode("err")
        self.assertEqual(self.hasher.phash(b"x"), ("ERR", "unexpected EOF"))

    def test_a_helper_that_dies_is_restarted_once(self):
        self.mode("die-once")
        self.assertEqual(self.hasher.phash(b"x"), ("OK", "0123456789abcdef"))
        self.assertEqual(self.starts(), 2)

    def test_a_helper_that_keeps_dying_is_an_error(self):
        self.mode("die")
        with self.assertRaises(image_hash.GoHelperError):
            self.hasher.phash(b"x")

    def test_garbage_is_an_error(self):
        self.mode("bad")
        with self.assertRaises(image_hash.GoHelperError):
            self.hasher.phash(b"x")

    def test_missing_binary_is_an_error(self):
        with self.assertRaises(image_hash.GoHelperError):
            image_hash.GoHasher(os.path.join(self.dir, "nope")).phash(b"x")

    def test_job_uses_the_go_answer(self):
        self.assertEqual(image_hash.phash_for_job(_jpeg(), self.job), "0123456789abcdef")

    def test_format_or_err_falls_back_to_python(self):
        data = _jpeg()
        for mode in ("format", "err"):
            self.mode(mode)
            self.assertEqual(image_hash.phash_for_job(data, self.job), image_hash.phash_image(data))

    def test_both_failing_reports_both(self):
        self.mode("err")
        with self.assertRaises(ValueError) as caught:
            image_hash.phash_for_job(b"not an image", self.job)
        self.assertIn("Go: unexpected EOF", str(caught.exception))
        self.assertIn("Python:", str(caught.exception))

    def test_process_image_reports_a_dead_helper_as_a_phash_error(self):
        self.mode("die")
        path = os.path.join(self.dir, "a.jpg")
        with open(path, "wb") as f:
            f.write(_jpeg())
        result = image_hash.process_image({"image_id": "1", "file_id": "2", "file_path": path, "phash": True,
                                           "thumb_path": None, **self.job})
        self.assertIsNone(result["phash"])
        self.assertIn("Go helper stopped", result["phash_error"])

    def test_python_backend_never_starts_the_helper(self):
        data = _jpeg()
        self.assertEqual(image_hash.phash_for_job(data, {"backend": "python", "go_binary": self.binary}),
                         image_hash.phash_image(data))
        self.assertEqual(self.starts(), 0)


class TestPayloadAndHealthCheck(unittest.TestCase):
    JOB = {"image_id": "1", "file_id": "2", "phash": True, "thumb_path": None, "stash_path": "/x/a.jpg"}

    def test_python_backend_payload(self):
        with patch.object(config, "image_phash_backend", "python"), patch.object(config, "image_fast_decode", True):
            payload = image_processor.job_payload(dict(self.JOB))
        self.assertEqual(payload["backend"], "python")
        self.assertTrue(payload["fast"])
        self.assertIsNone(payload["go_binary"])

    def test_go_backend_payload_ignores_fast_and_has_an_absolute_binary(self):
        with patch.object(config, "image_phash_backend", " Go "), patch.object(config, "image_fast_decode", True), \
                patch.object(config, "image_phash_go_binary", "./bin/imagephash-linux"):
            payload = image_processor.job_payload(dict(self.JOB))
        self.assertEqual(payload["backend"], "go")
        self.assertFalse(payload["fast"])
        self.assertTrue(os.path.isabs(payload["go_binary"]))

    def test_health_check_python(self):
        with patch.object(config, "image_phash_backend", "python"):
            self.assertTrue(health_check.check_image_phash_backend()[0])

    def test_health_check_rejects_an_unknown_backend(self):
        with patch.object(config, "image_phash_backend", "rust"):
            ok, message = health_check.check_image_phash_backend()
        self.assertFalse(ok)
        self.assertIn("rust", message)

    def test_health_check_missing_helper(self):
        with patch.object(config, "image_phash_backend", "go"), \
                patch.object(config, "image_phash_go_binary", "/nonexistent/imagephash"):
            ok, message = health_check.check_image_phash_backend()
        self.assertFalse(ok)
        self.assertIn("build.sh", message)

    def test_health_check_only_with_image_phash_on(self):
        names = []
        with patch.object(config, "generate_image_phash", False), \
                patch.object(config, "generate_image_thumbnails", True), \
                patch.object(health_check, "check_stash_connection", return_value=(True, "")), \
                patch.object(health_check, "check_stash_tags", return_value=(True, "")), \
                patch.object(health_check, "check_phash_backend", return_value=(True, "")), \
                patch.object(health_check, "check_ffmpeg_available", return_value=(True, "")), \
                patch.object(health_check, "check_output_paths", return_value=(True, "")), \
                patch.object(health_check, "check_temp_directory", return_value=(True, "")), \
                patch("builtins.print", side_effect=lambda *a, **k: names.append(" ".join(map(str, a)))):
            health_check.run_health_check()
        self.assertFalse(any("Image PHash Backend" in n for n in names))


@unittest.skipIf(os.name == "nt", "the fake helpers are #! scripts")
class TestAutoBackend(unittest.TestCase):
    """image_phash_backend = "auto": Go when the helper runs here, else Python."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cache = patch.dict(image_processor._go_helper_checked, clear=True)
        self.cache.start()

    def tearDown(self):
        self.cache.stop()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def helper(self, body):
        path = os.path.join(self.dir, "imagephash")
        with open(path, "w") as f:
            f.write(f"#!/bin/sh\n{body}\n")
        os.chmod(path, 0o755)
        return path

    def backend(self, binary, fast=False, setting="auto"):
        with patch.object(config, "image_phash_backend", setting), patch.object(config, "image_fast_decode", fast), \
                patch.object(config, "image_phash_go_binary", binary):
            return image_processor.phash_backend(), health_check.check_image_phash_backend()

    def test_a_working_helper_is_used(self):
        backend, (ok, message) = self.backend(self.helper('echo "imagephash 1.0.0 (go1.25.9)"'))
        self.assertEqual(backend, "go")
        self.assertTrue(ok)
        self.assertIn("auto: Go helper, imagephash 1.0.0", message)

    def test_a_missing_helper_means_python(self):
        backend, (ok, message) = self.backend(os.path.join(self.dir, "nope"))
        self.assertEqual(backend, "python")
        self.assertTrue(ok)
        self.assertIn("not found", message)

    def test_a_helper_that_does_not_run_means_python(self):
        # e.g. the Linux amd64 binary on ARM: it exists but cannot run
        path = os.path.join(self.dir, "imagephash")
        with open(path, "wb") as f:
            f.write(b"\x7fELF not really")
        os.chmod(path, 0o755)
        backend, (ok, message) = self.backend(path)
        self.assertEqual(backend, "python")
        self.assertTrue(ok)
        self.assertIn("not usable", message)

    def test_a_helper_that_answers_wrongly_means_python(self):
        self.assertEqual(self.backend(self.helper("echo hello"))[0], "python")

    def test_fast_decode_means_python(self):
        backend, (ok, message) = self.backend(self.helper('echo "imagephash 1.0.0"'), fast=True)
        self.assertEqual(backend, "python")
        self.assertIn("image_fast_decode", message)

    def test_the_helper_is_checked_once(self):
        counter = os.path.join(self.dir, "count")
        binary = self.helper(f'echo x >> {counter}; echo "imagephash 1.0.0"')
        for _ in range(3):
            self.backend(binary)
        self.assertEqual(len(open(counter).read().split()), 1)

    def test_payload_follows_auto(self):
        binary = self.helper('echo "imagephash 1.0.0"')
        with patch.object(config, "image_phash_backend", "auto"), patch.object(config, "image_fast_decode", False), \
                patch.object(config, "image_phash_go_binary", binary):
            payload = image_processor.job_payload(dict(TestPayloadAndHealthCheck.JOB))
        self.assertEqual(payload["backend"], "go")
        self.assertEqual(payload["go_binary"], binary)

    def test_explicit_go_still_fails_the_health_check_without_a_helper(self):
        backend, (ok, _) = self.backend(os.path.join(self.dir, "nope"), setting="go")
        self.assertEqual(backend, "go")
        self.assertFalse(ok)


@unittest.skipUnless(os.path.exists(REAL_HELPER), "Go helper not built (tools/imagephash/build.sh)")
class TestRealHelper(unittest.TestCase):
    def setUp(self):
        self.hasher = image_hash.GoHasher(REAL_HELPER)

    def tearDown(self):
        self.hasher.close()

    def test_matches_python_on_jpeg_and_png(self):
        for fmt in ("JPEG", "PNG"):
            data = _jpeg(fmt=fmt)
            kind, value = self.hasher.phash(data)
            self.assertEqual(kind, "OK", value)
            self.assertLessEqual(_distance(value, image_hash.phash_image(data)), 2, fmt)

    def test_bmp_is_not_a_go_format(self):
        kind, _ = self.hasher.phash(_jpeg(fmt="BMP"))
        self.assertEqual(kind, "FORMAT")

    def test_garbage_is_err(self):
        kind, _ = self.hasher.phash(b"\xff\xd8\xff garbage")
        self.assertEqual(kind, "ERR")

    def test_version(self):
        import subprocess
        out = subprocess.run([REAL_HELPER, "-version"], capture_output=True, text=True, check=True).stdout
        self.assertTrue(out.startswith("imagephash "))


if __name__ == "__main__":
    unittest.main()
