# helpers/config_defaults.py
#
# Fills in settings that an older config.py does not define, so a node whose
# config.py predates a release keeps working after an update. Values here match
# config.py.example, except ffmpeg/ffprobe (taken from PATH) and translations
# (none), whose example values are only placeholders. Machine-specific settings (Stash host, tag ids, output
# paths) have no sensible default and are reported by missing_required().

import os
import platform

import config

_WINDOWS = platform.system() == "Windows"

DEFAULTS = {
    "windows": _WINDOWS,
    "stash_scheme": "http",
    "stash_port": 9999,
    "stash_api_key": None,
    "media_error_tag": None,      # sprite/preview failures; None = use hashing_error_tag
    "stale_claim_hours": 6,       # release in-process claims older than this at startup (0 = never)
    "sprite_fast_seek": False,    # sprites from keyframes only (faster, tiles up to one GOP late)
    "phash_backend": "binary",
    "binary": r".\bin\videohashes-windows.exe" if _WINDOWS else "./bin/videohashes-linux",
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
    "excluded_paths": [],
    "translations": (),
    "per_page": 25,
    "max_workers": 4,
    "max_ffmpeg_procs": 0,
    "low_memory_mb": None,
    "batch_sleep": 5,
    "dry_run": False,
    "once": False,
    "verbose": False,
    "debug": False,
    "filemask": None,
    "path_filter": None,
    "vaapi": True,
    "nvenc": False,
    "cuda_decode": None,
    "cuda_device": None,
    "phash_gpu_scale": False,
    "hw_decode": True,
    "hw_priority": "vaapi",
    "vaapi_override": None,
    "generate_sprite": True,
    "generate_preview": True,
    "preview_audio": False,
    "preview_clips": 15,
    "preview_clip_length": 1,
    "preview_skip_seconds": 15,
    "generate_markers": False,
    "marker_batch_size": 50,
    "error_log_path": "error_log.txt",
    "error_log_max_mb": 10,
    "marker_preview_enabled": True,
    "marker_thumbnail_enabled": True,
    "marker_screenshot_enabled": True,
    "marker_preview_duration": 20,
    "marker_thumbnail_duration": 5,
    "marker_thumbnail_fps": 12,
    "generate_image_phash": False,       # image phashes (Stash: Generate → Image phashes)
    "generate_image_thumbnails": False,  # 640 px image thumbnails (Stash: Generate → Image thumbnails)
    "image_order": "alternate",          # normal runs: "alternate" or "after" (images once no scenes are left)
    "image_paths": [],                   # only images under these Stash path prefixes ([] = all)
    "image_discovery": "auto",           # "auto" (Stash SQL lists images with no phash; else a full scan) or "scan"
    "image_batch_size": 20,              # galleries (or loose-image folders) per image batch
    "image_workers": None,               # image worker processes; None = CPU cores - 1, limited by memory
    "image_fast_decode": False,          # JPEG phash from a 1/8-size decode: much faster, ~10% differ by 2-4 bits
    "image_phash_backend": "auto",       # "auto" (Go helper if it runs here), "go" or "python"
    "image_phash_go_binary": r".\bin\imagephash-windows.exe" if _WINDOWS else "./bin/imagephash-linux",
    "image_thumbnail_stage": False,      # write thumbnails locally, move them to the share in folder order
    "image_thumbnail_stage_path": None,  # the local stage folder; None = thumbnail-stage/ in the project folder
    "image_thumbnail_stage_gb": 20,      # move when this much is staged...
    "image_thumbnail_stage_minutes": 60, # ...or when the oldest staged gallery is this old
    "image_thumbnail_move_threads": 8,   # folders moved at the same time
    "image_thumbnail_todo": True,        # thumbnail-only runs take their work from the to-do list when there is one
    "image_thumbnail_todo_path": None,   # the to-do list; None = thumbnail-todo/ beside image_thumbnail_path
    "image_thumbnail_sweep_threads": 16, # --find-missing-thumbnails: folders listed at the same time
    "image_timings": False,              # add average ms per image for each step to each gallery's log line
    "image_thumbnail_min_free_gb": 20,   # stop thumbnails for the run below this much free space (0 = no check)
}

REQUIRED = (
    "stash_host",
    "hashing_tag", "hashing_error_tag", "cover_error_tag",
    "sprite_path", "preview_path",
)


def apply_defaults():
    """Set every missing optional setting on the config module. Returns the names filled in."""
    filled = []
    for name, value in DEFAULTS.items():
        if not hasattr(config, name):
            setattr(config, name, value)
            filled.append(name)
    # Stash keeps marker media next to the previews: <generated>/markers beside
    # <generated>/screenshots, so the generated root is the preview path's parent.
    if not hasattr(config, "marker_path") and hasattr(config, "preview_path"):
        config.marker_path = os.path.dirname(os.path.normpath(config.preview_path))
        filled.append("marker_path")
    # Image thumbnails live in <generated>/thumbnails, beside screenshots/
    if not hasattr(config, "image_thumbnail_path") and hasattr(config, "preview_path"):
        config.image_thumbnail_path = os.path.join(os.path.dirname(os.path.normpath(config.preview_path)), "thumbnails")
        filled.append("image_thumbnail_path")
    return filled


def missing_required():
    """Names of machine-specific settings config.py does not define."""
    return [name for name in REQUIRED if not hasattr(config, name)]


FILLED = apply_defaults()
