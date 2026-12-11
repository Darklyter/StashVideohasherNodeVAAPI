# phash_videohasher_main.py

import argparse
import os
import random
import signal
import sys
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from datetime import datetime
from itertools import islice

import config
from helpers import ffmpeg_utils
from helpers.ffmpeg_utils import shutdown_event, ShutdownRequested
from helpers.scene_discovery import discover_scenes
from helpers.scene_processor import process_scene
from helpers.stash_utils import (
    stash,
    get_total_scene_count, get_error_scenes, clear_error_tags, get_hashing_scenes,
    clear_hashing_tags, reset_terminal, log_scene_failure, log_marker_failure, tag_scene_error,
    media_error_tag, check_tags, claim_for_work, release_work, release_stale_claims, stale_claims
)
from helpers.health_check import run_health_check
from helpers.statistics import batch_stats, image_stats, combined_exit_code

_signal_count = 0


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def apply_cli_args(args):
    """Apply CLI flags on top of config.py. A flag only overrides config when it was actually passed."""
    if args.windows:
        print("⚠️ --windows is deprecated and ignored: the platform is detected automatically.")
    if args.generate_sprite:
        config.generate_sprite = True
    if args.generate_preview:
        config.generate_preview = True
    for name in ("dry_run", "verbose", "once", "debug", "generate_markers"):
        value = getattr(args, name)
        if value is not None:
            setattr(config, name, value)
    for flag, value, target in (("--batch-size", args.batch_size, "per_page"),
                                ("--max-workers", args.max_workers, "max_workers"),
                                ("--marker-batch-size", args.marker_batch_size, "marker_batch_size")):
        if value is not None:
            if value < 1:
                print(f"❌ {flag} must be at least 1 (got {value})")
                sys.exit(1)
            setattr(config, target, value)
    for flag, value in (("--sprite-batch-size", args.sprite_batch_size),
                        ("--preview-batch-size", args.preview_batch_size)):
        if value is not None and value < 1:
            print(f"❌ {flag} must be at least 1 (got {value})")
            sys.exit(1)
    if args.batch_sleep is not None:
        config.batch_sleep = max(0, args.batch_sleep)
    if args.generate_image_phash is not None:
        config.generate_image_phash = args.generate_image_phash
    if args.generate_image_thumbnails is not None:
        config.generate_image_thumbnails = args.generate_image_thumbnails
    if args.image_order:
        config.image_order = args.image_order
    if args.image_timings:
        config.image_timings = True
    if args.image_thumbnail_stage is not None:
        config.image_thumbnail_stage = args.image_thumbnail_stage
    for flag, value, target in (("--image-batch-size", args.image_batch_size, "image_batch_size"),
                                ("--image-workers", args.image_workers, "image_workers"),
                                ("--image-thumbnail-stage-gb", args.image_thumbnail_stage_gb, "image_thumbnail_stage_gb"),
                                ("--image-thumbnail-stage-minutes", args.image_thumbnail_stage_minutes,
                                 "image_thumbnail_stage_minutes")):
        if value is not None:
            if value < 1:
                print(f"❌ {flag} must be at least 1 (got {value})")
                sys.exit(1)
            setattr(config, target, value)
    if args.filemask:
        config.filemask = args.filemask
    if args.path_filter:
        config.path_filter = args.path_filter
    if args.nvenc:
        config.nvenc = True
    if args.hw_priority:
        config.hw_priority = args.hw_priority
    # VAAPI CLI overrides (take precedence over config.vaapi)
    if args.vaapi:
        config.vaapi_override = True
    elif args.novaapi:
        config.vaapi_override = False

    # Handle marker media type overrides
    if args.marker_preview_only:
        config.marker_preview_enabled = True
        config.marker_thumbnail_enabled = False
        config.marker_screenshot_enabled = False
    elif args.marker_thumbnail_only:
        config.marker_preview_enabled = False
        config.marker_thumbnail_enabled = True
        config.marker_screenshot_enabled = False
    elif args.marker_screenshot_only:
        config.marker_preview_enabled = False
        config.marker_thumbnail_enabled = False
        config.marker_screenshot_enabled = True


def signal_handler(signum, frame):
    """First signal: stop running jobs and exit cleanly. Second signal: force quit."""
    global _signal_count
    _signal_count += 1
    signal_name = "SIGTERM" if signum == signal.SIGTERM else "SIGINT"
    if _signal_count == 1:
        print(f"\n🛑 Received {signal_name}. Stopping running jobs and exiting... (press Ctrl+C again to force quit)")
        ffmpeg_utils.request_shutdown()
    else:
        print("\n🛑 Forced exit. Scenes left tagged as in-process are released automatically by the next run "
              "once older than stale_claim_hours (or now with --clear-hashing-tags).")
        ffmpeg_utils.kill_all()
        reset_terminal()
        os._exit(130)


def _claim_or_skip(scene_id):
    """Claim a scene for standalone work; False when another node is working on it."""
    try:
        if claim_for_work(scene_id):
            return True
        print(f"[{_now()}] ⏭️ Scene {scene_id} is already being processed by another node. Skipping.")
    except Exception as e:
        print(f"[{_now()}] ⚠️ Could not claim scene {scene_id}: {e}. Skipping it for now.")
    return False


