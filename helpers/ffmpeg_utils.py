# helpers/ffmpeg_utils.py
#
# Shared plumbing for every external process the hasher starts:
#   - run():            subprocess wrapper with a mandatory timeout, isolated from the
#                       terminal's Ctrl+C, and tracked so shutdown can stop it deliberately
#   - request_shutdown: flips the global shutdown flag and terminates running children
#   - atomic_output():  write to a temp name, rename into place only on success
#   - tmp_path():       per-process temp directory under <project>/.tmp
#   - h264_encode_args: the one place that decides VAAPI / NVENC / software encode options

import atexit
import contextlib
import os
import shutil
import signal
import socket
import subprocess
import threading

import config

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP_BASE = os.path.join(PROJECT_DIR, ".tmp")
_RUN_PREFIX = f"{socket.gethostname()}-"
_RUN_DIR = os.path.join(TMP_BASE, f"{_RUN_PREFIX}{os.getpid()}")

shutdown_event = threading.Event()


class ShutdownRequested(BaseException):
    """
    Raised inside worker threads once shutdown has been requested.

    Deliberately a BaseException: the many `except Exception` handlers that log a
    failure and tag the scene as an error must NOT see an interrupted job as a
    failed one. `finally` blocks (claim release, temp cleanup) still run.
    """


# ─────────────────────────────────────────────
# Process tracking / shutdown
# ─────────────────────────────────────────────
_procs = set()
_procs_lock = threading.Lock()
_semaphore = None
_semaphore_lock = threading.Lock()


def _get_semaphore():
    """Optional global cap on concurrent child processes (config.max_ffmpeg_procs, 0 = no cap)."""
    global _semaphore
    limit = getattr(config, "max_ffmpeg_procs", 0) or 0
    if limit <= 0:
        return None
    with _semaphore_lock:
        if _semaphore is None:
            _semaphore = threading.BoundedSemaphore(limit)
        return _semaphore


def _signal_proc(proc, kill=False):
    """Signal a child and everything it started (each child leads its own process group)."""
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL if kill else signal.SIGTERM)
        elif kill:
            proc.kill()
        else:
            proc.terminate()
    except Exception:
        pass


def _signal_all(kill=False):
    with _procs_lock:
        procs = list(_procs)
    for proc in procs:
        _signal_proc(proc, kill)


def request_shutdown():
    """Set the shutdown flag and stop every running child. Safe to call from a signal handler."""
    shutdown_event.set()

    def _stop():
        _signal_all(kill=False)
        # Anything still alive after a grace period gets SIGKILL
        if not _wait_for_children(3.0):
            _signal_all(kill=True)

    threading.Thread(target=_stop, daemon=True).start()


def kill_all():
    """Immediately SIGKILL every running child (used for a forced exit)."""
    _signal_all(kill=True)


def _wait_for_children(seconds):
    import time
    deadline = time.time() + seconds
    while time.time() < deadline:
        with _procs_lock:
            if not _procs:
                return True
        time.sleep(0.1)
    return False


