# helpers/image_hash.py
#
# Image phash and image thumbnails, the way Stash makes them.
#
# This module runs inside the image worker processes: it never talks to Stash
# and never reads config.py. Everything it needs comes in the job dict.
#
# Phash: Stash (pkg/hash/imagephash) decodes the whole image with Go and runs
# goimagehash.PerceptionHash on it: nfnt/resize bilinear to 64x64, grayscale,
# 2D DCT, median of the top-left 8x8 block. That is the same hash as for video
# sprites, so the resize and DCT match helpers/phash_generator.py. What differs
# is the decoded image type:
#   - A colour JPEG decodes to *image.YCbCr. nfnt resizes the Y, Cb and Cr planes
#     and goimagehash converts each 64x64 pixel with color.YCbCr.RGBA() (16-bit)
#     before the grayscale step. Converting to RGB first and resizing after
#     (as for sprites) gives the same hash for most images but is 2 bits off for
#     a few large ones, so JPEGs follow Go's order here. Checked against Stash
#     on 231 images (0.7-108 MP): 230 exact, 1 off by 2 bits.
#   - Every other format goes through RGB, like the sprite hash. For PNG
#     (RGBA/NRGBA/Gray) this is the same arithmetic; for paletted, 16-bit and
#     alpha images Go's generic 16-bit path can differ by a bit or two.
#   - Go ignores EXIF orientation, so the phash does too.
#   - fast=True decodes JPEGs at 1/8 size first (libjpeg DCT scaling): about 25x
#     faster on large images, but about 1 in 10 hashes differ from Stash by 2-4 bits.
#   - The remaining 2-bit misses come from Go's own JPEG decoder (it changed between
#     Go 1.25 and 1.27, so even Stash builds differ). image_phash_backend = "go"
#     hands the phash to tools/imagephash instead: Stash's code, built with the Go
#     version of the Stash release (231/231 exact against Stash v0.32.0). See GoHasher.
#
# Thumbnails: Stash writes <thumbnails>/<md5[0:2]>/<md5[2:4]>/<md5>_640.jpg for
# images larger than 640 px on either side, using vips (Q=70, metadata stripped,
# EXIF rotation applied) or ffmpeg. GIFs and animated WebPs get none. Stash only
# checks that the file exists, so this writes the same name and size with Pillow.

import errno
import io
import math
import os
import signal
import struct
import subprocess
import threading
import time
import zipfile

import numpy as np
from PIL import Image, ImageOps
from scipy.fft import dct

# The library has 100+ MP images; Pillow refuses anything over ~89 MP by default.
Image.MAX_IMAGE_PIXELS = None

HASH_SIZE = 8
THUMB_SIZE = 640                 # models.DefaultGthumbWidth
THUMB_QUALITY = 70               # vips .jpg[Q=70,strip]
FAST_DRAFT_SIZE = 128            # JPEG draft target for fast=True (1/8 scale for most images)


class NotForThumbnail(Exception):
    """The image gets no thumbnail (animated)."""


# ─────────────────────────────────────────────
# Thumbnail paths and rules
# ─────────────────────────────────────────────
def thumbnail_path(root, md5):
    """Where Stash looks for the thumbnail of an image whose primary file has this md5."""
    return os.path.join(root, md5[0:2], md5[2:4], f"{md5}_{THUMB_SIZE}.jpg")


def wants_thumbnail(width, height, fmt):
    """Stash makes thumbnails only for images larger than 640 px on either side, and never for GIFs."""
    if (fmt or "").lower() == "gif":
        return False
    return max(width or 0, height or 0) > THUMB_SIZE


# ─────────────────────────────────────────────
# nfnt/resize bilinear (same arithmetic as phash_generator._nfnt_resize_bilinear)
# ─────────────────────────────────────────────
def _weights(src_len, dst_len):
    scale = src_len / dst_len
    flen = 2 * max(int(math.ceil(scale)), 1)
    ff = min(1.0 / scale, 1.0)
    ix = scale * (np.arange(dst_len) + 0.5) - 0.5
    offsets = ix.astype(np.int64) - flen // 2 + 1            # int(ix) truncates toward zero, like Go
    v = np.abs((ix - offsets)[:, None] - np.arange(flen)[None, :]) * ff
    coeffs = (np.maximum(0.0, 1.0 - v) * 256.0).astype(np.int64)   # int16(kernel * 256)
    return coeffs, offsets, flen