def process_sprite(scene_data, index, total, vaapi_supported, vaapi_device):
    """Process a single sprite for standalone mode."""
    import time
    from helpers.video_sprite_generator import VideoSpriteGenerator

    start_time = time.time()
    scene_id = scene_data['scene_id']
    oshash = scene_data['oshash']
    scene_title = scene_data['scene_title']

    print(f"[{_now()}] 🖼️ Sprite #{index} of {total}: Scene {scene_id} — {scene_title}")

    sprite_file = os.path.join(config.sprite_path, f"{oshash}_sprite.jpg")
    vtt_file = os.path.join(config.sprite_path, f"{oshash}_thumbs.vtt")

    if config.dry_run:
        print(f"[DRY RUN] Would generate sprite for scene {scene_id} → {sprite_file}")
        return {'success': True, 'elapsed_time': 0, 'scene_id': scene_id}

    # Another node may have made it since the scan, or be making it now
    if os.path.exists(sprite_file) and os.path.exists(vtt_file):
        return {'skipped': True, 'scene_id': scene_id}
    if not _claim_or_skip(scene_id):
        return {'skipped': True, 'scene_id': scene_id}

    try:
        VideoSpriteGenerator(
            scene_data['video_path'], sprite_file, vtt_file, oshash,
            config.ffmpeg, config.ffprobe,
            use_vaapi=vaapi_supported, vaapi_device=vaapi_device
        ).generate_sprite()
        return {'success': True, 'elapsed_time': time.time() - start_time, 'scene_id': scene_id}

    except Exception as e:
        log_scene_failure(scene_id, scene_title, "sprite generation", e)
        tag_scene_error(scene_id, media_error_tag(), f"sprite generation: {e}")
        return {'success': False, 'elapsed_time': time.time() - start_time, 'scene_id': scene_id}
    finally:
        release_work(scene_id)


def process_preview(scene_data, index, total, vaapi_supported, vaapi_device):
    """Process a single preview for standalone mode."""
    import time
    from helpers.preview_video_generator import PreviewVideoGenerator

    start_time = time.time()
    scene_id = scene_data['scene_id']
    oshash = scene_data['oshash']
    scene_title = scene_data['scene_title']

    print(f"[{_now()}] 🎞️ Preview #{index} of {total}: Scene {scene_id} — {scene_title}")

    preview_file = os.path.join(config.preview_path, f"{oshash}.mp4")

    if config.dry_run:
        print(f"[DRY RUN] Would generate preview for scene {scene_id} → {preview_file}")
        return {'success': True, 'elapsed_time': 0, 'scene_id': scene_id}

    if os.path.exists(preview_file):
        return {'skipped': True, 'scene_id': scene_id}
    if not _claim_or_skip(scene_id):
        return {'skipped': True, 'scene_id': scene_id}

    try:
        PreviewVideoGenerator(
            scene_data['video_path'], preview_file, oshash,
            ffmpeg=config.ffmpeg, ffprobe=config.ffprobe,
            preview_clips=config.preview_clips,
            clip_length=config.preview_clip_length,
            skip_seconds=config.preview_skip_seconds,
            include_audio=config.preview_audio,
            scene_id=scene_id, scene_name=scene_title,
            use_vaapi=vaapi_supported, vaapi_device=vaapi_device
        ).generate_preview()
        return {'success': True, 'elapsed_time': time.time() - start_time, 'scene_id': scene_id}

    except Exception as e:
        log_scene_failure(scene_id, scene_title, "preview generation", e)
        tag_scene_error(scene_id, media_error_tag(), f"preview generation: {e}")
        return {'success': False, 'elapsed_time': time.time() - start_time, 'scene_id': scene_id}
    finally:
        release_work(scene_id)


def process_marker(marker_data, index, total, vaapi_supported, vaapi_device):
    """Process a single marker for standalone mode."""
    import time
    from helpers.marker_generator import MarkerGenerator

    start_time = time.time()
    marker_id = marker_data['marker_id']
    marker_title = marker_data['marker_title']
    scene_id = marker_data['scene_id']
    scene_title = marker_data.get('scene_title', f"Scene {scene_id}")

    print(f"[{_now()}] 🎯 Marker #{index} of {total}: ID {marker_id} — {marker_title or '(untitled)'} | Scene {scene_id} — {scene_title}")

    if config.dry_run:
        print(f"[DRY RUN] Would generate marker media for marker {marker_id}")
        return {'success': True, 'elapsed_time': 0, 'marker_id': marker_id}

    if not _claim_or_skip(scene_id):
        return {'skipped': True, 'marker_id': marker_id}

    try:
        result = MarkerGenerator(
            marker_data['video_path'], marker_data['seconds'], marker_data['oshash'],
            config.marker_path,
            ffmpeg=config.ffmpeg, ffprobe=config.ffprobe,
            preview_enabled=config.marker_preview_enabled,
            thumbnail_enabled=config.marker_thumbnail_enabled,
            screenshot_enabled=config.marker_screenshot_enabled,
            preview_duration=config.marker_preview_duration,
            thumbnail_duration=config.marker_thumbnail_duration,
            thumbnail_fps=config.marker_thumbnail_fps,
            use_vaapi=vaapi_supported,
            vaapi_device=vaapi_device
        ).generate_marker()
        elapsed = time.time() - start_time

        if result['success']:
            if config.verbose:
                files_str = ', '.join(os.path.basename(f) for f in result['files'])
                print(f"[{_now()}] ✅ Generated {files_str} in {elapsed:.2f}s")
            return {'success': True, 'elapsed_time': elapsed, 'marker_id': marker_id}
        log_marker_failure(marker_id, marker_title, "generation", result.get('error') or 'Unknown')
        return {'success': False, 'elapsed_time': elapsed, 'marker_id': marker_id}

    except Exception as e:
        log_marker_failure(marker_id, marker_title, "generation", e)
        return {'success': False, 'elapsed_time': time.time() - start_time, 'marker_id': marker_id}
    finally:
        release_work(scene_id)


