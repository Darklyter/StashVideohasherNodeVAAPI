# health_check.py

import os
import sys
import subprocess
from helpers.stash_utils import stash, check_tags
from helpers import ffmpeg_utils
import config

def check_stash_connection():
    """Verify Stash API is reachable"""
    try:
        # Simple API call to verify connection
        stash.find_scenes(filter={"per_page": 1}, fragment="id")
        return True, "Stash API connection successful"
    except Exception as e:
        return False, f"Stash API connection failed: {e}"

def check_stash_tags():
    """Verify the tag ids in config.py are set, distinct and exist in Stash"""
    try:
        problems = check_tags()
    except Exception as e:
        return False, f"Could not check tags: {e}"
    if problems:
        return False, "; ".join(problems)
    return True, "Tag ids found in Stash"

def check_phash_backend():
    """Verify the configured phash backend is ready"""
    if config.phash_backend == "binary":
        binary_path = config.binary
        if not os.path.exists(binary_path):
            return False, f"Binary not found: {binary_path}"
        if not os.access(binary_path, os.X_OK):
            return False, f"Binary not executable: {binary_path}"
        return True, f"Binary found: {binary_path}"
    else:
        try:
            import numpy
            import scipy
            return True, f"Python phash ready (numpy {numpy.__version__}, scipy {scipy.__version__})"
        except ImportError as e:
            return False, f"Missing dependency: {e} — run: pip install numpy scipy"

def check_ffmpeg_available():
    """Verify ffmpeg and ffprobe are available"""
    try:
        subprocess.run([config.ffmpeg, '-version'], capture_output=True, check=True, timeout=10)
        subprocess.run([config.ffprobe, '-version'], capture_output=True, check=True, timeout=10)
        return True, "FFmpeg and FFprobe available"
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        return False, f"FFmpeg/FFprobe not available: {e}"

def check_output_paths(media=None):
    """
    Verify output paths are writable. `media` is the set of outputs this run
    writes ('sprite', 'preview', 'marker', 'image_thumbnail'); None = what the generate_*
    settings enable.
    """
    if media is None:
        media = {name for name, on in (("sprite", config.generate_sprite),
                                       ("preview", config.generate_preview),
                                       ("marker", config.generate_markers),
                                       ("image_thumbnail", config.generate_image_thumbnails)) if on}
    paths_to_check = []

    if "sprite" in media:
        paths_to_check.append(("Sprite path", config.sprite_path))

    if "preview" in media:
        paths_to_check.append(("Preview path", config.preview_path))

    if "marker" in media:
        paths_to_check.append(("Marker path", config.marker_path))

    if "image_thumbnail" in media:
        paths_to_check.append(("Image thumbnail path", config.image_thumbnail_path))

    for name, path in paths_to_check:
        if not os.path.exists(path):
            return False, f"{name} does not exist: {path}"
        if not os.access(path, os.W_OK):
            return False, f"{name} is not writable: {path}"

    return True, "All output paths are writable"

def check_vaapi_device(vaapi_device):
    """Verify VAAPI device is accessible if VAAPI is enabled"""
    if vaapi_device and not config.windows:
        if not os.path.exists(vaapi_device):
            return False, f"VAAPI device not found: {vaapi_device}"
        if not os.access(vaapi_device, os.R_OK | os.W_OK):
            return False, f"VAAPI device not accessible: {vaapi_device}"
        return True, f"VAAPI device accessible: {vaapi_device}"
    return True, "VAAPI check skipped (disabled or Windows)"

def check_vaapi_encoding(vaapi_device):
    """Test a real VAAPI encode using a synthetic source — verifies ffmpeg can use the GPU"""
    if config.windows:
        return True, "VAAPI encoding check skipped (Windows)"
    test_output = ffmpeg_utils.tmp_path("vaapi_encode_test.mp4")
    try:
        os.makedirs(os.path.dirname(test_output), exist_ok=True)
        result = subprocess.run([
            config.ffmpeg,
            '-f', 'lavfi', '-i', 'testsrc=duration=1:size=128x72:rate=10',
            '-vaapi_device', vaapi_device,
            '-vf', 'format=nv12,hwupload,scale_vaapi=128:72',
            '-c:v', 'h264_vaapi',
            '-global_quality', '25',
            '-an', '-y', test_output
        ], capture_output=True, timeout=30)
        if result.returncode != 0:
            lines = result.stderr.decode('utf-8', errors='replace').strip().splitlines()
            error = lines[-1] if lines else "no error output"
            return False, f"VAAPI encode failed: {error}"
        if not os.path.exists(test_output) or os.path.getsize(test_output) == 0:
            return False, "VAAPI encode produced no output"
        return True, f"VAAPI encoding working on {vaapi_device}"
    except subprocess.TimeoutExpired:
        return False, "VAAPI encode test timed out"
    except Exception as e:
        return False, f"VAAPI encode test error: {e}"
    finally:
        if os.path.exists(test_output):
            os.remove(test_output)

