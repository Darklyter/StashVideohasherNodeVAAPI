# scene_processor.py

import os
import json
import base64
import shutil
import time
from datetime import datetime

import requests

import config
from helpers import ffmpeg_utils
from helpers.paths import translate_path, is_excluded
from helpers.video_sprite_generator import VideoSpriteGenerator
from helpers.preview_video_generator import PreviewVideoGenerator
from helpers.stash_utils import (
    claim_scene, release_scene, tag_scene_error, is_scene_claimed,
    update_phash, update_cover, log_scene_failure, mark_failed_this_run,
    mark_done_this_run, media_error_tag
)


def _has_phash(file):
    return any((fp.get('type') or '').lower() == 'phash' for fp in file.get('fingerprints') or [])


def _files_needing_phash(scene):
    """The scene's files without a phash, primary file first."""
    return [f for f in scene.get('files') or [] if not _has_phash(f)]


def _compute_phash(path, vaapi_supported, vaapi_device):
    if config.phash_backend == "binary":
        proc = ffmpeg_utils.run([config.binary, '-json', path], timeout=300)
        return phash_from_binary_output(proc.stdout)
    # Imported here: the internal backend needs numpy/scipy, the binary does not
    from helpers.phash_generator import compute_phash
    return compute_phash(path, vaapi_device=vaapi_device if vaapi_supported else None)['phash']


def _release_safely(scene_id, filename_pretty):
    """
    Release the claim without letting a Stash error replace the scene's real
    result (or an in-flight shutdown). Stash calls already retry temporary errors.
    """
    try:
        release_scene(scene_id)
    except Exception as e:
        log_scene_failure(scene_id, filename_pretty, "release",
                          f"{e} (scene stays tagged in-process; stale claims are recovered automatically)")


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _cover_is_placeholder(cover_url):
    """True when Stash is serving its default SVG placeholder instead of a real cover."""
    headers = {"ApiKey": config.stash_api_key} if config.stash_api_key else {}
    response = requests.get(cover_url, headers=headers, timeout=10)
    return "<svg" in response.content.decode('latin_1').lower()


def _generate_cover(scene_id, filename, filename_pretty, filehash, performed_options):
    temp_dir = ffmpeg_utils.tmp_path(f"cover_temp_{filehash}")
    os.makedirs(temp_dir, exist_ok=True)
    image_filename = os.path.join(temp_dir, f"{filehash}_cover.jpg")

    def command(seek):
        # -ss before -i: seek in the input instead of decoding everything up to that point
        return [
            config.ffmpeg, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
            '-ss', seek, '-i', filename, '-vframes', '1',
            image_filename
        ]

    if config.debug:
        print(f"🟡 [DEBUG] Starting cover image extraction for {filename_pretty}")
        print(f"🟡 [DEBUG] CLI: {' '.join(command('00:00:30'))}")
    cover_start = time.time()
    if config.dry_run:
        print(f"[DRY RUN] Would extract cover image using: {' '.join(command('00:00:30'))}")
        performed_options.append("cover (dry run)")
        return
    try:
        for seek in ('00:00:30', '00:00:05', '00:00:00'):
            ffmpeg_utils.run(command(seek), timeout=120, check=False)
            if os.path.exists(image_filename) and os.path.getsize(image_filename) > 0:
                break
        else:
            raise FileNotFoundError(f"Cover image not created: {image_filename}")
        with open(image_filename, "rb") as img:
            encoded = base64.b64encode(img.read()).decode()
        update_cover(scene_id, "data:image/jpeg;base64," + encoded)
        performed_options.append("cover")
        if config.debug:
            print(f"🟡 [DEBUG] Finished cover image extraction for {filename_pretty} in {time.time() - cover_start:.2f} seconds")
    except Exception as e:
        log_scene_failure(scene_id, filename_pretty, "cover image generation", ffmpeg_utils.error_detail(e))
        tag_scene_error(scene_id, config.cover_error_tag, str(e))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def phash_from_binary_output(stdout):
    """
    The phash from the binary's JSON output. A file whose duration cannot be read
    (usually a truncated one) is reported with duration 0 and a hash made of 25
    copies of its first frame, which must not be stored.
    """
    result = json.loads(stdout.decode("utf-8"))
    if not (result.get('duration') or 0) > 0:
        raise ValueError("Video duration is unknown or 0 (damaged file?), phash rejected")
    return result['phash']