def run_batch(items, worker, desc, unit, warn_after, vaapi_supported, vaapi_device):
    """
    Run `worker(item, index, total, vaapi_supported, vaapi_device)` for every item
    on the thread pool, record statistics and print the batch summary.
    Returns promptly once shutdown is requested.

    Every item's real result is recorded. Nothing here can stop a running worker,
    so there is no per-item time limit: hangs are prevented by the timeouts on
    each ffmpeg command and each Stash request. `warn_after` (seconds) only
    prints a notice for an item that is still running.
    """
    batch_stats.start_batch(len(items))
    executor = ThreadPoolExecutor(max_workers=config.max_workers)
    try:
        futures = [executor.submit(worker, item, idx, len(items), vaapi_supported, vaapi_device)
                   for idx, item in enumerate(items, start=1)]

        if config.verbose:
            from tqdm import tqdm
            print()  # Blank line before progress bar
            iterator = tqdm(futures, desc=desc, unit=unit, total=len(futures),
                            leave=True, dynamic_ncols=True, position=0)
        else:
            iterator = futures

        for idx, future in enumerate(iterator, start=1):
            waited, warned = 0.0, False
            while not future.done() and not shutdown_event.is_set():
                wait_futures([future], timeout=0.5)
                waited += 0.5
                if not warned and waited >= warn_after:
                    print(f"⏳ {unit.capitalize()} #{idx} still running after {int(waited) // 60} min {int(waited) % 60} s...")
                    warned = True
            if shutdown_event.is_set():
                break
            try:
                result = future.result()
            except ShutdownRequested:
                break
            except Exception as e:
                print(f"⚠️ Worker thread error: {e}")
                batch_stats.record_failure()
                continue
            if result and result.get('success'):
                batch_stats.record_success(result.get('elapsed_time'))
            elif result and (result.get('interrupted') or result.get('skipped')):
                pass  # neither a success nor a failure
            else:
                batch_stats.record_failure()

        if shutdown_event.is_set():
            print("🛑 Shutdown requested. Cancelling remaining work...")
        print(batch_stats.get_summary())
    finally:
        # In-flight workers stop within moments of shutdown (their child processes
        # are terminated); wait for them so claims are released and temp files removed.
        executor.shutdown(wait=True, cancel_futures=shutdown_event.is_set())


def sleep_between_batches():
    """Returns True when shutdown was requested during the wait."""
    if config.batch_sleep > 0:
        print(f"⏳ Waiting {config.batch_sleep}s before next batch... Press Ctrl+C to cancel.")
        return shutdown_event.wait(timeout=config.batch_sleep)
    return shutdown_event.is_set()


def run_standalone(args, vaapi_supported, vaapi_device):
    """
    Standalone generation modes. The library is scanned once per run; each batch
    takes the next items from that scan, so nothing is rediscovered (and a
    permanently failing item cannot loop forever).
    """
    sources = []

    if args.standalone_sprites:
        from helpers.sprite_discovery import iter_missing_sprites
        print("🖼️ Discovering scenes missing sprites...")
        sources.append(dict(scan=iter_missing_sprites, size=25 if args.sprite_batch_size is None else args.sprite_batch_size,
                            worker=process_sprite, desc="🖼️ Generating Sprites", unit="sprite",
                            timeout=600, what="scenes needing sprites", done="✅ All scenes have sprites"))

    if args.standalone_previews:
        from helpers.preview_discovery import iter_missing_previews
        print("🎞️ Discovering scenes missing previews...")
        sources.append(dict(scan=iter_missing_previews, size=25 if args.preview_batch_size is None else args.preview_batch_size,
                            worker=process_preview, desc="🎞️ Generating Previews", unit="preview",
                            timeout=600, what="scenes needing previews", done="✅ All scenes have previews"))

    if args.standalone_markers:
        from helpers.marker_discovery import discover_missing_markers

        def scan_markers():
            print("🎯 Discovering scenes with markers needing media generation...")
            by_scene = {}
            for marker in discover_missing_markers():
                by_scene.setdefault(marker['scene_id'], []).append(marker)
            # One item per scene, so every marker of a scene stays in the same batch.
            # Random scene order, so nodes started together do not collide.
            groups = list(by_scene.values())
            random.shuffle(groups)
            return iter(groups)
        sources.append(dict(scan=scan_markers, size=config.marker_batch_size, grouped=True,
                            worker=process_marker, desc="🎯 Processing Markers", unit="marker",
                            timeout=300, what="markers needing generation", done="✅ All markers have required media"))

    _release_stale_claims()
    outage = StashOutage()
    while not shutdown_event.is_set():
        ffmpeg_utils.clean_tmp()
        work_found = False

        for source in sources:
            if shutdown_event.is_set() or source.get('exhausted'):
                continue
            try:
                if source.get('items') is None:
                    source['items'] = source['scan']()
                batch = list(islice(source['items'], source['size']))
            except ShutdownRequested:
                break
            except Exception as e:
                # A scan that raised cannot continue; start it again after the wait.
                # Finished items are skipped by the scan (their files exist now).
                source['items'] = None
                work_found = True
                if not outage.failed(e, f"looking for {source['what']}"):
                    return 1 if outage.failures >= StashOutage.MAX_FAILURES else 0
                continue
            outage.succeeded()
            if source.get('grouped'):
                batch = [marker for group in batch for marker in group]
            if not batch:
                source['exhausted'] = True
                print(source['done'])
                continue
            work_found = True
            print(f"📦 Found {len(batch)} {source['what']}")
            run_batch(batch, source['worker'], source['desc'], source['unit'], source['timeout'],
                      vaapi_supported, vaapi_device)

        if shutdown_event.is_set():
            break
        if not work_found:
            print("✅ No remaining work found. Exiting.")
            break
        if config.once:
            print("✅ Finished single batch. Exiting due to --once flag.")
            break
        if sleep_between_batches():
            break
    return _finish_run()


