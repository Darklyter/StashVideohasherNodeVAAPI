# stash_utils.py

import os
import random
import re
import threading
import time
from datetime import datetime

import config
from helpers.paths import is_excluded


# Every Stash request gets a timeout, and temporary failures (Stash restarting,
# a 5xx from a proxy, SQLite "database is locked") are retried with backoff.
# All writes this tool makes (tag add/remove, set fingerprint, set cover) are
# idempotent, so repeating one is safe. Longer outages are handled by the
# caller (the main loop backs off and keeps going).
STASH_TIMEOUT = (10, 300)              # (connect, read) seconds; per_page=-1 queries can be slow
STASH_RETRY_DELAYS = (2, 5, 10, 20)    # waits between attempts: 5 attempts over ~40 s


class StashTemporaryError(Exception):
    """A Stash response that is worth retrying (database locked, 5xx)."""


def _is_temporary(exc):
    import requests
    return isinstance(exc, (StashTemporaryError, requests.exceptions.ConnectionError,
                            requests.exceptions.Timeout))


def _resilient_interface_class(base):
    class ResilientStashInterface(base):
        def _GQL(self, query, variables={}):
            from helpers import ffmpeg_utils
            session = self.s
            if not getattr(session, "_phash_timeout", False):
                plain_request = session.request

                def request(method, url, **kwargs):
                    kwargs.setdefault("timeout", STASH_TIMEOUT)
                    return plain_request(method, url, **kwargs)
                session.request = request
                session._phash_timeout = True

            for attempt, delay in enumerate(STASH_RETRY_DELAYS + (None,), start=1):
                try:
                    return super()._GQL(query, variables)
                except Exception as e:
                    if delay is None or not _is_temporary(e):
                        raise
                    print(f"⚠️ Stash request failed ({type(e).__name__}: {e}); "
                          f"retrying in {delay}s (attempt {attempt}/{len(STASH_RETRY_DELAYS)})")
                    if ffmpeg_utils.shutdown_event.wait(timeout=delay):
                        raise

        def _handle_GQL_response(self, response):
            try:
                content = response.json()
            except ValueError:
                content = {}
            messages = [str((err or {}).get("message", "")) for err in content.get("errors") or []]
            if any("database is locked" in m for m in messages):
                raise StashTemporaryError("Stash database is locked")
            if response.status_code >= 500:
                raise StashTemporaryError(f"{response.status_code} {response.reason}")
            return super()._handle_GQL_response(response)

    return ResilientStashInterface


class _LazyStash:
    """
    Connects to Stash on first use instead of at import time, so --help,
    --version and the health check work (and report cleanly) when Stash is down.
    """
    _instance = None
    _lock = threading.Lock()

    def _connect(self):
        with self._lock:
            if self._instance is None:
                from stashapi.stashapp import StashInterface
                stash_config = {
                    "scheme": config.stash_scheme,
                    "host": config.stash_host,
                    "port": config.stash_port,
                }
                if config.stash_api_key:
                    stash_config["apikey"] = config.stash_api_key
                type(self)._instance = _resilient_interface_class(StashInterface)(stash_config)
            return self._instance

    def __getattr__(self, name):
        return getattr(self._connect(), name)


stash = _LazyStash()

# Thread-safe error logging
error_log_lock = threading.Lock()

# Scenes that failed during this run. Normally an error tag keeps a failed scene
# out of later batches, but if tagging fails too (Stash unreachable) or nothing
# is written (--dry-run), the scene would be picked again and again. This set
# is checked when a batch is chosen, so each scene is tried at most once per run.
_failed_this_run = set()
_failed_this_run_lock = threading.Lock()

def mark_failed_this_run(scene_id):
    with _failed_this_run_lock:
        _failed_this_run.add(str(scene_id))

def failed_this_run(scene_id):
    with _failed_this_run_lock:
        return str(scene_id) in _failed_this_run

# Scenes already processed in this run. A processed scene normally drops out of
# the "needs a phash" filter; if it does not (e.g. Stash keeps matching it for a
# reason this tool cannot fix), it must not be picked again and again.
_done_this_run = set()

def mark_done_this_run(scene_id):
    with _failed_this_run_lock:
        _done_this_run.add(str(scene_id))

def skip_this_run(scene_id):
    """True for scenes that already failed or were already processed in this run."""
    with _failed_this_run_lock:
        return str(scene_id) in _failed_this_run or str(scene_id) in _done_this_run