def _resize_pass(arr, dst_len, maximum):
    """One horizontal pass over (h, w, c); returns (dst_len, h, c), transposed like nfnt."""
    h, w, channels = arr.shape
    coeffs, offsets, flen = _weights(w, dst_len)
    idx = np.clip(offsets[:, None] + np.arange(flen)[None, :], 0, w - 1)
    acc = np.zeros((h, dst_len, channels), np.int64)
    # One tap at a time: memory stays at h x 64 x c even for 100 MP images
    for i in range(flen):
        acc += arr[:, idx[:, i], :].astype(np.int64) * coeffs[None, :, i, None]
    out = np.clip(acc // coeffs.sum(axis=1)[None, :, None], 0, maximum)
    return out.astype(np.uint8 if maximum == 255 else np.uint16).transpose(1, 0, 2)


def resize64(arr, maximum=255):
    """
    nfnt/resize Bilinear to 64x64 for an (h, w, c) array: 8-bit channels
    (maximum 255) or 16-bit ones (65535, nfnt's Gray16 path).
    """
    return _resize_pass(_resize_pass(arr, 64, maximum), 64, maximum)


# ─────────────────────────────────────────────
# Grayscale (goimagehash pixel2Gray) and the hash
# ─────────────────────────────────────────────
def gray_from_rgb8(arr):
    """pixel2Gray for 8-bit RGB: Go's r/257 of r*0x101 is r again."""
    a = arr.astype(np.float64)
    return 0.299 * a[..., 0] + 0.587 * a[..., 1] + 0.114 * a[..., 2]


def _go_clamp16(v):
    """The clamp in Go's color.YCbCr.RGBA(): 24-bit fixed point to 16 bits."""
    v = v & 0xFFFFFFFF
    in_range = (v & 0xFF000000) == 0
    negative = (v & 0x80000000) != 0
    return np.where(in_range, v >> 8, np.where(negative, 0, 0xFFFF))


def gray_from_ycbcr(arr):
    """color.YCbCr{Y, Cb, Cr}.RGBA() followed by pixel2Gray, exactly as Go computes it."""
    yy = arr[..., 0].astype(np.int64) * 0x10101
    cb = arr[..., 1].astype(np.int64) - 128
    cr = arr[..., 2].astype(np.int64) - 128
    r = _go_clamp16(yy + 91881 * cr)
    g = _go_clamp16(yy - 22554 * cb - 46802 * cr)
    b = _go_clamp16(yy + 116130 * cb)
    return 0.299 * (r // 257) + 0.587 * (g // 257) + 0.114 * (b // 256)


def hash_from_gray(pixels):
    """2D DCT-II of the 64x64 gray image, median of the top-left 8x8 → 16-char hex (MSB first)."""
    coeffs = dct(dct(pixels, type=2, axis=1), type=2, axis=0)[:HASH_SIZE, :HASH_SIZE].flatten()
    median = np.median(coeffs)
    value = 0
    for idx, c in enumerate(coeffs):
        if c > median:
            value |= 1 << (63 - idx)
    return f"{value:016x}"


# MPO (camera 3D / multi-picture JPEG) starts with an ordinary JPEG, which is
# what Go's decoder reads.
_JPEG_FORMATS = ("JPEG", "MPO")
_GRAY16_MODES = ("I", "I;16", "I;16B", "I;16L", "I;16N")


def _is_ycbcr_jpeg(im):
    """True when Go would decode this file to *image.YCbCr (3-component JPEG, not Adobe RGB)."""
    if im.format not in _JPEG_FORMATS or im.mode not in ("RGB", "YCbCr"):
        return False
    return im.info.get("adobe_transform", 1) != 0


def _has_alpha(im):
    return im.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in im.info


def _premultiplied_rgb(im):
    """
    RGB of an image with transparency, each channel multiplied by alpha the way
    nfnt does for Go's *image.NRGBA (c * a / 255, integer). Go hashes these
    values, so a hidden colour under a transparent pixel does not count.
    Done in strips of rows to keep memory down on big images.
    """
    rgba = np.asarray(im.convert("RGBA"))
    out = np.empty(rgba.shape[:2] + (3,), np.uint8)
    for top in range(0, rgba.shape[0], 1024):
        part = rgba[top:top + 1024].astype(np.uint16)
        out[top:top + 1024] = part[..., :3] * part[..., 3:4] // 255
    return out


def _gray16_array(im):
    """A 16-bit grayscale image (Pillow mode I / I;16) as an (h, w, 1) uint16 array."""
    return np.clip(np.asarray(im).astype(np.int64), 0, 0xFFFF).astype(np.uint16)[..., None]


def phash_image(data, fast=False):
    """Stash-compatible phash of an encoded image (bytes). Returns 16-char hex."""
    im = Image.open(io.BytesIO(data))
    if _is_ycbcr_jpeg(im):
        im.draft("YCbCr", (FAST_DRAFT_SIZE, FAST_DRAFT_SIZE) if fast else im.size)
        arr = np.asarray(im)
        if im.mode != "YCbCr" or arr.ndim != 3:
            raise ValueError(f"unexpected JPEG decode mode {im.mode}")
        return hash_from_gray(gray_from_ycbcr(resize64(arr)))
    if fast and im.format in _JPEG_FORMATS:
        im.draft(im.mode, (FAST_DRAFT_SIZE, FAST_DRAFT_SIZE))
    # Multi-frame files (GIF, APNG, TIFF...): Go's image.Decode returns the first
    # frame, which is the frame Pillow opens on
    if im.mode in _GRAY16_MODES:
        # 16-bit grayscale: Go resizes it as *image.Gray16, then pixel2Gray
        # divides by 257 (red, green) and 256 (blue)
        small = resize64(_gray16_array(im), 0xFFFF)[..., 0].astype(np.int64)
        return hash_from_gray(0.299 * (small // 257) + 0.587 * (small // 257) + 0.114 * (small // 256))
    if _has_alpha(im):
        return hash_from_gray(gray_from_rgb8(resize64(_premultiplied_rgb(im))))
    rgb = im.convert("RGB")
    return hash_from_gray(gray_from_rgb8(resize64(np.asarray(rgb))))


def thumbnail_jpeg(data):
    """640 px thumbnail of an encoded image (bytes), as JPEG bytes. Raises NotForThumbnail for animations."""
    im = Image.open(io.BytesIO(data))
    # Stash makes none for GIFs and animated WebPs. Other multi-frame files
    # (MPO, APNG, TIFF) get one of their first frame.
    if im.format == "GIF" or (im.format == "WEBP" and getattr(im, "is_animated", False)):
        raise NotForThumbnail(f"animated {im.format}")
    if im.format in _JPEG_FORMATS:
        im.draft("RGB", (THUMB_SIZE, THUMB_SIZE))    # decode at the smallest scale still >= 640
    im = ImageOps.exif_transpose(im)
    if im.mode in _GRAY16_MODES:
        # 16-bit grayscale: scale to 8 bits (a plain convert clips it to white)
        im = Image.fromarray((_gray16_array(im)[..., 0] // 257).astype(np.uint8), "L")
    alpha = _has_alpha(im)
    if im.mode != ("RGBA" if alpha else "RGB"):
        im = im.convert("RGBA" if alpha else "RGB")
    im.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS, reducing_gap=3.0)
    if alpha:
        # JPEG has no transparency: flatten onto black, as Stash's vips does
        flat = Image.new("RGB", im.size)
        flat.paste(im, mask=im.getchannel("A"))
        im = flat
    out = io.BytesIO()
    im.save(out, "JPEG", quality=THUMB_QUALITY)       # no exif/icc passed on: metadata stripped
    return out.getvalue()


# ─────────────────────────────────────────────
# Go helper (image_phash_backend = "go")
# ─────────────────────────────────────────────
class GoHelperError(RuntimeError):
    """The Go helper could not be started or stopped answering."""


class GoHasher:
    """
    One `imagephash -serve` process, kept for the life of a worker process. Each
    request is a 4-byte big-endian length and the encoded image; the answer is one
    line: "OK <hex>", "FORMAT <msg>" (Go has no decoder for it) or "ERR <msg>".
    The helper exits when its stdin closes, so it goes away with the worker.
    """

    def __init__(self, binary):
        self.binary = binary
        self.proc = None
        # One request at a time: worker processes send one image at a time anyway, but
        # threads sharing the process's helper (thread pools, the tests) would interleave
        # requests and answers and wait forever
        self._lock = threading.Lock()

    def _start(self):
        # One core per worker, like the Python hasher: the pool size already
        # accounts for the CPUs
        env = dict(os.environ, GOMAXPROCS="1")
        try:
            self.proc = subprocess.Popen([self.binary, "-serve"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, env=env)
        except OSError as e:
            raise GoHelperError(f"could not start the Go helper {self.binary}: {e}") from e

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    def phash(self, data):
        """(kind, value): ("OK", 16-char hex), ("FORMAT", message) or ("ERR", message)."""
        with self._lock:
            return self._phash(data)

    def _phash(self, data):
        for attempt in (1, 2):
            if self.proc is None or self.proc.poll() is not None:
                self.close()
                self._start()
            try:
                self.proc.stdin.write(struct.pack(">I", len(data)))
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
            except OSError:
                line = b""
            if line:
                kind, _, value = line.decode("utf-8", "replace").strip().partition(" ")
                if kind == "OK" and len(value) == 16:
                    return kind, value.lower()
                if kind in ("FORMAT", "ERR"):
                    return kind, value
                self.close()
                raise GoHelperError(f"unexpected answer from the Go helper: {line[:200]!r}")
            # The helper died (killed, out of memory): start a new one and retry once
            code = self.proc.poll() if self.proc else None
            self.close()
            if attempt == 2:
                raise GoHelperError(f"the Go helper stopped (exit code {code})")


_go_hasher = None


def _go(binary):
    global _go_hasher
    if _go_hasher is None or _go_hasher.binary != binary:
        if _go_hasher is not None:
            _go_hasher.close()
        _go_hasher = GoHasher(binary)
    return _go_hasher


def phash_for_job(data, job):
    """The phash for a worker job: the Go helper when job["backend"] == "go", else Python."""
    if job.get("backend") != "go":
        return phash_image(data, fast=job.get("fast", False))
    kind, value = _go(job["go_binary"]).phash(data)
    if kind == "OK":
        return value
    # Go cannot decode it (Stash would convert it with ffmpeg, or fail): Pillow
    # decodes more formats and damaged files, so hash it the Python way
    try:
        return phash_image(data)
    except Exception as e:
        raise ValueError(f"Go: {value}; Python: {type(e).__name__}: {e}") from e


def write_atomic(path, data):
    """Write a file so readers (Stash) never see a partial one."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ─────────────────────────────────────────────
# Reading images, also from zip galleries
# ─────────────────────────────────────────────
class ZipMemberMissing(LookupError):
    """The zip has no member with the name Stash recorded."""


def _member_index(zf):
    """Name → ZipInfo, also under the other spellings a member name can have in Stash."""
    index = {}
    for info in zf.infolist():
        names = {info.filename, info.filename.replace("\\", "/")}
        if not info.flag_bits & 0x800:
            # No UTF-8 flag: Python decoded the name as cp437. Many old zips hold
            # UTF-8 (or Latin-1) bytes anyway, which is how Stash shows them.
            raw = info.filename.encode("cp437", errors="replace")
            for encoding in ("utf-8", "latin-1"):
                try:
                    names.add(raw.decode(encoding))
                except UnicodeDecodeError:
                    pass
            names.add(raw.decode("utf-8", errors="replace"))
        for name in names:
            index.setdefault(name, info)
    return index


class ZipCache:
    """
    A few open zips per worker process, so one gallery's zip is opened once.
    Locked: a worker process runs one job at a time, but tests use a thread pool.
    """

    def __init__(self, size=4):
        self.size = size
        self._open = {}       # path -> (ZipFile, index); insertion order = age
        self._lock = threading.Lock()

    def read(self, zip_path, member):
        with self._lock:
            return self._read(zip_path, member)

    def _read(self, zip_path, member):
        entry = self._open.pop(zip_path, None)
        if entry is None:
            zf = zipfile.ZipFile(zip_path)
            entry = (zf, _member_index(zf))
            while len(self._open) >= self.size:
                old_path = next(iter(self._open))
                self._open.pop(old_path)[0].close()
        self._open[zip_path] = entry
        zf, index = entry
        info = index.get(member) or index.get(member.replace("\\", "/"))
        if info is None:
            raise ZipMemberMissing(f"no member {member!r} in {zip_path}")
        return zf.read(info)

    def close(self):
        with self._lock:
            for zf, _ in self._open.values():
                zf.close()
            self._open.clear()


_zip_cache = ZipCache()


def read_source(zip_path, member, file_path):
    """Bytes of one image: a zip member (zip_path, member) or a plain file (file_path)."""
    if zip_path:
        return _zip_cache.read(zip_path, member)
    with open(file_path, "rb") as f:
        return f.read()


# ─────────────────────────────────────────────
# Worker process entry points
# ─────────────────────────────────────────────
PARENT_CHECK_SECONDS = 2


def _exit_with_parent(parent_pid):
    """
    A pool worker whose main process is gone (killed, or a forced second Ctrl+C,
    which skips cleanup) would otherwise wait for work forever. On POSIX the
    worker is re-parented when its parent dies, so the parent id changes.
    """
    while True:
        if os.getppid() != parent_pid:
            os._exit(0)
        time.sleep(PARENT_CHECK_SECONDS)


def worker_init(parent_pid=None):
    """
    Pool initializer; pass initargs=(os.getpid(),) from the main process.
    Ctrl+C is handled by the main process, which stops the pool; workers ignore it.
    Workers also exit on their own when the main process dies (POSIX). The main
    process's pid is passed in, because a worker that is still starting when the
    main process dies would otherwise take its new parent (init) for the real one.
    """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if os.name == "posix":
        parent = parent_pid or os.getppid()
        threading.Thread(target=_exit_with_parent, args=(parent,), name="parent-watch", daemon=True).start()


def process_image(job):
    """
    Do one image's work. `job` keys: image_id, file_id, zip_path, member, file_path,
    phash (bool), thumb_path (str or None), fast (bool), dry_run (bool: make the
    thumbnail but do not write it), backend ("python" or "go") and go_binary.
    Returns a dict: image_id, file_id, phash, phash_error, thumb ('written' / 'exists' /
    'skipped' / 'dry-run' / 'no-space' / None), thumb_error, seconds. Never raises.
    'no-space': the disk (or quota) is full, which is not the image's fault.
    """
    start = time.monotonic()
    times = {}               # seconds per step: read, phash, thumb (make), write (exists check + write)
    result = {"image_id": job["image_id"], "file_id": job["file_id"], "phash": None,
              "phash_error": None, "thumb": None, "thumb_error": None, "times": times}
    try:
        data = read_source(job.get("zip_path"), job.get("member"), job.get("file_path"))
        times["read"] = time.monotonic() - start
    except Exception as e:
        message = f"could not read image: {type(e).__name__}: {e}"
        if job.get("phash"):
            result["phash_error"] = message
        if job.get("thumb_path"):
            result["thumb_error"] = message
        result["seconds"] = time.monotonic() - start
        return result

    if job.get("phash"):
        step = time.monotonic()
        try:
            result["phash"] = phash_for_job(data, job)
        except Exception as e:
            result["phash_error"] = f"{type(e).__name__}: {e}"
        times["phash"] = time.monotonic() - step

    path = job.get("thumb_path")
    if path:
        try:
            step = time.monotonic()
            exists = os.path.exists(path)
            times["write"] = time.monotonic() - step
            if exists:
                result["thumb"] = "exists"      # another node made it meanwhile
            elif job.get("dry_run"):
                thumbnail_jpeg(data)
                result["thumb"] = "dry-run"
            else:
                step = time.monotonic()
                jpeg = thumbnail_jpeg(data)
                times["thumb"] = time.monotonic() - step
                step = time.monotonic()
                write_atomic(path, jpeg)
                times["write"] += time.monotonic() - step
                result["thumb"] = "written"
        except NotForThumbnail:
            result["thumb"] = "skipped"
        except OSError as e:
            if e.errno in (errno.ENOSPC, errno.EDQUOT):
                result["thumb"] = "no-space"
            else:
                result["thumb_error"] = f"{type(e).__name__}: {e}"
        except Exception as e:
            result["thumb_error"] = f"{type(e).__name__}: {e}"

    result["seconds"] = time.monotonic() - start
    return result