def _finish_run():
    """Print the whole-run totals and return the exit code (1 when every item failed)."""
    for stats in (batch_stats, image_stats):
        summary = stats.run_summary()
        if summary:
            print(summary)
    return combined_exit_code(batch_stats, image_stats)


def _images_enabled():
    return bool(config.generate_image_phash or config.generate_image_thumbnails)


def _image_batch(images, outage):
    """
    One image batch for run_scenes / run_images. Returns "worked", "done" (no image
    work left), "retry" (Stash error, waited) or "stop" (shutdown or too many errors).
    """
    try:
        worked = images.run_batch()
    except ShutdownRequested:
        return "stop"
    except Exception as e:
        return "retry" if outage.failed(e if str(e) else type(e).__name__, "looking for images") else "stop"
    outage.succeeded()
    return "worked" if worked else "done"


def run_images(args):
    """--images: image phash and/or thumbnails only. Returns the process exit code."""
    from helpers.image_processor import ImageWork
    images = ImageWork()
    outage = StashOutage()
    try:
        while not shutdown_event.is_set():
            result = _image_batch(images, outage)
            if result == "stop":
                if outage.failures >= StashOutage.MAX_FAILURES:
                    return 1
                break
            if result == "retry":
                continue
            if result == "done" or shutdown_event.is_set():
                break
            if config.once:
                print("✅ Finished single batch. Exiting due to --once flag.")
                break
            if config.dry_run:
                print("✅ Dry run: finished one simulated batch. Exiting.")
                break
            if sleep_between_batches():
                break
    finally:
        images.close()
    return _finish_run()


class StashOutage:
    """
    Backoff for Stash errors between batches (Stash restarting, database locked
    for longer than the per-request retries cover). The node waits and tries
    again instead of exiting; after MAX_FAILURES in a row it gives up.
    """
    FIRST_WAIT, MAX_WAIT, MAX_FAILURES = 10, 300, 10

    def __init__(self):
        self.failures = 0

    def succeeded(self):
        self.failures = 0

    def failed(self, error, what):
        """Report the error and wait. Returns False when the caller should stop."""
        self.failures += 1
        if self.failures >= self.MAX_FAILURES:
            print(f"[{_now()}] ❌ Stash error while {what}: {error}. "
                  f"Giving up after {self.failures} failures in a row.")
            return False
        delay = min(self.FIRST_WAIT * 2 ** (self.failures - 1), self.MAX_WAIT)
        print(f"[{_now()}] ⚠️ Stash error while {what}: {error}. Retrying in {delay}s "
              f"({self.failures}/{self.MAX_FAILURES})...")
        return not shutdown_event.wait(timeout=delay)


def _tag_count(tag_id):
    count, _ = stash.find_scenes(f={"tags": {"value": [tag_id], "modifier": "INCLUDES"}},
                                 filter={"per_page": 1}, fragment="id", get_count=True)
    return count


def show_status():
    """--status: what every node sees in Stash right now. Read-only."""
    from helpers.stash_utils import error_tags
    print(f"📊 Status from Stash at {config.stash_host}:{config.stash_port}")
    print(f"  ⏳ Scenes waiting for a phash: {get_total_scene_count()}")
    claims = stale_claims(0)
    if claims:
        stale = [age for _, age in claims if config.stale_claim_hours and age >= config.stale_claim_hours]
        print(f"  🔒 In process now: {len(claims)} (oldest {max(age for _, age in claims):.1f}h"
              + (f", {len(stale)} older than {config.stale_claim_hours}h will be released by the next run)" if stale else ")"))
    else:
        print("  🔒 In process now: 0")
    names = {config.hashing_error_tag: "phash errors", config.cover_error_tag: "cover errors"}
    for tag in error_tags():
        print(f"  ❌ {names.get(tag, 'media errors')} (tag {tag}): {_tag_count(tag)}")
    if _images_enabled():
        from helpers.stash_utils import stale_gallery_claims, count_images_with_tag
        galleries = stale_gallery_claims(0)
        print(f"  🖼️ Galleries in process now: {len(galleries)}"
              + (f" (oldest {max(age for _, age in galleries):.1f}h)" if galleries else ""))
        image_names = {config.hashing_error_tag: "image phash errors"}
        for tag in dict.fromkeys((config.hashing_error_tag, media_error_tag())):
            print(f"  ❌ {image_names.get(tag, 'image thumbnail errors')} (tag {tag}): {count_images_with_tag(tag)}")
        print("  ℹ️ Stash cannot count images without a phash; runs report what they did.")
    return 0


def _stash_command(command):
    """Run a utility command that talks to Stash; a Stash error gives a message and exit 1, not a traceback."""
    try:
        return command()
    except Exception as e:
        print(f"❌ Stash request failed ({config.stash_host}:{config.stash_port}): {e}")
        return 1