def media_error_tag():
    """Tag for sprite/preview failures: media_error_tag, or hashing_error_tag when unset."""
    return getattr(config, "media_error_tag", None) or config.hashing_error_tag

def error_tags():
    """Every error tag this tool sets, without duplicates."""
    tags = []
    for tag in (config.hashing_error_tag, config.cover_error_tag, media_error_tag()):
        if tag not in tags:
            tags.append(tag)
    return tags

def check_tags():
    """
    Problems with the tag settings: unset (0/None), the same id used twice, or
    an id Stash does not know. Returns a list of messages (empty when fine).
    Without valid tags every claim fails and nodes cannot coordinate.
    """
    settings = [("hashing_tag", config.hashing_tag), ("hashing_error_tag", config.hashing_error_tag),
                ("cover_error_tag", config.cover_error_tag)]
    if getattr(config, "media_error_tag", None):
        settings.append(("media_error_tag", config.media_error_tag))
    problems, seen = [], {}
    for name, value in settings:
        try:
            tag_id = int(value)
        except (TypeError, ValueError):
            tag_id = 0
        if tag_id <= 0:
            problems.append(f"{name} is not set (got {value!r}); set it to a tag id from Stash")
            continue
        if tag_id in seen:
            problems.append(f"{name} and {seen[tag_id]} are both {tag_id}; each needs its own tag")
            continue
        seen[tag_id] = name
        found = stash.call_GQL("query FindTag($id: ID!) { findTag(id: $id) { id name } }", {"id": tag_id})
        if not (found or {}).get("findTag"):
            problems.append(f"{name} = {tag_id}, but Stash has no tag with that id")
    return problems

def _rotate_log_if_needed():
    """Rotate error_log_path if it exceeds error_log_max_mb. Called inside error_log_lock."""
    if config.error_log_max_mb <= 0:
        return
    try:
        path = config.error_log_path
        if os.path.exists(path) and os.path.getsize(path) > config.error_log_max_mb * 1024 * 1024:
            rotated = path + ".1"
            if os.path.exists(rotated):
                os.remove(rotated)
            os.rename(path, rotated)
    except Exception:
        pass  # Rotation failure is non-fatal

def _append_error_log(line):
    try:
        with error_log_lock:
            _rotate_log_if_needed()
            with open(config.error_log_path, "a", encoding="utf-8") as log:
                log.write(line + "\n")
    except Exception as log_err:
        print(f"⚠️ Failed to write {config.error_log_path}: {log_err}")

def _safe_print(msg):
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode('utf-8', errors='replace').decode('ascii', errors='replace'))

def log_scene_failure(scene_id, filename_pretty, step, error):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _safe_print(f"{timestamp} ❌ Scene {scene_id} — {filename_pretty} failed during {step}: {error}")

def reset_terminal():
    import platform
    import sys
    if platform.system() != "Windows" and sys.stdout.isatty():
        # Reset all terminal attributes
        print("\033[0m", end="")  # Reset colors/attributes
        print("\033[?25h", end="")  # Show cursor
        sys.stdout.flush()
        # Use stty to reset terminal state (handles echo, input modes, etc.)
        import subprocess
        try:
            subprocess.run(["stty", "sane"], check=False, timeout=5)
        except Exception:
            pass  # If stty fails, at least we reset colors/cursor


# ─────────────────────────────────────────────
# Scene filters
# ─────────────────────────────────────────────
def _glob_to_regex(mask):
    """Convert a filename glob (fnmatch style) to a regex Stash's path filter understands."""
    out = []
    for ch in mask:
        if ch == '*':
            out.append(r'[^/\\]*')
        elif ch == '?':
            out.append(r'[^/\\]')
        else:
            out.append(re.escape(ch))
    return r'(^|[/\\])' + ''.join(out) + '$'

def pending_scene_filter():
    """
    Stash scene filter for "still needs a phash": no phash, not claimed, not
    error-tagged — with excluded_paths and --filemask applied server-side so
    page counts and random page selection only ever see eligible scenes.
    """
    f = {
        "phash": {"value": "", "modifier": "IS_NULL"},
        "tags": {
            "value": [config.hashing_tag, config.hashing_error_tag, config.cover_error_tag],
            "modifier": "EXCLUDES",
        },
    }
    if config.excluded_paths:
        f["path"] = {
            "value": "^(" + "|".join(re.escape(ep) for ep in config.excluded_paths) + ")",
            "modifier": "NOT_MATCHES_REGEX",
        }
    if config.filemask:
        f["AND"] = {"path": {"value": _glob_to_regex(config.filemask), "modifier": "MATCHES_REGEX"}}
    return f

