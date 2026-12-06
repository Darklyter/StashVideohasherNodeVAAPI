import glob
import re
import subprocess

# A device must be able to ENCODE H.264 (full or low-power entrypoint): previews,
# markers and the health check all encode. Decode-only drivers (e.g. Mesa builds
# without H.264 encode, nvidia-vaapi-driver) are skipped, so a second GPU that
# can encode is still found.
_H264_ENCODE = re.compile(r"VAProfileH264\w*\s*:\s*VAEntrypointEncSlice")


def vaapi_available():
    """Return (True, device) for the first VAAPI device that can encode H.264, else (False, None)."""
    # Render nodes first (renderD128, renderD129, ... — one per GPU), then legacy card nodes
    device_paths = sorted(glob.glob("/dev/dri/renderD*")) + sorted(glob.glob("/dev/dri/card*"))
    for device in device_paths:
        try:
            result = subprocess.run(
                ["vainfo", "--display", "drm", "--device", device],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=5
            )
            output = result.stdout.decode("utf-8", errors="replace")
            if "VA-API version" in output and _H264_ENCODE.search(output):
                return True, device
        except Exception:
            continue
    return False, None