def _find_missing_thumbnails_command():
    from helpers import thumb_todo
    from helpers.image_processor import stage_path
    thumb_root = getattr(config, "image_thumbnail_path", None)
    if not thumb_root or not os.path.isdir(thumb_root):
        print(f"❌ --find-missing-thumbnails: the thumbnail folder {thumb_root} is not there")
        return 1
    try:
        thumb_todo.sweep(thumb_root, stage_path(), threads=config.image_thumbnail_sweep_threads)
    except ShutdownRequested:
        print("🛑 Stopped. Run --find-missing-thumbnails again to go on where it stopped.")
        return 130
    return 0


def _clear_error_tags_command():
    print("🏷️  Fetching scenes with error tags...")
    error_scenes = get_error_scenes()
    if not error_scenes:
        print("✅ No scenes with error tags found.")
    else:
        scene_ids = [s['id'] for s in error_scenes]
        print(f"🏷️  Clearing error tags from {len(scene_ids)} scenes...")
        clear_error_tags(scene_ids)
        print(f"✅ Cleared error tags from {len(scene_ids)} scenes.")
    if _images_enabled():
        from helpers.stash_utils import get_error_images, clear_image_error_tags
        image_ids = get_error_images()
        if image_ids:
            print(f"🏷️  Clearing error tags from {len(image_ids)} images...")
            clear_image_error_tags(image_ids)
            print(f"✅ Cleared error tags from {len(image_ids)} images.")
        else:
            print("✅ No images with error tags found.")
    return 0


def _clear_hashing_tags_command():
    print("🏷️  Fetching scenes with stuck in-process tags...")
    scene_ids = [s['id'] for s in get_hashing_scenes() or []]
    gallery_ids = []
    if _images_enabled():
        from helpers.stash_utils import get_hashing_galleries
        gallery_ids = [g['id'] for g in get_hashing_galleries()]
    if not scene_ids and not gallery_ids:
        print("✅ No scenes with stuck hashing tags found." if not _images_enabled()
              else "✅ No scenes or galleries with stuck hashing tags found.")
        return 0
    what = f"{len(scene_ids)} scene" + (f" and {len(gallery_ids)} gallery" if gallery_ids else "")
    print(f"⚠️ This releases ALL {what} in-process claims, including work other nodes "
          f"are doing right now. Claims older than {config.stale_claim_hours}h are released "
          f"automatically at the start of every run.")
    if sys.stdin.isatty() and input("Type 'yes' to continue: ").strip().lower() != "yes":
        print("Cancelled.")
        return 1
    if scene_ids:
        print(f"🏷️  Clearing hashing tag from {len(scene_ids)} scenes...")
        clear_hashing_tags(scene_ids)
        print(f"✅ Cleared hashing tag from {len(scene_ids)} scenes.")
    if gallery_ids:
        from helpers.stash_utils import clear_gallery_hashing_tags
        print(f"🏷️  Clearing hashing tag from {len(gallery_ids)} galleries...")
        clear_gallery_hashing_tags(gallery_ids)
        print(f"✅ Cleared hashing tag from {len(gallery_ids)} galleries.")
    return 0


def _release_stale_claims():
    """Release claims left by crashed nodes; a Stash error here must not stop the run."""
    try:
        release_stale_claims()
    except ShutdownRequested:
        raise
    except Exception as e:
        print(f"⚠️ Could not check for stale in-process claims: {e}")


def _normal_run_images(args):
    """The ImageWork for a normal run, or None when images are off or the run is scene-specific."""
    if not _images_enabled():
        return None
    if args.retry_errors or config.filemask:
        print("ℹ️ Image work is skipped with --retry-errors and --filemask (scenes only).")
        return None
    from helpers.image_processor import ImageWork
    return ImageWork()