def matches_filemask(path):
    """
    --filemask check for one path, using the same regex that is sent to Stash
    (only * and ? are wildcards; brackets are literal), so the client-side and
    server-side checks always agree.
    """
    if not config.filemask:
        return True
    return re.search(_glob_to_regex(config.filemask), path or '') is not None

def scene_matches_local_filters(scene):
    """Client-side double check of excluded_paths / filemask for a fetched scene."""
    files = scene.get('files') or []
    if not files:
        return False
    if is_excluded(files[0].get('path', '')):
        return False
    return any(matches_filemask(f.get('path', '')) for f in files)

def get_total_scene_count():
    count, _ = stash.find_scenes(
        f=pending_scene_filter(),
        filter={"per_page": 1},
        fragment="id",
        get_count=True
    )
    return count

def iter_scenes_with_files(page_size=100):
    """
    Walk every scene once, in id order starting at a random page and wrapping
    around, and yield (scene, stash_path, oshash, duration) for scenes that
    have a file with an oshash, are not under excluded_paths, match --filemask,
    are not tagged with hashing_error_tag / media_error_tag and have not failed
    in this run. Used by the standalone sprite/preview modes.
    """
    skip_tags = {str(config.hashing_error_tag), str(media_error_tag())}
    # Start at a random page and wrap around, so nodes started together do not
    # work through the library in the same order
    count, _ = stash.find_scenes(f={}, filter={"per_page": 1}, fragment="id", get_count=True)
    pages = max(1, -(-count // page_size))
    start = random.randint(1, pages)
    for page in list(range(start, pages + 1)) + list(range(1, start)):
        scenes = stash.find_scenes(
            f={},
            filter={"per_page": page_size, "page": page, "sort": "id", "direction": "ASC"},
            fragment="id title tags { id } files { id path fingerprints { type value } duration }"
        )
        for scene in scenes or []:
            if any(str(t.get('id')) in skip_tags for t in scene.get('tags') or []):
                continue
            if failed_this_run(scene['id']):
                continue
            oshash = None
            video_path = None
            duration = 0
            for file in scene.get('files') or []:
                video_path = file.get('path')
                duration = file.get('duration', 0)
                for fp in file.get('fingerprints') or []:
                    if fp.get('type', '').lower() == 'oshash':
                        oshash = fp.get('value')
                        break
                if oshash:
                    break
            if not oshash or not video_path or is_excluded(video_path) or not matches_filemask(video_path):
                continue
            yield scene, video_path, oshash, duration


# ─────────────────────────────────────────────
# Tagging / updates
# ─────────────────────────────────────────────
def tag_scene_error(scene_id, error_tag, error_msg=None):
    mark_failed_this_run(scene_id)
    _drop_claim(scene_id)    # the hashing tag is removed below
    if config.dry_run:
        print(f"[DRY RUN] Would tag scene {scene_id} with error tag {error_tag}")
        return
    try:
        stash.update_scenes({"ids": [scene_id], "tag_ids": {"ids": error_tag, "mode": "ADD"}})
        stash.update_scenes({"ids": [scene_id], "tag_ids": {"ids": config.hashing_tag, "mode": "REMOVE"}})
    except Exception as tag_err:
        # Still log the original error below; the scene is skipped for the rest of this run
        print(f"⚠️ Could not tag scene {scene_id} with error tag {error_tag} "
              f"(skipping it for the rest of this run): {tag_err}")
    if error_msg:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _append_error_log(f"[{timestamp}] Scene {scene_id}: {error_msg}")

def is_scene_claimed(scene_id):
    """True when another node has already tagged this scene as in-process."""
    scene = stash.find_scene(scene_id, fragment="id tags { id }")
    if not scene:
        return False
    return any(str(t.get('id')) == str(config.hashing_tag) for t in scene.get('tags') or [])

def claim_scene(scene_id):
    if config.dry_run:
        print(f"[DRY RUN] Would claim scene {scene_id}")
        return
    stash.update_scenes({"ids": [scene_id], "tag_ids": {"ids": config.hashing_tag, "mode": "ADD"}})
    _hold_claim(scene_id)

# Claims this process holds are refreshed while the work runs. Stale-claim
# recovery judges a claim by the scene's updated_at, so a scene that took longer
# than stale_claim_hours would otherwise look abandoned and be released by the
# next node that starts. A heartbeat thread re-applies each claim older than
# stale_claim_hours / 4. It removes and re-adds the tag: each is a real change,
# so Stash bumps updated_at (verified for tag add and remove). The lock is held
# across those requests, so a claim released meanwhile is never re-added.
HEARTBEAT_CHECK_SECONDS = 60
_held_claims = {}            # scene id -> time.monotonic() of the claim or its last refresh
_held_claims_lock = threading.Lock()
_heartbeat_thread = None

def _claim_refresh_seconds():
    hours = getattr(config, "stale_claim_hours", 0) or 0
    return hours * 3600 / 4 if hours > 0 else None

def _hold_claim(scene_id):
    global _heartbeat_thread
    if _claim_refresh_seconds() is None:
        return    # stale-claim recovery is off, so claims never look stale
    with _held_claims_lock:
        _held_claims[str(scene_id)] = time.monotonic()
        if _heartbeat_thread is None or not _heartbeat_thread.is_alive():
            _heartbeat_thread = threading.Thread(target=_heartbeat_loop, name="claim-heartbeat", daemon=True)
            _heartbeat_thread.start()

def _drop_claim(scene_id):
    with _held_claims_lock:
        _held_claims.pop(str(scene_id), None)

_REFRESH_SCENES_MUTATION = """
mutation RefreshClaims($remove: BulkSceneUpdateInput!, $add: BulkSceneUpdateInput!) {
  remove: bulkSceneUpdate(input: $remove) { id }
  add: bulkSceneUpdate(input: $add) { id }
}"""

def _reapply_hashing_tag(ids):
    """
    Remove and re-add the hashing tag in one request (GraphQL runs the two
    mutations in order), so the claim's tag date moves forward without a
    moment where the scenes look unclaimed to other nodes.
    """
    tag = [str(config.hashing_tag)]
    stash.call_GQL(_REFRESH_SCENES_MUTATION, {
        "remove": {"ids": ids, "tag_ids": {"ids": tag, "mode": "REMOVE"}},
        "add": {"ids": ids, "tag_ids": {"ids": tag, "mode": "ADD"}},
    })

def refresh_held_claims(now=None):
    """Re-apply this process's claims that are due. Returns the refreshed scene ids."""
    interval = _claim_refresh_seconds()
    if interval is None or config.dry_run:
        return []
    now = time.monotonic() if now is None else now
    with _held_claims_lock:
        due = [sid for sid, since in _held_claims.items() if now - since >= interval]
        if not due:
            return []
        _reapply_hashing_tag(due)
        for sid in due:
            _held_claims[sid] = now
    return due

def _heartbeat_loop():
    from helpers import ffmpeg_utils
    while not ffmpeg_utils.shutdown_event.wait(HEARTBEAT_CHECK_SECONDS):
        try:
            refreshed = refresh_held_claims()
            if refreshed and config.verbose:
                print(f"🔒 Refreshed in-process claim on {len(refreshed)} long-running scene(s)")
        except Exception as e:
            print(f"⚠️ Could not refresh in-process claims (will retry): {e}")

# Claims taken by the standalone modes. Several workers of this process can work
# on one scene at once (its markers), so claims are counted: the first worker
# claims the scene in Stash, the last one releases it.
_work_claims = {}
_work_claims_lock = threading.Lock()

def claim_for_work(scene_id):
    """
    Claim a scene for standalone work. Returns False when another node holds it.
    The lock also covers the Stash calls, so two workers of this process never
    race each other.
    """
    key = str(scene_id)
    with _work_claims_lock:
        if key in _work_claims:
            _work_claims[key] += 1
            return True
        if is_scene_claimed(scene_id):
            return False
        claim_scene(scene_id)
        _work_claims[key] = 1
        return True

def release_work(scene_id):
    """Undo claim_for_work. Never raises: a failed release must not hide the work's result."""
    key = str(scene_id)
    with _work_claims_lock:
        _work_claims[key] = _work_claims.get(key, 1) - 1
        if _work_claims[key] > 0:
            return
        del _work_claims[key]
        try:
            release_scene(scene_id)
        except Exception as e:
            print(f"⚠️ Could not release scene {scene_id}: {e} (stale claims are recovered automatically)")

def release_scene(scene_id):
    _drop_claim(scene_id)
    if config.dry_run:
        print(f"[DRY RUN] Would release scene {scene_id}")
        return
    stash.update_scenes({"ids": [scene_id], "tag_ids": {"ids": config.hashing_tag, "mode": "REMOVE"}})

def update_phash(file_id, phash):
    if config.dry_run:
        print(f"[DRY RUN] Would update phash for file {file_id} to {phash}")
        return
    stash.file_set_fingerprints(file_id, [{"type": "phash", "value": phash}])

def update_cover(scene_id, cover_data):
    if config.dry_run:
        print(f"[DRY RUN] Would update cover image for scene {scene_id}")
        return True
    return stash.update_scene({"id": scene_id, "cover_image": cover_data})

def get_error_scenes():
    """
    Scenes with any error tag, for --retry-errors / --clear-error-tags,
    limited to scenes allowed by excluded_paths and --filemask.
    """
    scenes = stash.find_scenes(
        f={"tags": {"value": error_tags(), "modifier": "INCLUDES"}},
        filter={"sort": "created_at", "direction": "DESC", "per_page": -1},
        fragment="id files{id path fingerprints{value type}} paths{screenshot}"
    ) or []
    return [s for s in scenes if scene_matches_local_filters(s)]

def clear_error_tags(scene_ids):
    """Clear error tags from scenes"""
    if config.dry_run:
        print(f"[DRY RUN] Would clear error tags from {len(scene_ids)} scenes")
        return
    if not scene_ids:
        return
    # One request per tag for the whole list
    for tag in error_tags():
        stash.update_scenes({"ids": list(scene_ids), "tag_ids": {"ids": tag, "mode": "REMOVE"}})

def get_hashing_scenes():
    """Scenes currently tagged with the in-process hashing tag, with their last update time."""
    return stash.find_scenes(
        f={"tags": {"value": [config.hashing_tag], "modifier": "INCLUDES"}},
        filter={"per_page": -1},
        fragment="id updated_at"
    )

def clear_hashing_tags(scene_ids):
    """Clear the in-process hashing tag from scenes (recover from crashed runs)"""
    if config.dry_run:
        print(f"[DRY RUN] Would clear hashing tag from {len(scene_ids)} scenes")
        return
    if scene_ids:
        stash.update_scenes({"ids": list(scene_ids), "tag_ids": {"ids": config.hashing_tag, "mode": "REMOVE"}})


def _parse_stash_time(value):
    """Stash timestamps look like '2026-12-05T22:16:45-05:00' (or end in 'Z')."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None

def stale_claims(max_age_hours, now=None):
    """
    Scenes whose in-process claim is older than max_age_hours: left behind by a
    node that crashed, lost power or was force-quit. Claiming a scene updates
    it, so its updated_at is never earlier than the claim time (later updates, e.g.
    the cover, only make a claim look newer, which errs on the safe side).
    Returns [(scene_id, age_hours), ...].
    """
    now = now or datetime.now().astimezone()
    stale = []
    for scene in get_hashing_scenes() or []:
        updated = _parse_stash_time(scene.get("updated_at"))
        if updated is None:
            continue
        if updated.tzinfo is None:
            updated = updated.astimezone()
        age = (now - updated).total_seconds() / 3600
        if age >= max_age_hours:
            stale.append((scene["id"], age))
    return stale

def release_stale_claims():
    """
    Release claims older than config.stale_claim_hours (0/None disables).
    Run at the start of every processing run, so scenes of a crashed node are
    picked up again without touching claims that live nodes are working on.
    """
    hours = getattr(config, "stale_claim_hours", 0)
    if not hours or hours <= 0:
        return []
    stale = stale_claims(hours)
    if stale:
        oldest = max(age for _, age in stale)
        print(f"🧹 Releasing {len(stale)} stale in-process claim(s) older than {hours}h "
              f"(oldest {oldest:.1f}h)")
        clear_hashing_tags([scene_id for scene_id, _ in stale])
    return stale

def get_scene_markers_with_files(scene_id):
    """
    Get markers for a scene with file information.
    Used during integrated mode (scene processing).

    Args:
        scene_id: Stash scene ID

    Returns:
        list: Marker objects with scene file metadata
    """
    return stash.get_scene_markers(
        scene_id,
        fragment="id title seconds scene { id files { path fingerprints { type value } } }"
    )

def log_marker_failure(marker_id, marker_title, step, error):
    """
    Log marker generation failure.
    Similar to log_scene_failure but for markers.

    Args:
        marker_id: Stash marker ID
        marker_title: Marker title for display
        step: Processing step that failed
        error: Error message or exception
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _safe_print(f"{timestamp} ❌ Marker {marker_id} — {marker_title} failed during {step}: {error}")
    _append_error_log(f"[{timestamp}] Marker {marker_id} — {marker_title}: {step} failed: {error}")