def process_scene(scene, index=None, total_batch=None, vaapi_supported=False, vaapi_device=None):
    start_time = time.time()
    scene_id = scene['id']

    def result(success, **extra):
        return {'success': success, 'elapsed_time': time.time() - start_time, 'scene_id': scene_id, **extra}

    if ffmpeg_utils.shutdown_event.is_set():
        return result(False, interrupted=True)
    if not scene.get('files'):
        return result(False)

    success = True
    stash_path = scene['files'][0]['path']
    filename_pretty = os.path.basename(stash_path)

    if index and total_batch:
        print(f"[{_now()}] 📦 Scene #{index} of {total_batch}: ID {scene_id} — {filename_pretty}")
    else:
        print(f"[{_now()}] 📦 Processing scene: ID {scene_id} — {filename_pretty}")

    filehash = ""
    for fp in scene['files'][0].get('fingerprints', []):
        if fp['type'].lower() == "oshash":
            filehash = fp['value']

    if not filehash or ":" in filehash or "\\" in filehash or "/" in filehash:
        log_scene_failure(scene_id, filename_pretty, "oshash validation", f"Invalid or missing oshash: {filehash!r}")
        tag_scene_error(scene_id, config.hashing_error_tag, f"Invalid or missing oshash: {filehash!r}")
        return result(False)

    filename = os.path.normpath(translate_path(stash_path))

    if config.verbose:
        print(f"[{_now()}] 🔍 Translated path: {filename}")

    if not os.path.exists(filename):
        detail = f"File not found after translation (stash: '{stash_path}', local: '{filename}')"
        log_scene_failure(scene_id, filename_pretty, "file check", detail)
        tag_scene_error(scene_id, config.hashing_error_tag, detail)
        return result(False)

    # Another node may have picked the same random page — skip scenes it already claimed
    try:
        if is_scene_claimed(scene_id):
            print(f"[{_now()}] ⏭️ Scene {scene_id} is already being processed by another node. Skipping.")
            return result(False, skipped=True)
    except Exception:
        pass  # The check is an optimisation; carry on if it fails

    try:
        claim_scene(scene_id)
    except Exception as e:
        # Usually a wrong tag id or Stash being unreachable. Don't pick this scene
        # again in this run, and try to undo a claim that may have half-applied.
        log_scene_failure(scene_id, filename_pretty, "claim", e)
        mark_failed_this_run(scene_id)
        _release_safely(scene_id, filename_pretty)
        return result(False)

    try:
        performed_options = []

        # ── PHash ──────────────────────────────────────────
        binary_backend = config.phash_backend == "binary"
        if config.debug:
            print(f"🟡 [DEBUG] Starting phash generation for {filename_pretty}")
            if binary_backend:
                print(f"🟡 [DEBUG] CLI: {config.binary} -json '{filename}'")
        phash_start = time.time()
        # Hash every file of the scene that has no phash yet. Usually that is
        # just the primary file; a scene with several files (e.g. after a merge)
        # stays in the "needs a phash" filter until all of them have one. A scene
        # retried only for a cover error has nothing to hash here.
        for file in _files_needing_phash(scene):
            if file is not scene['files'][0] and is_excluded(file.get('path', '')):
                # The scene was picked by its primary file; an extra file under
                # excluded_paths is left alone, the same as any excluded file.
                if config.verbose:
                    print(f"[{_now()}] ⏭️ Skipping excluded file {file.get('path')} of scene {scene_id}")
                continue
            local_path = filename if file is scene['files'][0] else os.path.normpath(translate_path(file['path']))
            label = filename_pretty if file is scene['files'][0] else os.path.basename(file['path'])
            if config.dry_run:
                print(f"[DRY RUN] Would compute phash for {local_path}")
                performed_options.append("phash (dry run)")
                continue
            try:
                if not os.path.exists(local_path):
                    raise FileNotFoundError(
                        f"File not found after translation (stash: '{file['path']}', local: '{local_path}')")
                update_phash(file['id'], _compute_phash(local_path, vaapi_supported, vaapi_device))
                performed_options.append("phash" if file is scene['files'][0] else f"phash ({label})")
                if config.debug:
                    print(f"🟡 [DEBUG] Finished phash generation for {label} in {time.time() - phash_start:.2f} seconds")
            except Exception as e:
                detail = ffmpeg_utils.error_detail(e)
                log_scene_failure(scene_id, label, "hashing", detail)
                tag_scene_error(scene_id, config.hashing_error_tag, detail)
                success = False
                # Don't return early - release_scene in finally block
        phash_ok = success
        # Sprite/preview failures are tagged after the markers: tagging drops the
        # claim, and the markers below still work on this scene.
        media_errors = []

        # ── Cover ──────────────────────────────────────────
        try:
            cover_image = (scene.get('paths') or {}).get('screenshot')
            if cover_image and _cover_is_placeholder(cover_image):
                _generate_cover(scene_id, filename, filename_pretty, filehash, performed_options)
        except Exception as e:
            log_scene_failure(scene_id, filename_pretty, "cover image setup", e)
            tag_scene_error(scene_id, config.cover_error_tag, str(e))

        # ── Sprite ─────────────────────────────────────────
        if config.generate_sprite:
            sprite_file = os.path.join(config.sprite_path, f"{filehash}_sprite.jpg")
            vtt_file = os.path.join(config.sprite_path, f"{filehash}_thumbs.vtt")
            if not (os.path.exists(sprite_file) and os.path.exists(vtt_file)):
                if config.debug:
                    encoder_note = "VAAPI" if vaapi_supported else ("CUDA" if ffmpeg_utils.cuda_decode else "software")
                    print(f"🟡 [DEBUG] Starting sprite generation for {filename_pretty}")
                    print(f"🟡 [DEBUG] VideoSpriteGenerator: 81 frames × {encoder_note} extraction → PIL assembly → {sprite_file}")
                if config.dry_run:
                    print(f"[DRY RUN] Would generate sprite for {filename_pretty} → {sprite_file}")
                    performed_options.append("sprite (dry run)")
                else:
                    try:
                        sprite_start = time.time()
                        VideoSpriteGenerator(
                            filename, sprite_file, vtt_file, filehash, config.ffmpeg, config.ffprobe,
                            use_vaapi=vaapi_supported, vaapi_device=vaapi_device
                        ).generate_sprite()
                        performed_options.append("sprite")
                        if config.debug:
                            print(f"🟡 [DEBUG] Finished sprite generation for {filename_pretty} in {time.time() - sprite_start:.2f} seconds")
                    except Exception as e:
                        log_scene_failure(scene_id, filename_pretty, "sprite generation", e)
                        media_errors.append(f"sprite: {e}")
                        success = False
                        # Don't return early - continue to release scene

        # ── Preview ────────────────────────────────────────
        if config.generate_preview:
            preview_file = os.path.join(config.preview_path, f"{filehash}.mp4")
            if not os.path.exists(preview_file):
                if config.debug:
                    print(f"🟡 [DEBUG] Starting preview generation for {filename_pretty}")
                if config.dry_run:
                    print(f"[DRY RUN] Would generate preview for {filename_pretty} → {preview_file}")
                    performed_options.append("preview (dry run)")
                else:
                    try:
                        preview_start = time.time()
                        PreviewVideoGenerator(
                            filename, preview_file, filehash,
                            ffmpeg=config.ffmpeg, ffprobe=config.ffprobe,
                            preview_clips=config.preview_clips, clip_length=config.preview_clip_length,
                            skip_seconds=config.preview_skip_seconds, include_audio=config.preview_audio,
                            scene_id=scene_id, scene_name=filename_pretty,
                            use_vaapi=vaapi_supported, vaapi_device=vaapi_device
                        ).generate_preview()
                        performed_options.append("preview (vaapi)" if vaapi_supported else "preview")
                        if config.debug:
                            print(f"🟡 [DEBUG] Finished preview generation for {filename_pretty} in {time.time() - preview_start:.2f} seconds")
                    except Exception as e:
                        log_scene_failure(scene_id, filename_pretty, "preview generation", e)
                        media_errors.append(f"preview: {e}")
                        success = False
                        # Don't return early - continue to release scene

        # ── Markers (integrated mode) ──────────────────────
        # Markers only need the video file, so a failed sprite or preview does
        # not block them; a failed phash (often a damaged file) still does.
        if config.generate_markers and phash_ok:
            try:
                from helpers.marker_generator import MarkerGenerator
                from helpers.stash_utils import get_scene_markers_with_files, log_marker_failure

                markers = get_scene_markers_with_files(scene_id)

                if markers and config.verbose:
                    print(f"[{_now()}] 🎯 Found {len(markers)} markers for scene {scene_id}")

                for marker in markers or []:
                    marker_id = marker['id']
                    marker_seconds = marker['seconds']
                    marker_title = marker.get('title') or f"Marker at {marker_seconds}s"

                    if config.dry_run:
                        print(f"[DRY RUN] Would generate marker media for {marker_title}")
                        performed_options.append(f"marker {marker_id} (dry run)")
                        continue
                    try:
                        marker_result = MarkerGenerator(
                            filename, marker_seconds, filehash,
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

                        if marker_result['success']:
                            files_str = ', '.join(os.path.basename(f) for f in marker_result['files'])
                            performed_options.append(f"marker {marker_id}")
                            if config.verbose and files_str:
                                print(f"[{_now()}] ✅ Marker {marker_title} generated: {files_str}")
                        else:
                            log_marker_failure(marker_id, marker_title, "marker generation",
                                               marker_result.get('error') or 'Unknown error')
                    except Exception as e:
                        log_marker_failure(marker_id, marker_title, "marker generation", e)
                        # Don't fail scene processing for marker errors
            except Exception as e:
                log_scene_failure(scene_id, filename_pretty, "marker discovery", e)
                # Don't fail scene processing for marker discovery errors

        if media_errors:
            tag_scene_error(scene_id, media_error_tag(), "; ".join(media_errors))

        if config.verbose and success:
            options_str = ', '.join(performed_options) if performed_options else 'none'
            print(f"[{_now()}] ✅ Processed scene file '{filename_pretty}' in {time.time() - start_time:.2f} seconds. Options performed: {options_str}")

        return result(success)

    finally:
        _release_safely(scene_id, filename_pretty)
        mark_done_this_run(scene_id)