def run_scenes(args, vaapi_supported, vaapi_device):
    """
    Default mode: phash + cover (+ sprite / preview / markers) for scenes missing a phash.
    With image work enabled, image batches run too (image_order): "alternate" = one
    image batch after every scene batch, "after" = image batches once no scenes are left.
    Returns the process exit code.
    """
    _release_stale_claims()
    retry_queue = None
    empty_pages = 0
    outage = StashOutage()
    image_outage = StashOutage()      # its own count: a scene batch that works must not hide image errors
    images = _normal_run_images(args)
    scenes_done = False
    scenes_left = 0                   # scenes waiting when scene work stopped
    try:
        while not shutdown_event.is_set():
            ffmpeg_utils.clean_tmp()

            if scenes_done and images and not images.exhausted and not args.retry_errors:
                # Videos added while images run are picked up before the next image batch
                try:
                    waiting = get_total_scene_count()
                except ShutdownRequested:
                    break
                except Exception:
                    waiting = None            # the image batch will report a Stash problem
                if waiting is not None and waiting > scenes_left:
                    print(f"[{_now()}] 🎬 {waiting} scene(s) waiting for a phash. Back to scenes.")
                    scenes_done = False
                    empty_pages = 0

            if not scenes_done:
                scenes = None
                try:
                    if args.retry_errors:
                        # Take one snapshot of the error scenes and work through it; scenes that
                        # fail again are re-tagged but not retried again in this run.
                        if retry_queue is None:
                            print("🔄 Fetching scenes with error tags for retry...")
                            retry_queue = list(get_error_scenes() or [])
                            if not retry_queue:
                                print("✅ No error scenes to retry. Exiting.")
                                break
                        scenes = retry_queue[:config.per_page]
                        if not scenes:
                            print("✅ Finished retrying error scenes. Exiting.")
                            break
                        # Clear error tags so they can be reprocessed. Only take the slice off
                        # the queue once that worked (clearing a tag twice is harmless).
                        clear_error_tags([s['id'] for s in scenes])
                        del retry_queue[:config.per_page]
                        total_database = len(scenes) + len(retry_queue)
                    else:
                        total_database = get_total_scene_count()
                        if total_database == 0:
                            scenes_done = True
                            scenes_left = 0
                            print("✅ No scenes to process." + (" Continuing with images." if images else " Exiting."))
                        else:
                            scenes = discover_scenes(total_database)
                except ShutdownRequested:
                    break
                except Exception as e:
                    if outage.failed(e, "choosing the next batch"):
                        continue
                    return 1 if outage.failures >= StashOutage.MAX_FAILURES else 0
                outage.succeeded()

                if not scenes_done:
                    if not scenes:
                        # Another node emptied the page between the count and the fetch, or
                        # every scene on it already failed in this run
                        empty_pages += 1
                        if empty_pages >= 5:
                            scenes_done = True
                            scenes_left = total_database
                            print("✅ No scenes to process right now." + (" Continuing with images." if images else " Exiting."))
                        else:
                            if shutdown_event.wait(timeout=2):
                                break
                            continue
                    else:
                        empty_pages = 0
                        print(f"[{_now()}] 🎯 Selected page with {len(scenes)} scenes (out of {total_database} total)")
                        run_batch(scenes, process_scene, "📦 Processing Batch", "scene", 600, vaapi_supported, vaapi_device)

            if shutdown_event.is_set():
                break
            if images and not images.exhausted and (scenes_done or config.image_order == "alternate"):
                # "retry" (a Stash error, already waited out) goes on like a batch,
                # so --once and dry runs still stop and scenes keep their turn
                if _image_batch(images, image_outage) == "stop":
                    if image_outage.failures >= StashOutage.MAX_FAILURES:
                        return 1
                    break
            if scenes_done and (images is None or images.exhausted):
                break
            if shutdown_event.is_set():
                break
            if config.once:
                print("✅ Finished single batch. Exiting due to --once flag.")
                break
            if config.dry_run:
                # Nothing was written, so the same scenes would be picked again forever
                print("✅ Dry run: finished one simulated batch. Exiting.")
                break
            if sleep_between_batches():
                break
    finally:
        if images:
            images.close()
    return _finish_run()