def check_nvenc_encoding():
    """Test a real NVENC encode using a synthetic source — verifies ffmpeg can use the NVIDIA GPU"""
    test_output = ffmpeg_utils.tmp_path("nvenc_encode_test.mp4")
    try:
        os.makedirs(os.path.dirname(test_output), exist_ok=True)
        result = subprocess.run([
            config.ffmpeg,
            # 256x144: newer NVIDIA cards reject frames below about 160x90
            '-f', 'lavfi', '-i', 'testsrc=duration=1:size=256x144:rate=10',
            '-vf', 'format=yuv420p',
            '-c:v', 'h264_nvenc',
            '-cq:v', '25',
            '-preset', 'p4',
            '-an', '-y', test_output
        ], capture_output=True, timeout=30)
        if result.returncode != 0:
            lines = result.stderr.decode('utf-8', errors='replace').strip().splitlines()
            error = lines[-1] if lines else "no error output"
            return False, f"NVENC encode failed: {error}"
        if not os.path.exists(test_output) or os.path.getsize(test_output) == 0:
            return False, "NVENC encode produced no output"
        return True, "NVENC encoding working"
    except subprocess.TimeoutExpired:
        return False, "NVENC encode test timed out"
    except Exception as e:
        return False, f"NVENC encode test error: {e}"
    finally:
        if os.path.exists(test_output):
            os.remove(test_output)

def check_temp_directory():
    """Verify temp directory can be created"""
    try:
        # Try to write a test file
        test_file = ffmpeg_utils.tmp_path("health_check_test")
        with open(test_file, 'w') as f:
            f.write("test")
        os.remove(test_file)
        return True, "Temp directory writable"
    except Exception as e:
        return False, f"Cannot write to temp directory: {e}"

def check_image_support():
    """Image phash and thumbnails need numpy, scipy and Pillow (the image work runs in Python)."""
    try:
        import numpy
        import scipy
        import PIL
        return True, f"numpy {numpy.__version__}, scipy {scipy.__version__}, Pillow {PIL.__version__}"
    except ImportError as e:
        return False, f"Missing dependency: {e} — run: pip install numpy scipy Pillow"

def check_image_phash_backend():
    """image_phash_backend: "go" needs a helper that runs; "auto" reports which one it picked."""
    backend = str(config.image_phash_backend or "auto").strip().lower()
    if backend == "python":
        return True, "Python (numpy/Pillow)"
    if backend == "auto":
        from helpers.image_processor import go_helper_version
        if config.image_fast_decode:
            return True, "auto: Python (image_fast_decode is on)"
        version, reason = go_helper_version()
        if version:
            return True, f"auto: Go helper, {version}"
        return True, f"auto: Python (Go helper not usable: {reason})"
    if backend != "go":
        return False, f'image_phash_backend must be "auto", "go" or "python", not {config.image_phash_backend!r}'
    binary = os.path.abspath(config.image_phash_go_binary)
    if not os.path.exists(binary):
        return False, (f"Go helper not found: {binary} — build it with tools/imagephash/build.sh "
                       f"(see README), or set image_phash_backend = \"python\"")
    try:
        done = subprocess.run([binary, "-version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"Go helper does not run: {binary}: {e}"
    if done.returncode != 0 or not done.stdout.startswith("imagephash "):
        return False, f"Go helper does not run: {binary}: {(done.stderr or done.stdout).strip()[:200]}"
    note = " (image_fast_decode is ignored with it)" if config.image_fast_decode else ""
    return True, done.stdout.strip() + note

def run_health_check(vaapi_device=None, media=None):
    """Run all health checks and return results. `media`: see check_output_paths."""
    checks = [
        ("Stash API Connection", check_stash_connection),
        ("Stash Tags", check_stash_tags),
        ("PHash Backend", check_phash_backend),
        ("FFmpeg/FFprobe", check_ffmpeg_available),
        ("Output Paths", lambda: check_output_paths(media)),
        ("Temp Directory", check_temp_directory),
    ]
    if config.generate_image_phash or config.generate_image_thumbnails:
        checks.append(("Image Support", check_image_support))
    if config.generate_image_phash:
        checks.append(("Image PHash Backend", check_image_phash_backend))

    if vaapi_device:
        checks.append(("VAAPI Device", lambda: check_vaapi_device(vaapi_device)))
        checks.append(("VAAPI Encoding", lambda: check_vaapi_encoding(vaapi_device)))
    elif config.nvenc:
        checks.append(("NVENC Encoding", check_nvenc_encoding))

    results = []
    all_passed = True

    print("\n🏥 Running Health Checks...")
    print("=" * 60)

    for check_name, check_func in checks:
        try:
            passed, message = check_func()
            status = "✅" if passed else "❌"
            print(f"{status} {check_name}: {message}")
            results.append((check_name, passed, message))
            if not passed:
                all_passed = False
        except Exception as e:
            print(f"❌ {check_name}: Unexpected error - {e}")
            results.append((check_name, False, str(e)))
            all_passed = False

    print("=" * 60)

    if all_passed:
        print("✅ All health checks passed!\n")
    else:
        print("❌ Some health checks failed. Please resolve issues before processing.\n")

    return all_passed, results