def run(cmd, timeout, check=True):
    """
    Run an external command and return a CompletedProcess.

    - Children run in their own session/process group, so a Ctrl+C typed in the
      terminal reaches only the Python process; shutdown stops them deliberately.
    - A timeout is always required; on expiry the child is killed and
      subprocess.TimeoutExpired is raised.
    - Raises ShutdownRequested instead of an error when the run was cut short
      by shutdown.
    """
    if shutdown_event.is_set():
        raise ShutdownRequested()

    sem = _get_semaphore()
    if sem is not None:
        while not sem.acquire(timeout=0.5):
            if shutdown_event.is_set():
                raise ShutdownRequested()
    try:
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if os.name == "posix":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(cmd, **kwargs)
        with _procs_lock:
            _procs.add(proc)
        try:
            if shutdown_event.is_set():
                _signal_proc(proc)
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _signal_proc(proc, kill=True)
                proc.communicate()
                raise
        finally:
            with _procs_lock:
                _procs.discard(proc)
    finally:
        if sem is not None:
            sem.release()

    if proc.returncode != 0:
        if shutdown_event.is_set():
            raise ShutdownRequested()
        if check:
            raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def error_detail(exc):
    """Short human-readable reason for a failed run() call."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timed out after {exc.timeout:.0f}s"
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        lines = stderr.strip().splitlines()
        if lines:
            return lines[-1]
        if exc.returncode < 0:
            return f"killed by signal {-exc.returncode}"
        return f"exit status {exc.returncode}"
    return str(exc)


def probe_duration(video_path, timeout=60):
    """Return the container duration in seconds via ffprobe. Raises RuntimeError if unknown."""
    try:
        result = run(
            [config.ffprobe, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', video_path],
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"Could not determine duration for {video_path}: ffprobe {error_detail(e)}")
    try:
        return float(result.stdout.strip())
    except (ValueError, TypeError):
        stderr = result.stderr.decode('utf-8', errors='replace').strip()
        raise RuntimeError(f"Could not determine duration for {video_path}: {stderr}")


# ─────────────────────────────────────────────
# Encoder selection
# ─────────────────────────────────────────────
def h264_encode_args(use_vaapi, vaapi_device, width=640):
    """
    Return (input_options, output_options) for an H.264 encode scaled to `width`
    with the aspect ratio preserved (even height).

    input_options go before `-i`; output_options go after it. Output is always
    8-bit 4:2:0: 10-bit sources would otherwise fail on NVENC or give an H.264
    profile browsers cannot play.
    """
    if use_vaapi and vaapi_device:
        return (
            ['-vaapi_device', vaapi_device],
            ['-vf', f'format=nv12,hwupload,scale_vaapi=w={width}:h=-2',
             '-c:v', 'h264_vaapi', '-global_quality', '18'],
        )
    if config.nvenc:
        return (
            [],
            ['-vf', f'scale={width}:-2,format=yuv420p', '-c:v', 'h264_nvenc', '-cq:v', '18', '-preset', 'p4'],
        )
    return (
        [],
        ['-vf', f'scale={width}:-2,format=yuv420p', '-c:v', 'libx264', '-crf', '18', '-preset', 'slow'],
    )


def h264_hw_decode_args(use_vaapi, vaapi_device, width=640):
    """
    Like h264_encode_args, but decoding on the GPU as well, so frames never leave
    it: (input_options, output_options), or None when no GPU decode applies.

    Not every codec can be decoded by every GPU. Callers try this first and fall
    back to h264_encode_args (software decode, same encoder) when ffmpeg fails.
    """
    if not config.hw_decode:
        return None
    if use_vaapi and vaapi_device:
        return (
            ['-hwaccel', 'vaapi', '-hwaccel_device', vaapi_device, '-hwaccel_output_format', 'vaapi'],
            ['-vf', f'scale_vaapi=w={width}:h=-2:format=nv12',
             '-c:v', 'h264_vaapi', '-global_quality', '18'],
        )
    if config.nvenc and cuda_decode:
        return (
            ['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda'],
            ['-vf', f'scale_cuda={width}:-2:format=nv12',
             '-c:v', 'h264_nvenc', '-cq:v', '18', '-preset', 'p4'],
        )
    return None


# ─────────────────────────────────────────────
# CUDA (NVIDIA) decode for frame extraction
# ─────────────────────────────────────────────
# Decided once at startup by resolve_cuda_decode(); read by the sprite, phash,
# preview and marker generators. VAAPI, when in use, takes precedence over it.
cuda_decode = False


def cuda_frame_args(width):
    """
    Return (input_options, video_filter) for grabbing a frame scaled to `width`
    with NVDEC decode and GPU scaling. format=nv12 on the GPU makes 10-bit
    sources downloadable as 8-bit.
    """
    return (
        ['-hwaccel', 'cuda', '-hwaccel_output_format', 'cuda'],
        f'scale_cuda={width}:-2:format=nv12,hwdownload,format=nv12',
    )


# Starting a GPU context costs ~0.4s per ffmpeg process on NVIDIA, which makes one
# process per frame slower than software decode. Frames are therefore grabbed
# several per process (one seeked input each). Every input holds a decoder in GPU
# memory, so both the frames per process and the processes running at once are bounded.
#
# Measured for one process holding 8 decoders of a 4K HEVC file: about 2.4 GB of RAM
# and 2.1 GB of GPU memory. The number of decoders per process therefore shrinks with
# the frame size, and each decoder runs single-threaded: threads add nothing to GPU
# decoding, and without the limit a codec that silently falls back to software would
# start one frame-threaded decoder per input (5.7 GB for the same 8 inputs at 16 threads).
HW_FRAMES_PER_PROCESS = 8
_hw_slots = threading.BoundedSemaphore(2)


def probe_frame_pixels(video_path, timeout=60):
    """Width x height of the first video stream, or None when it cannot be read."""
    try:
        result = run(
            [config.ffprobe, '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height', '-of', 'csv=p=0:s=x', video_path],
            timeout=timeout, check=False,
        )
        width, height = result.stdout.decode('utf-8', errors='replace').split()[0].split('x')[:2]
        return int(width) * int(height)
    except ShutdownRequested:
        raise
    except Exception:
        return None


def hw_frames_per_process(pixels):
    """Decoders to open in one ffmpeg process for a video of `pixels` per frame."""
    if pixels is None:
        return 2                      # unknown size: assume the worst
    if pixels <= 1920 * 1088:
        return HW_FRAMES_PER_PROCESS  # up to 1080p
    if pixels <= 2560 * 1440:
        return 4
    return 2                          # 4K and above


def hw_extract_frames(video_path, jobs, width, hw, device=None, gpu_scale=False, timeout=180):
    """
    Grab one frame per (timestamp, output_path) in `jobs`, decoding on the GPU.

    hw:        'cuda' or 'vaapi'
    device:    VAAPI render node, or CUDA device index (None = first GPU)
    gpu_scale: True  = scale on the GPU too (fastest; pixels differ slightly from
                       ffmpeg's software scaler)
               False = download the decoded frame and scale on the CPU, which gives
                       the same pixels as a pure software frame grab. A codec the
                       GPU cannot decode is then decoded in software by ffmpeg
                       itself, with the same result.

    Raises on any failure, so the caller can fall back to software.
    """
    if hw == 'vaapi':
        init = f'vaapi=hw:{device}' if device else 'vaapi=hw'
        gpu_vf = f'scale_vaapi={width}:-2,hwdownload,format=bgr0'
    elif hw == 'cuda':
        init = f'cuda=hw:{device}' if device not in (None, '') else 'cuda=hw'
        gpu_vf = cuda_frame_args(width)[1]
    else:
        raise ValueError(f"Unknown hardware decoder: {hw!r}")
    vf = gpu_vf if gpu_scale else f'scale={width}:-2'

    per_process = hw_frames_per_process(probe_frame_pixels(video_path))
    for start in range(0, len(jobs), per_process):
        chunk = jobs[start:start + per_process]
        cmd = [config.ffmpeg, '-v', 'error', '-y', '-init_hw_device', init]
        for timestamp, _ in chunk:
            cmd += ['-threads', '1', '-hwaccel', hw, '-hwaccel_device', 'hw']
            if gpu_scale:
                cmd += ['-hwaccel_output_format', hw]
            cmd += ['-ss', repr(float(timestamp)), '-i', video_path]
        for n, (_, output) in enumerate(chunk):
            cmd += ['-map', f'{n}:v:0', '-frames:v', '1', '-vf', vf, output]
        with _hw_slots:
            run(cmd, timeout=timeout)
        for _, output in chunk:
            if not os.path.exists(output) or os.path.getsize(output) == 0:
                raise RuntimeError(f"{hw} frame extraction produced no output: {output}")


def cuda_extract_frames(video_path, jobs, width, timeout=180):
    """CUDA decode and GPU scaling (used for sprite frames, where exact pixels do not matter)."""
    hw_extract_frames(video_path, jobs, width, 'cuda', device=config.cuda_device,
                      gpu_scale=True, timeout=timeout)


def cuda_decode_works():
    """Decode and GPU-scale one frame of a generated clip. Returns (ok, message)."""
    sample = tmp_path('cuda_probe.mkv')
    frame = tmp_path('cuda_probe.png')
    try:
        os.makedirs(os.path.dirname(sample), exist_ok=True)
        run([config.ffmpeg, '-v', 'error', '-y', '-f', 'lavfi',
             '-i', 'testsrc2=s=640x360:r=25:d=1', '-pix_fmt', 'yuv420p',
             '-c:v', 'libx264', '-preset', 'ultrafast', sample], timeout=60)
        cuda_extract_frames(sample, [(0, frame)], 160, timeout=60)
        return True, "CUDA decode working"
    except Exception as e:
        return False, f"CUDA decode failed: {error_detail(e)}"
    finally:
        for path in (sample, frame):
            if os.path.exists(path):
                os.unlink(path)


def resolve_cuda_decode(vaapi_in_use):
    """
    Decide whether frame extraction uses CUDA decode and remember it.
    config.cuda_decode: True = use it, False = never, None = follow config.nvenc.
    Returns (enabled, message).
    """
    global cuda_decode
    cuda_decode = False
    wanted = config.cuda_decode if config.cuda_decode is not None else bool(config.nvenc)
    if not wanted:
        return False, "CUDA decode not enabled"
    if vaapi_in_use:
        return False, "CUDA decode not used (VAAPI is active)"
    ok, message = cuda_decode_works()
    cuda_decode = ok
    return ok, message


# ─────────────────────────────────────────────
# Output and temp files
# ─────────────────────────────────────────────
@contextlib.contextmanager
def atomic_output(final_path):
    """
    Yield a temp path next to `final_path` (same extension, so ffmpeg picks the
    right muxer). On clean exit the temp file is renamed over `final_path`; on any
    error or interruption it is deleted, so a partial file never looks finished.
    """
    directory, name = os.path.split(final_path)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, f".partial-{os.getpid()}-{threading.get_ident()}-{name}")
    try:
        yield tmp
        if not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            raise RuntimeError(f"No output produced for {name}")
        os.replace(tmp, final_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def tmp_path(name):
    """Path for a temp file/dir inside this process's own temp directory."""
    os.makedirs(_RUN_DIR, exist_ok=True)
    return os.path.join(_RUN_DIR, name)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except Exception:
        return True
    return True


def clean_tmp(final=False):
    """
    Remove this process's temp directory, plus directories left behind by dead
    processes on this host. Other live instances (or other hosts sharing the
    project directory) are left alone. With final=True, .tmp itself is removed
    when nothing else is using it.
    """
    shutil.rmtree(_RUN_DIR, ignore_errors=True)
    try:
        entries = os.listdir(TMP_BASE)
    except OSError:
        entries = []
    for entry in entries:
        if not entry.startswith(_RUN_PREFIX):
            continue
        pid_text = entry[len(_RUN_PREFIX):]
        if pid_text.isdigit() and os.name == "posix" and not _pid_alive(int(pid_text)):
            shutil.rmtree(os.path.join(TMP_BASE, entry), ignore_errors=True)
    if final:
        try:
            os.rmdir(TMP_BASE)  # only succeeds when empty
        except OSError:
            pass


# Never leave this process's temp directory behind, whatever the exit path
atexit.register(clean_tmp, final=True)