def main():
    # Relative paths in config.py (binary, error log) are relative to the project,
    # not to wherever the script was started from (cron, systemd, ...)
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    parser = argparse.ArgumentParser(
        description=(
            "VAAPI-accelerated Stash video processor.\n\n"
            "DEFAULT BEHAVIOR (no options): Discovers scenes missing a phash, then generates\n"
            "phash + cover image for each one. Sprite and preview generation also run if\n"
            "enabled in config.py (generate_sprite / generate_preview / generate_markers).\n"
            "Loops continuously until all scenes are processed. All generation types can\n"
            "be forced on via flags below regardless of config.\n\n"
            "Ctrl+C stops running jobs and exits cleanly; press it twice to force quit."
        ),
        epilog="""
Default run (loops until complete, runs whatever is enabled in config.py):
  python %(prog)s

One batch and exit — runs all generation types enabled in config.py (good for cron):
  python %(prog)s --once --verbose

Force all generation on regardless of config (one batch):
  python %(prog)s --generate-sprite --generate-preview --generate-markers --once --verbose

Standalone modes — generate missing media without reprocessing scenes:
  python %(prog)s --standalone-sprites --sprite-batch-size 50 --verbose
  python %(prog)s --standalone-previews --preview-batch-size 25 --verbose
  python %(prog)s --standalone-markers --marker-batch-size 100 --verbose
  python %(prog)s --standalone-sprites --standalone-previews --standalone-markers --verbose

Images — phash and/or 640 px thumbnails (generate_image_phash / generate_image_thumbnails):
  python %(prog)s --images --generate-image-phash --generate-image-thumbnails
  python %(prog)s --image-order after          # normal run: images once no scenes are left
  python %(prog)s --find-missing-thumbnails     # list the images that lack a thumbnail, then:
  python %(prog)s --images --no-generate-image-phash --generate-image-thumbnails --image-thumbnail-stage

Other useful options:
  python %(prog)s --filemask "JoonMali*" --once --verbose
  python %(prog)s --images --path-filter "Dane Jones" --once --verbose
  python %(prog)s --standalone-markers --dry-run --verbose
  python %(prog)s --vaapi --once --verbose
  python %(prog)s --novaapi --once --verbose
  python %(prog)s --health-check
  python %(prog)s --retry-errors --once --verbose
  python %(prog)s --clear-error-tags
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument("--version", action="version", version="%(prog)s 1.6.0")

    # Basic options
    basic = parser.add_argument_group('Basic Options')
    basic.add_argument("--windows", action="store_true", help=argparse.SUPPRESS)  # deprecated: platform is auto-detected
    basic.add_argument("--batch-size", type=int, help="Number of scenes per batch (default: 25)")
    basic.add_argument("--max-workers", type=int, help="Number of threads for parallel processing (default: 4)")
    basic.add_argument("--batch-sleep", type=int, help="Seconds to wait between batches (default: 5, 0 = no delay)")
    basic.add_argument("--dry-run", action="store_true", default=None, help="Simulate processing without writing changes")
    basic.add_argument("--verbose", action="store_true", default=None, help="Enable detailed output and progress bars")
    basic.add_argument("--debug", action="store_true", default=None, help="Enable debug output including step notifications and ffmpeg commands")
    basic.add_argument("--once", action="store_true", default=None, help="Run a single batch and exit (don't loop)")
    basic.add_argument("--filemask", type=str, help="Filter scenes by filename pattern (e.g., 'JoonMali*' or '*.mp4')")
    basic.add_argument("--path-filter", action="append", metavar="TEXT",
                       help="Only videos, galleries and images whose path contains TEXT (any case); repeat for several")

    # Integrated scene processing
    integrated = parser.add_argument_group('Integrated Scene Processing', 'Enable media generation during scene processing')
    integrated.add_argument("--generate-sprite", action="store_true", help="Generate sprite sheets during scene processing")
    integrated.add_argument("--generate-preview", action="store_true", help="Generate preview videos during scene processing")
    integrated.add_argument("--generate-markers", action="store_true", default=None, help="Generate marker media (MP4/WebP/JPG) during scene processing")

    # Standalone generation modes
    standalone = parser.add_argument_group('Standalone Generation Modes', 'Generate media without full scene processing')
    standalone.add_argument("--standalone-sprites", action="store_true", help="Generate sprites only (batch process missing sprites)")
    standalone.add_argument("--sprite-batch-size", type=int, help="Batch size for standalone sprite generation (default: 25)")
    standalone.add_argument("--standalone-previews", action="store_true", help="Generate previews only (batch process missing previews)")
    standalone.add_argument("--preview-batch-size", type=int, help="Batch size for standalone preview generation (default: 25)")
    standalone.add_argument("--standalone-markers", action="store_true", help="Generate markers only (batch process missing marker media)")
    standalone.add_argument("--marker-batch-size", type=int, help="Number of scenes to process per batch in standalone marker mode — all eligible markers for each scene are included (default: 50)")

    # Images
    image_opts = parser.add_argument_group('Images', 'Image phash and thumbnails (normal runs include them when enabled)')
    image_opts.add_argument("--images", action="store_true", help="Process images only (no scenes): phash and/or thumbnails as enabled")
    image_opts.add_argument("--generate-image-phash", action=argparse.BooleanOptionalAction, default=None,
                            help="Generate image phashes, or not with --no-... (overrides config.generate_image_phash)")
    image_opts.add_argument("--find-missing-thumbnails", action="store_true",
                            help="Make the thumbnail to-do list: which images lack a thumbnail, one listing per "
                                 "thumbnail folder. Thumbnail-only runs (--no-generate-image-phash) then work from it")
    image_opts.add_argument("--generate-image-thumbnails", action=argparse.BooleanOptionalAction, default=None,
                            help="Generate 640 px image thumbnails, or not with --no-... (overrides config.generate_image_thumbnails)")
    image_opts.add_argument("--image-order", choices=["alternate", "after"], help="Normal runs: an image batch after every scene batch (alternate), or images once no scenes are left (after)")
    image_opts.add_argument("--image-batch-size", type=int, help="Galleries per image batch (default: 20)")
    image_opts.add_argument("--image-workers", type=int, help="Image worker processes (default: CPU cores - 1, limited by memory)")
    image_opts.add_argument("--image-thumbnail-stage", action=argparse.BooleanOptionalAction, default=None,
                            help="Write thumbnails to a local stage and move them to the share in folder order")
    image_opts.add_argument("--image-thumbnail-stage-gb", type=int, help="Move staged thumbnails at this many GB (default: 20)")
    image_opts.add_argument("--image-thumbnail-stage-minutes", type=int,
                            help="...or when the oldest staged gallery is this many minutes old (default: 60)")
    image_opts.add_argument("--image-timings", action="store_true",
                            help="Show each gallery's average ms per image for reading, phash, thumbnail and writing")

    # Marker options
    markers = parser.add_argument_group('Marker Generation Options')
    markers.add_argument("--marker-preview-only", action="store_true", help="Generate only MP4 previews for markers (marker_preview_duration, default 20s)")
    markers.add_argument("--marker-thumbnail-only", action="store_true", help="Generate only WebP thumbnails for markers (marker_thumbnail_duration, default 5s)")
    markers.add_argument("--marker-screenshot-only", action="store_true", help="Generate only JPG screenshots for markers (single frames)")

    # Hardware acceleration
    hardware = parser.add_argument_group('Hardware Acceleration')
    hardware.add_argument("--vaapi", action="store_true", help="Force VAAPI hardware acceleration on (overrides config.vaapi)")
    hardware.add_argument("--novaapi", action="store_true", help="Force VAAPI off (overrides config.vaapi)")
    hardware.add_argument("--nvenc", action="store_true", help="Enable NVIDIA NVENC hardware encoder (overrides config.nvenc)")
    hardware.add_argument("--hw-priority", choices=["vaapi", "nvenc"], help="Which encoder takes precedence when both are available (overrides config.hw_priority)")

    # Utilities
    utilities = parser.add_argument_group('Utilities')
    utilities.add_argument("--health-check", action="store_true", help="Run system health checks and exit")
    utilities.add_argument("--retry-errors", action="store_true", help="Process scenes with error tags (retry failed scenes)")
    utilities.add_argument("--clear-error-tags", action="store_true", help="Clear error tags from all scenes and exit")
    utilities.add_argument("--clear-hashing-tags", action="store_true", help="Clear ALL in-process tags, including live claims of other nodes, and exit (claims older than stale_claim_hours are released automatically)")
    utilities.add_argument("--status", action="store_true", help="Show the cluster-wide backlog, in-process claims and error counts from Stash, and exit")

    args = parser.parse_args()
    apply_cli_args(args)

    # Register signal handlers for graceful shutdown
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    try:
        exit_code = _run(args)
    finally:
        ffmpeg_utils.clean_tmp(final=True)
        reset_terminal()
    if shutdown_event.is_set():
        print("🛑 Stopped.")
        exit_code = 130
    sys.exit(exit_code)


def _run(args):
    from helpers.vaapi_utils import vaapi_available
    from helpers import config_defaults

    missing = config_defaults.missing_required()
    if missing:
        print(f"❌ config.py is missing required settings: {', '.join(missing)} (see config.py.example)")
        return 1
    if config_defaults.FILLED and (config.verbose or config.debug):
        print(f"ℹ️ config.py does not set: {', '.join(config_defaults.FILLED)} — using defaults (see config.py.example)")

    # Hardware encoder resolution (evaluated once at startup)
    from helpers.vaapi_utils import vaapi_available

    # Step 1: Auto-detect VAAPI
    vaapi_supported, vaapi_device = vaapi_available() if not config.windows else (False, None)

    # Step 2: Apply CLI overrides — highest precedence
    vaapi_override = getattr(config, 'vaapi_override', None)
    if vaapi_override is True:
        vaapi_supported = True
        if config.verbose:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 VAAPI forced ON via --vaapi.")
    elif vaapi_override is False:
        vaapi_supported = False
        vaapi_device = None
        if config.verbose:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 VAAPI forced OFF via --novaapi.")
    elif not config.vaapi:
        # VAAPI disabled in config, no CLI override present
        vaapi_supported = False
        vaapi_device = None
        if config.verbose:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 VAAPI disabled in config.")
    elif config.verbose:
        if vaapi_supported:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 VAAPI detected on {vaapi_device}.")
        else:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 VAAPI not available.")

    # Default device path if VAAPI was forced on but detection returned no device
    if vaapi_supported and vaapi_device is None:
        vaapi_device = '/dev/dri/renderD128'

    # Auto-detected VAAPI must actually encode; otherwise use software (or NVENC)
    # instead of failing the health check and aborting every run. VAAPI forced
    # with --vaapi is left to the health check, which reports the failure.
    if vaapi_supported and vaapi_override is not True and not config.windows:
        from helpers.health_check import check_vaapi_encoding
        ok, message = check_vaapi_encoding(vaapi_device)
        if not ok:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ⚠️ VAAPI on {vaapi_device} cannot encode "
                  f"({message}); continuing without VAAPI.")
            vaapi_supported = False
            vaapi_device = None

    # Step 3: Apply hw_priority when both VAAPI and NVENC are configured
    if vaapi_supported and config.nvenc and config.hw_priority == "nvenc":
        vaapi_supported = False
        vaapi_device = None
        if config.verbose:
            print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 NVENC takes priority over VAAPI (hw_priority=nvenc).")

    # Step 4: NVIDIA decode for sprite frames and the internal phash backend
    cuda_enabled, cuda_message = ffmpeg_utils.resolve_cuda_decode(vaapi_supported)
    cuda_wanted = config.cuda_decode if config.cuda_decode is not None else config.nvenc
    if cuda_wanted and not cuda_enabled and not vaapi_supported:
        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] ⚠️ {cuda_message} — frame extraction will use the CPU.")
    elif config.verbose and cuda_enabled:
        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🚀 CUDA decode enabled for frame extraction.")

    # Report final encoder selection
    if config.verbose:
        if vaapi_supported:
            encoder = f"VAAPI ({vaapi_device})"
        elif config.nvenc:
            encoder = "NVENC"
        else:
            encoder = "software (libx264)"
        print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 🎬 Hardware encoder: {encoder}")

    # Handle special CLI commands
    if args.health_check:
        passed, results = run_health_check(vaapi_device if vaapi_supported else None)
        return 0 if passed else 1

    if args.clear_error_tags:
        return _stash_command(_clear_error_tags_command)

    if args.status:
        return _stash_command(show_status)

    if args.clear_hashing_tags:
        return _stash_command(_clear_hashing_tags_command)

    if args.find_missing_thumbnails:
        return _stash_command(_find_missing_thumbnails_command)

    # A dry run skips the health check, but wrong tag ids would still make every
    # claim fail, so check them in any case
    if config.dry_run:
        try:
            problems = check_tags()
        except Exception as e:
            problems = [f"could not check tags: {e}"]
        if problems:
            for problem in problems:
                print(f"❌ {problem}")
            return 1

    standalone = args.standalone_sprites or args.standalone_previews or args.standalone_markers
    if args.images:
        if standalone:
            print("❌ --images cannot be combined with the --standalone-* modes; run them separately.")
            return 1
        if not _images_enabled():
            print("❌ --images: no image work is enabled. Set generate_image_phash / generate_image_thumbnails "
                  "in config.py or pass --generate-image-phash / --generate-image-thumbnails.")
            return 1

    # Run health checks before processing (unless disabled), including the
    # output folders of the media this run writes
    if not config.dry_run:
        if standalone:
            media = {name for name, on in (("sprite", args.standalone_sprites),
                                           ("preview", args.standalone_previews),
                                           ("marker", args.standalone_markers)) if on}
        elif args.images:
            media = {"image_thumbnail"} if config.generate_image_thumbnails else set()
        else:
            media = None    # what the generate_* settings enable
        passed, results = run_health_check(vaapi_device if vaapi_supported else None, media=media)
        if not passed:
            print("❌ Health checks failed. Aborting. Use --health-check to diagnose.")
            return 1

    if standalone:
        return run_standalone(args, vaapi_supported, vaapi_device)
    if args.images:
        return run_images(args)
    return run_scenes(args, vaapi_supported, vaapi_device)


if __name__ == '__main__':
    main()
