# Architecture

This document describes how phashvaapi works (as of 1.6.0), for developers who want to understand or change the code. For installation and day-to-day use see README.md; for release history see CHANGELOG.md.

## Contents

- [Overview](#overview)
- [Startup sequence](#startup-sequence)
- [Integrated scene pipeline](#integrated-scene-pipeline)
- [Standalone modes](#standalone-modes)
- [Image phash and thumbnails](#image-phash-and-thumbnails)
- [The batch runner](#the-batch-runner)
- [Concurrency and resource limits](#concurrency-and-resource-limits)
- [Hardware acceleration](#hardware-acceleration)
- [Internal phash backend](#internal-phash-backend)
- [Stash client](#stash-client)
- [Distributed coordination](#distributed-coordination)
- [Error handling and logging](#error-handling-and-logging)
- [Shutdown, exit codes and run totals](#shutdown-exit-codes-and-run-totals)
- [Temporary files and atomic output](#temporary-files-and-atomic-output)
- [Module reference](#module-reference)
- [Testing](#testing)

## Overview

phashvaapi is a worker node for a Stash server. It asks Stash for scenes that still need work, processes them locally with ffmpeg, and writes the results back: the phash fingerprint and cover image go to Stash through its GraphQL API, while sprites, VTT files, preview videos and marker media are written as files into Stash's generated folders. Any number of nodes can run against the same Stash; they coordinate only through tags on the scenes.

The node has two modes:

- **Integrated** (default): pick a random page of scenes without a phash, then for each scene compute the phash and, as configured, a cover, sprite, preview and marker media.
- **Standalone** (`--standalone-sprites`, `--standalone-previews`, `--standalone-markers`): scan the library for missing sprite, preview or marker files and generate only those.

Both modes feed batches of work items into the same thread-pool runner, and every external program (ffmpeg, ffprobe, the phash binary) is started through one wrapper, `ffmpeg_utils.run()`.

### Design principles

- **Stash is the only shared state.** There is no coordinator. A node claims a scene by adding `hashing_tag` and marks failures with error tags; everything else is local.
- **Every write is idempotent.** Adding or removing a tag, setting a fingerprint and setting a cover can be repeated safely, which is what makes request retries safe.
- **Failures are contained.** A failing step is logged and tagged; it does not stop the other steps of the scene, other scenes in the batch, or the run.
- **Nothing half-written looks finished.** Output files are written under a temporary name and renamed into place only on success.
- **Nothing can hang forever.** Every subprocess and every Stash request has a timeout, so the batch runner needs no per-item time limit.
- **Interruption is not failure.** Shutdown raises `ShutdownRequested`, a `BaseException`, so the `except Exception` handlers that tag errors never see it, while `finally` blocks (claim release, temp cleanup) still run.
- **Hardware is decided once.** GPU support is resolved at startup and handed to the generators; each generator falls back to the CPU per video when the GPU fails.

## Startup sequence

`main()` in `phash_videohasher_main.py`:

1. `chdir` to the project directory, so relative paths in `config.py` (binary, error log) work from cron or systemd.
2. Parse the CLI and apply it to the `config` module (`apply_cli_args`). A flag overrides config only when it was passed. `--batch-size` sets `per_page`; numeric flags below 1 exit with code 1; `--vaapi`/`--novaapi` set `config.vaapi_override`; `--marker-*-only` set the three `marker_*_enabled` flags.
3. Register `signal_handler` for SIGINT and SIGTERM.
4. Call `_run(args)` inside `try/finally`; the `finally` runs `clean_tmp(final=True)` and resets the terminal.

`_run(args)`:

1. **Config defaults.** Importing `helpers/config_defaults.py` fills every optional setting that `config.py` does not define from `DEFAULTS` (values match `config.py.example`, except `ffmpeg`/`ffprobe`, taken from `PATH`, and `translations`, empty), so an old `config.py` keeps working after an update. `marker_path` defaults to the parent directory of `preview_path`. If a setting from `REQUIRED` is missing (`stash_host`, `hashing_tag`, `hashing_error_tag`, `cover_error_tag`, `sprite_path`, `preview_path`) the run exits with 1.
2. **GPU resolution** (see [Hardware acceleration](#encoder-resolution-at-startup)).
3. **Utility commands**, each of which exits afterwards. A Stash error in `--status` or the clear commands prints one line and exits 1 (`_stash_command`):
   - `--health-check`: run the health check, exit 0 or 1.
   - `--clear-error-tags`: remove every error tag from scenes that pass `excluded_paths`/`--filemask`.
   - `--status`: read-only report of the cluster: scenes waiting for a phash, scenes in process with the age of the oldest claim (and how many are older than `stale_claim_hours`), and a count per error tag.
   - `--clear-hashing-tags`: remove `hashing_tag` from every scene, including live claims of other nodes. On a terminal it asks for `yes` first.
4. **Dry run:** the health check is skipped, but `check_tags()` still runs, because wrong tag ids would make every claim fail. Any problem exits with 1.
5. **Otherwise the health check runs** and a failure aborts the run with 1.
6. **Dispatch:** `run_standalone()` if any `--standalone-*` flag is set, else `run_images()` with `--images`, else `run_scenes()`. `--generate-markers` is not a standalone mode; it only adds markers to integrated processing.

### Health check

`helpers/health_check.run_health_check(vaapi_device)` runs these checks and prints one line each:

| Check | What it does |
|---|---|
| Stash API Connection | `find_scenes(per_page=1)` |
| Stash Tags | `check_tags()`: each tag id set, all distinct, each known to Stash (`findTag`) |
| PHash Backend | binary exists and is executable, or numpy/scipy import for the internal backend |
| FFmpeg/FFprobe | `-version` of both |
| Output Paths | sprite/preview/marker/image thumbnail paths exist and are writable: for a standalone run, those of the modes being run; for `--images`, `image_thumbnail_path` when thumbnails are on; otherwise those whose `generate_*` is on |
| Temp Directory | a file can be written in this process's temp directory |
| Image Support | only when image work is on: numpy, scipy and Pillow import |
| VAAPI Device / VAAPI Encoding | only when VAAPI is in use: device readable/writable, and a real 1-second `h264_vaapi` test encode |
| NVENC Encoding | only when NVENC is configured and VAAPI is not in use: a real `h264_nvenc` test encode |

## Integrated scene pipeline

### Main loop (`run_scenes`)

```
release stale claims (older than stale_claim_hours)
loop until shutdown:
    clean_tmp()                                   # this process's temp dir + dead processes'
    choose a batch:
        --retry-errors: first time, snapshot get_error_scenes();
                        take the next per_page scenes, clear their error tags, then drop them from the snapshot
        otherwise:      count = get_total_scene_count(); exit if 0
                        scenes = discover_scenes(count)
    on a Stash error: StashOutage backoff (10s doubling to 300s), give up after 10 in a row (exit 1)
    empty page: wait 2s and retry; exit after 5 empty pages in a row
    run_batch(scenes, process_scene, ..., warn_after=600)
    once no scenes are left and images are still running: before each image batch,
        count the scenes again and go back to scenes if more are waiting than when they stopped
    image batch (when image work is on): after every scene batch ("alternate"),
                                         or only once no scenes are left ("after");
        image Stash errors have their own StashOutage count, and a retried batch
        still counts as a batch for --once and dry runs
    end when no scenes are left and the image pass is finished (or images are off)
    stop on --once, on a dry run (nothing was written, so the same scenes would be picked again) or on shutdown
    sleep batch_sleep seconds (interruptible)
print run totals (scenes, images), return exit code
```

With image work on, "no scenes left" no longer ends the run: it sets `scenes_done` and the loop carries on with image batches until the image pass is finished. New scenes that arrive meanwhile take over again before the next image batch. `--retry-errors` and `--filemask` runs do no image work.

### Discovery (`helpers/scene_discovery.py`)

`pending_scene_filter()` (in `stash_utils`) is the Stash filter for "needs a phash":

- `phash IS_NULL`, so a scene stays eligible until every one of its files has a phash;
- tags EXCLUDES `hashing_tag`, `hashing_error_tag`, `cover_error_tag`;
- `excluded_paths` as a `NOT_MATCHES_REGEX` on the path prefix;
- `--filemask` as a `MATCHES_REGEX` built by `_glob_to_regex()`: only `*` and `?` are wildcards, matched against the file name.

Because the filters are in the query, the count and the page numbers cover only eligible scenes. `discover_scenes()`:

1. counts with a count-only query (`find_scenes(per_page=1, get_count=True)`, no scene data transferred);
2. picks a random page in `1..ceil(count / per_page)`, so nodes rarely pick the same scenes;
3. fetches that page sorted by `created_at DESC` with the files, fingerprints and screenshot URL;
4. drops scenes that fail the client-side re-check (`scene_matches_local_filters`) or that already failed or were processed in this run (`skip_this_run`). A page can therefore come back short or empty.

### Processing a scene (`helpers/scene_processor.process_scene`)

The primary file is `files[0]`. Its oshash names every output.

**Before the claim** (each failure returns early, `success=False`):

1. Shutdown requested: return `interrupted` (counted as neither success nor failure).
2. Oshash missing or containing `:`, `/` or `\`: log, tag `hashing_error_tag`.
3. Translate the path (`paths.translate_path`) and check the file exists; if not, log and tag `hashing_error_tag` with both the Stash and the local path.
4. `is_scene_claimed()` re-reads the scene's tags; if another node claimed it, return `skipped`. If this check itself fails it is ignored.
5. `claim_scene()` adds `hashing_tag`. If that fails, the scene is logged, marked failed for this run and released, without an error tag.

**After the claim** every step runs, whatever happened in the previous one:

| Step | When it runs | On failure |
|---|---|---|
| Phash | for every file of the scene without a phash (secondary files are translated separately) | log, `hashing_error_tag`, scene fails; markers are skipped |
| Cover | when the scene's screenshot URL returns Stash's SVG placeholder | log, `cover_error_tag`; scene result unaffected |
| Sprite | `generate_sprite` on and `<oshash>_sprite.jpg` or `<oshash>_thumbs.vtt` missing | log, `media_error_tag()`, scene fails |
| Preview | `generate_preview` on and `<oshash>.mp4` missing | log, `media_error_tag()`, scene fails |
| Markers | `generate_markers` on and every phash succeeded | per marker: console + error log only; scene result unaffected |

`generate_sprite`/`generate_preview` come from config or are forced on by `--generate-sprite`/`--generate-preview`; `generate_markers` from config or `--generate-markers`.

Details:

- **Phash.** With `phash_backend = "binary"` the node runs `<binary> -json <file>` (timeout 300 s) and rejects output whose `duration` is 0 or missing (a damaged file hashed as 25 copies of its first frame). Any other value uses the [internal backend](#internal-phash-backend). The phash is stored with `file_set_fingerprints`.
- **Cover.** The placeholder check is an HTTP GET of `paths.screenshot` (with the `ApiKey` header when set, 10 s timeout). The frame is grabbed with `ffmpeg -ss <seek> -i <file> -vframes 1 cover.jpg`, trying seeks 30 s, 5 s and 0 s until a non-empty file appears, then uploaded as a base64 data URL. Covers are always CPU-decoded.
- **Markers.** `get_scene_markers()` lists the scene's markers; each goes through `MarkerGenerator` (see [Markers](#markers)), which skips outputs that already exist.

In a `finally` block the claim is released (`_release_safely`: a release error is only logged, the stale-claim recovery cleans up later) and the scene is marked done for this run (`mark_done_this_run`), so it is never picked twice in one run even if Stash keeps matching it.

The return value is `{success, elapsed_time, scene_id}` plus `skipped` or `interrupted` where applicable.

### Path translation (`helpers/paths.py`)

`translate_path()` maps the path Stash reports to the local path using `config.translations` (a sequence of `{'orig': ..., 'local': ...}`). Only prefixes match. When several entries share a prefix, the first candidate that exists on disk wins, so alternative mount points can be listed in order; if none exists the first candidate is returned. `is_excluded()` checks the untranslated path against `excluded_paths`. There is no cache: each call probes the filesystem.

## Standalone modes

`run_standalone()` builds one source per enabled mode. Each source is a lazy scan of the library that is started on first use and consumed batch by batch, so the library is scanned once per run and a permanently failing item cannot loop.

| Source | Scan | Batch size | Item |
|---|---|---|---|
| Sprites | `sprite_discovery.iter_missing_sprites()` | `--sprite-batch-size` (25) | scene missing `<oshash>_sprite.jpg` or `<oshash>_thumbs.vtt` |
| Previews | `preview_discovery.iter_missing_previews()` | `--preview-batch-size` (25) | scene missing `<oshash>.mp4` |
| Markers | `marker_discovery.discover_missing_markers()`, grouped by scene, scene order shuffled | `marker_batch_size` scenes (50) | one marker; all markers of a scene stay in the same batch |

**Sprite and preview scans** run on `stash_utils.iter_scenes_with_files()`: all scenes, 100 per page, sorted by id, starting at a random page and wrapping around, so nodes started together work in different places. Scenes are skipped when tagged `hashing_error_tag` or `media_error_tag()`, failed in this run, under `excluded_paths`, outside `--filemask`, or without an oshash. The first file with an oshash is used, and the item is yielded only if its translated file exists. `discover_missing_sprites(limit)`/`discover_missing_previews(limit)` are list wrappers around the generators.

**Marker scan** pages through a `findSceneMarkers` GraphQL query (100 per page, id order). A marker is kept when any enabled output under `{marker_path}/markers/{oshash}/{int(seconds)}.{mp4,webp,jpg}` is missing, its path is not excluded and its translated file exists. Markers are not filtered by `--filemask` or error tags.

**Loop:**

```
release stale claims
loop until shutdown:
    clean_tmp()
    for each source not yet exhausted:
        take the next batch from its scan (start the scan if needed)
        on a Stash error: drop the scan (restarted next round), StashOutage backoff
        empty batch: mark the source exhausted
        run_batch(batch, worker, ..., warn_after=600 for sprites/previews, 300 for markers)
    exit when every source is exhausted, on --once, or on shutdown
    sleep batch_sleep seconds
print run total, return exit code
```

**Workers** (`process_sprite`, `process_preview`, `process_marker`):

1. Dry run: print what would be done and return success.
2. Sprite/preview: return `skipped` if the output now exists (another node made it since the scan).
3. `claim_for_work(scene_id)`: return `skipped` if another node holds the scene. Claims are reference-counted per process: the first worker for a scene adds `hashing_tag`, later workers (other markers of the same scene) only increment the count. The lock also covers the Stash calls, so workers of one process never race each other.
4. Generate. Sprite/preview failures are logged and tagged `media_error_tag()`; marker failures are logged to the console and error log only.
5. `finally: release_work(scene_id)`; the last worker for the scene removes the tag. Release errors are only printed.

## Image phash and thumbnails

Enabled by `generate_image_phash` and/or `generate_image_thumbnails`; run by `--images` (`run_images`) or by normal runs (`run_scenes`, `image_order`). Three modules:

- **`helpers/image_discovery.py`** finds work. Stash cannot filter images by a missing phash (its image `phash_distance` filter is an inner join, so `IS_NULL` matches nothing), so `iter_work_units()` walks the library in id order (keyset paging: `id > cursor`, then up to `start-1` after wrapping), from a random start id, once per run. With phashes on and `image_discovery = "auto"`, `iter_missing_phash_pages()` asks Stash's `querySQL` for the next 5,000 image ids with no `phash` fingerprint (`images_files` LEFT JOIN `files_fingerprints`, both covering indexes: about 0.1 s however much finished library lies between) and fetches only those images (`findImages(ids:)`, 200 at a time), skipping images of galleries already yielded; if the query fails (`sql_discovery_works()`), or for thumbnails only, or with `image_discovery = "scan"`, `iter_image_pages()` reads every image in pages of 1,000. A scan finds images that have a phash but lack a thumbnail; the SQL query does not. Both check for shutdown before every request. `image_jobs()` decides per image file: a phash when it has none and the image lacks `hashing_error_tag`; a thumbnail when the image is larger than 640 px, not a GIF, its primary file's md5 has no thumbnail on disk yet and the image lacks `media_error_tag()`. `image_paths` and `excluded_paths` are applied server-side (path regex) and checked again here. With `--path-filter` (`path_filter`), `iter_work_units()` instead lists the galleries whose path matches (`findGalleries`, path regex `(?i)(text|...)`) in random order, yields those that need work (checked read-only with `gallery_jobs()` before any claim), then pages through images in no gallery (`galleries IS_NULL`) whose path matches; that last query reads every image path in Stash. The same filter is applied to scenes (`pending_scene_filter`, `scene_matches_local_filters`, standalone and marker discovery) via `helpers/paths.py` `path_filter_regex()` / `matches_path_filter()`. A work unit is `("gallery", id)` — yielded once per run, its jobs fetched again by `gallery_jobs()` after the claim — or `("loose", folder_or_zip, jobs)` for images in no gallery.
- **`helpers/image_processor.py`** runs batches (`ImageWork.run_batch`). For `image_batch_size` units: claim each gallery (`claim_gallery`: skip if another node holds it), fetch its jobs, then feed every job of the batch to a `ProcessPoolExecutor` (spawn context; the main process has threads). A job counts as `1 + pixels // 40 MP` of the pool's `worker_count()` slots, so very large images run with fewer neighbours. When the last job of a unit returns: `set_phashes()` stores its phashes (aliased `fileSetFingerprints` calls, 100 per request), `tag_images_error()` tags failures (phash → `hashing_error_tag`, thumbnail → `media_error_tag()`, logged to the error log) and the gallery is released. On shutdown, completed results are still stored and every claim is released. Free space for thumbnails (`free_gb(image_thumbnail_path)`) is checked before each batch and every `FREE_SPACE_CHECK_SECONDS` (60) during one; below `image_thumbnail_min_free_gb`, or when a worker reports `thumb: "no-space"` (`ENOSPC`/`EDQUOT`, not error-tagged), `_stop_thumbnails()` turns thumbnails off for the run: unsent jobs lose their thumbnail (and are dropped if nothing is left), finished units are closed, and the next batch starts a phash-only scan (or ends image work if phashes are off). A worker that dies (`BrokenProcessPool`) loses its in-flight jobs without error tags; new workers are started. With `image_thumbnail_stage`, `_open_stage()` opens a `thumb_stage.ThumbStage` at the first batch (flock on the stage folder: one process per stage; leftovers of an earlier run are moved first), workers get the stage path as `thumb_path`, discovery skips the share check for images that need a phash (`image_discovery.skip_thumbnail_check`), and `_finish()` records the unit in `pending.jsonl` instead of storing its phashes and releasing it (phash runs; the claim stays held and refreshed by the heartbeat). After each batch `_stage_upkeep()` starts a move when `due()` (size, or age with phashes on) and waits while `backlogged()`. A move renames the journal to `moving-<ns>.jsonl`, copies its thumbnails grouped by folder on `image_thumbnail_move_threads` threads (skipping ones already on the share), then `set_phashes()` and `release_galleries()` (bulk), then deletes the journal; a failed thumbnail or Stash error keeps the affected entries for the next move. `close()` runs `finish()`. In a thumbnail-only run with a complete to-do list (`thumb_todo.Todo`, set as `image_discovery.thumbnail_todo`), `iter_work_units()` yields from `Todo.pages()` (mode `"todo"`), `image_jobs()` gives a thumbnail exactly to listed images, units done by any node (`done-<host>.txt`, re-read every page) are skipped, galleries are released at once (`"thumbs"` entries) and moves wait for the size limit.
- **`helpers/image_hash.py`** runs in the workers and does not import `config` or talk to Stash. `read_source()` reads a zip member (a per-process cache of open zips; member names are matched also in the spellings a zip without the UTF-8 flag can have) or a plain file. `phash_image()` follows Go: a 3-component JPEG decodes to `*image.YCbCr`, so the Y/Cb/Cr planes are resized with nfnt bilinear (`resize64`, the same integer arithmetic as the sprite hash, one filter tap at a time so a 100 MP image needs no large temporaries) and each 64×64 pixel is converted with Go's `color.YCbCr.RGBA()` before `pixel2Gray` (`gray_from_ycbcr`). MPO files are read as their first JPEG. Images with transparency are premultiplied (`c * a / 255`) before the resize, as nfnt does for Go's `*image.NRGBA`, so colour hidden under transparent pixels does not count. 16-bit grayscale is resized at 16 bits (nfnt's `Gray16` path) before `pixel2Gray`. Other formats go through RGB like the sprite hash; multi-frame files use their first frame. EXIF orientation is ignored, as in Go. `image_fast_decode` uses a libjpeg 1/8 draft decode first. When the backend is Go (`image_phash_backend = "go"`, or `"auto"` when `image_processor.go_helper_version()`, run once per path, finds that `bin/imagephash-*` runs here and `image_fast_decode` is off), `phash_for_job()` sends the image bytes to the Go helper instead (`GoHasher`: one `tools/imagephash -serve` process per worker, started on first use with `GOMAXPROCS=1`; each request is a 4-byte big-endian length plus the bytes, each answer one line `OK <hex>`, `FORMAT <msg>` or `ERR <msg>`; a helper that dies is restarted once; `FORMAT`/`ERR` fall back to `phash_image()`). The helper is Stash's `image.Decode` (JPEG, PNG, GIF, WebP) plus `goimagehash.PerceptionHash`, with Stash's module versions, and must be built with the Go version of the Stash release, since Go's JPEG decoder output changed after 1.25. `thumbnail_jpeg()` makes the 640 px JPEG (draft decode, EXIF rotation applied, transparency flattened onto black like vips, 16-bit grayscale scaled to 8 bits, quality 70, no metadata; none for GIFs and animated WebPs, the first frame of other multi-frame files) and `write_atomic()` writes it to `<image_thumbnail_path>/<md5[0:2]>/<md5[2:4]>/<md5>_640.jpg`; in a dry run it is made but not written.

Checked against Stash's own image phashes on 231 images (0.7–108 MP): 230 identical, 1 off by 2 bits; RGB-first resizing (the sprite order) gave 221 identical. `tools/image_phash_compare.py` repeats that check on any library.

## The batch runner

`run_batch(items, worker, desc, unit, warn_after, vaapi_supported, vaapi_device)` is shared by `process_scene` and the three standalone workers:

- creates a `ThreadPoolExecutor(max_workers=config.max_workers)` and submits every item as `worker(item, index, total, vaapi_supported, vaapi_device)`;
- waits on each future in 0.5 s steps so a shutdown is noticed promptly; with `--verbose` it shows a tqdm bar;
- prints `⏳ <Unit> #n still running after ...` once an item has run for `warn_after` seconds. This is only a notice: nothing can stop a running worker, so there is no per-item timeout; hangs are prevented by the timeouts on every subprocess and Stash request;
- records each result in `statistics.batch_stats`: `success` counts as a success, `skipped`/`interrupted` as neither, anything else (including a worker exception) as a failure;
- prints the batch summary;
- on shutdown cancels queued futures and waits for in-flight workers, whose child processes are being terminated, so their claims are released and temp files removed.

## Concurrency and resource limits

| Level | Bound |
|---|---|
| Items in a batch | `max_workers` threads (`--max-workers`, default 4) |
| Sprite frames (software path) and preview clips | an inner pool of `max_workers` threads per item, so up to `max_workers × max_workers` ffmpeg processes |
| All child processes | `max_ffmpeg_procs` (0 = no cap), a semaphore in `ffmpeg_utils.run()` |
| Low memory | when `MemAvailable` drops below `low_memory_mb` (default `None` = 10% of RAM, clamped to 1–4 GB; 0 disables) processes start one at a time; below half the threshold each start also waits up to 120 s for memory to return |
| Batched GPU frame grabs | at most 2 processes at once (`_hw_slots`), 8/4/2 decoders per process for up to 1080p / 1440p / larger (2 when the size is unknown), each decoder single-threaded |

The semaphore wait and the low-memory wait do not count toward a process's timeout, and both abort with `ShutdownRequested` on shutdown. The memory brake reads `/proc/meminfo`, so it is Linux-only.

## Hardware acceleration

### Encoder resolution at startup

`_run()` resolves the hardware once:

1. **Detect VAAPI** (`vaapi_utils.vaapi_available()`, skipped on Windows): try `/dev/dri/renderD*` (sorted), then `/dev/dri/card*`, running `vainfo --display drm --device <dev>` with a 5 s timeout. The first device whose output contains `VA-API version` and an H.264 `VAEntrypointEncSlice` entrypoint wins. Decode-only drivers are skipped, so a second GPU that can encode is still found.
2. **Overrides.** `--vaapi` forces VAAPI on, `--novaapi` forces it off; otherwise `config.vaapi = False` turns it off and `True` uses the detection result. Forced on without a detected device, the device is `/dev/dri/renderD128`.
3. **Startup test encode.** Auto-detected VAAPI must pass `health_check.check_vaapi_encoding()` (a 1-second `h264_vaapi` encode of a test pattern); if it fails, the run continues without VAAPI. VAAPI forced with `--vaapi` is not tested here; the health check reports it instead.
4. **`hw_priority`.** When VAAPI is available and `nvenc` is on, `hw_priority = "nvenc"` drops VAAPI. With `"vaapi"` (default) VAAPI is used and NVENC is ignored.
5. **CUDA decode** (`ffmpeg_utils.resolve_cuda_decode()`). Wanted when `cuda_decode = True`, or when it is `None` and `nvenc` is on. Never used while VAAPI is active. Enabled only if a test decode with GPU scaling of a generated clip succeeds. The result is the module flag `ffmpeg_utils.cuda_decode`, read by the sprite, preview, marker and phash code.

The resulting `(vaapi_supported, vaapi_device)` pair is passed through `run_batch` to every worker and generator.

### Encoder arguments

All H.264 encodes take their options from two functions in `ffmpeg_utils`. Output is always 8-bit 4:2:0 at 640 px width with an even height.

`h264_encode_args()` — CPU decode:

| Encoder | Before `-i` | After `-i` |
|---|---|---|
| VAAPI | `-vaapi_device DEV` | `-vf format=nv12,hwupload,scale_vaapi=w=640:h=-2 -c:v h264_vaapi -global_quality 18` |
| NVENC | | `-vf scale=640:-2,format=yuv420p -c:v h264_nvenc -cq:v 18 -preset p4` |
| Software | | `-vf scale=640:-2,format=yuv420p -c:v libx264 -crf 18 -preset slow` |

`h264_hw_decode_args()` — GPU decode and encode; returns `None` when `hw_decode` is off or no GPU path applies:

| Encoder | Before `-i` | After `-i` |
|---|---|---|
| VAAPI | `-hwaccel vaapi -hwaccel_device DEV -hwaccel_output_format vaapi` | `-vf scale_vaapi=w=640:h=-2:format=nv12 -c:v h264_vaapi -global_quality 18` |
| NVENC with CUDA decode | `-hwaccel cuda -hwaccel_output_format cuda` | `-vf scale_cuda=640:-2:format=nv12 -c:v h264_nvenc -cq:v 18 -preset p4` |

### Rotation rule

Phones store portrait video as landscape frames plus a rotation flag. ffmpeg applies the rotation only when frames pass through its software filter graph, so GPU scaling would produce sideways output. `probe_rotation()` reads the flag, and:

- previews and marker clips of a rotated video skip GPU decode entirely;
- sprite frames and internal phash frames of a rotated video are still GPU-decoded but scaled on the CPU (`gpu_scale = False`).

### Sprites (`helpers/video_sprite_generator.py`)

`generate_sprite()` → `take_screenshots()` → `create_sprite(interval, frames)`, with the temp directory removed in `finally`.

- 81 frames at `i × duration / 81`, where the duration is the first video stream's own (`probe_video_duration`, capped by the container duration), so an audio track that runs past the picture does not push frames past its end.
- Decoder: `self.hw_decode` is `'vaapi'` when VAAPI is in use, else `'cuda'` when CUDA decode is enabled, else `None`.
- **GPU path** (CUDA, or VAAPI without fast seek): all frames through `hw_extract_frames()`, several per process, one seeked input each:

  ```
  ffmpeg -v error -y -init_hw_device vaapi=hw:DEV \
    [-threads 1 -hwaccel vaapi -hwaccel_device hw -hwaccel_output_format vaapi -ss T_k -i IN] x N \
    [-map k:v:0 -frames:v 1 -vf scale_vaapi=160:-2,hwdownload,format=bgr0 frame_k.png] x N
  ```

  CUDA uses `-init_hw_device cuda=hw[:cuda_device]` and `scale_cuda=160:-2:format=nv12,hwdownload,format=nv12`. With CPU scaling (rotated video) `-hwaccel_output_format` is left out and the filter is `scale=160:-2`. Files with more than one real video stream (or cover art first) are refused, because `-map k:v:0` might not pick the stream ffmpeg would choose. Any error drops the whole video to the software path.
- **Software path**: one process per frame on a pool of `max_workers` threads: `ffmpeg -v error -y -ss T -i IN -frames:v 1 -vf scale=160:-2 -c:v png frame_NNN.png`. With `sprite_fast_seek` and frames more than 10 s apart, `-skip_frame nokey` is added (the tile is the next keyframe), with an exact grab when no keyframe follows. The per-frame VAAPI variants are only used in fast-seek mode; a VAAPI failure there switches the rest of the video to software.
- Frames that ffmpeg could not produce (timestamp past the last decodable frame) are filled with the nearest earlier frame; the sprite fails only if no frame exists.
- Assembly: a 9×9 grid sized from the first frame (160 px wide, height from the aspect ratio; LANCZOS only for frames of a different size), saved as JPEG, then the WebVTT file. Both go through `atomic_output`, sprite first.

### Previews (`helpers/preview_video_generator.py`)

`generate_preview()` → `generate_clips()` → `concatenate_clips()`.

- **Plan:** `preview_clips` clips of `preview_clip_length` seconds, evenly spaced after `preview_skip_seconds`, based on the video stream's duration. A video too short for that gets one clip from the start of length `min(duration, clips × length)`.
- **Clips** run on a pool of `max_workers` threads. Each is first tried with `h264_hw_decode_args()` when GPU decode applies (`hw_decode` on, a GPU encoder in use, no rotation flag); after the first GPU failure the rest of the video uses `h264_encode_args()`. `-ss` and `-t` are input options (before `-i`); as output options the decoder would run past the clip and VAAPI fails with ENOMEM (exit 244):

  ```
  ffmpeg -hwaccel vaapi -hwaccel_device DEV -hwaccel_output_format vaapi -ss S -t L -i IN \
    -vf scale_vaapi=w=640:h=-2:format=nv12 -c:v h264_vaapi -global_quality 18 -an -y -loglevel error clip_NNN.mp4
  ffmpeg -vaapi_device DEV -ss S -t L -i IN \
    -vf format=nv12,hwupload,scale_vaapi=w=640:h=-2 -c:v h264_vaapi -global_quality 18 -an -y -loglevel error clip_NNN.mp4
  ffmpeg -ss S -t L -i IN -vf scale=640:-2,format=yuv420p -c:v libx264 -crf 18 -preset slow -an -y -loglevel error clip_NNN.mp4
  ```

  With `preview_audio` on, `-an` becomes `-c:a aac -b:a 192k`.
- A clip that fails, or has no video packets (`has_video_frames`), is left out; the preview is built from the clips that worked and fails only when none did.
- **Concatenation** is a stream copy, with no second encode:

  ```
  ffmpeg -f concat -safe 0 -i clips.txt -c copy -y -loglevel error .partial-<pid>-<tid>-<oshash>.mp4
  ```

  renamed to `<oshash>.mp4` on success.

### Markers (`helpers/marker_generator.py`)

Outputs live in `{marker_path}/markers/{oshash}/` and are named after the marker time truncated to whole seconds. Two markers in the same second share a file name: whichever is generated first is kept, the other is skipped because the file exists. `generate_marker()` generates each enabled type that does not exist yet, each through `atomic_output`, and returns `{success, files, elapsed_time, error}`; `success` is true only when no enabled type failed.

| Output | Setting | Command shape |
|---|---|---|
| `N.mp4` | `marker_preview_enabled`, `marker_preview_duration` (20 s) | `ffmpeg -y [in-opts] -ss S -t D -i IN [out-opts] -an -loglevel error OUT`, GPU decode first (not for rotated video), then `h264_encode_args()`; timeout 300 s |
| `N.webp` | `marker_thumbnail_enabled`, `marker_thumbnail_duration` (5 s), `marker_thumbnail_fps` (12) | `ffmpeg -y -ss S -t D -i IN -vf scale=640:-2,fps=F -c:v libwebp -lossless 1 -q:v 70 -compression_level 6 -preset default -loop 0 OUT`; CPU only; timeout 180 s |
| `N.jpg` | `marker_screenshot_enabled` | `ffmpeg -y -ss S -i IN -vframes 1 -q:v 2 OUT`; CPU only; timeout 60 s |

## Internal phash backend

`helpers/phash_generator.compute_phash(video_path, vaapi_device=None, hw=None, device=None, gpu_scale=None)` reimplements goimagehash's PerceptionHash, which Stash and the videohashes binary use, and takes frames the same way the binary does:

1. Duration from ffprobe (container), rounded to two decimals as Stash does; 0 is rejected.
2. 25 timestamps: `0.05 × duration + i × (0.90 × duration / 25)`.
3. Each frame scaled to 160 px wide (`scale=160:-2`). Software command: `ffmpeg -ss T -i IN -frames:v 1 -vf scale=160:-2 -y -loglevel error frame.bmp` (timeout 60 s).
4. Frames pasted into a 5×5 grid, resized to 64×64 with an exact reimplementation of nfnt/resize bilinear (integer coefficients and division, which PIL does not match).
5. Grayscale `0.299R + 0.587G + 0.114B`, unnormalised 2D DCT-II, top-left 8×8 coefficients, median threshold, 64 bits MSB-first, returned as 16 hex characters.

**Decoder choice:** VAAPI when a device is passed, else CUDA when `ffmpeg_utils.cuda_decode` is on, else software. `hw`/`device` override this (`hw='cpu'` forces software); `tools/phash_compare.py` uses that. GPU frames go through `hw_extract_frames()` (batched as for sprites). By default (`phash_gpu_scale = False`) frames are decoded on the GPU but scaled on the CPU, which gives the same pixels as a software grab; `phash_gpu_scale = True` scales on the GPU, which is faster but can change a few bits. Rotated videos always use CPU scaling.

**Fallbacks:** any GPU error (codec not supported, out of memory) makes that file use software decode. The first failure is printed (all of them with `--verbose`). After 5 GPU failures in a row the GPU is not used for phashes for the rest of the run; a success resets the count. Files with several video streams (or cover art first) raise `NotSingleVideoStream` before the GPU is tried: they use software decode and neither count as a failure nor reset the count.

## Stash client

`stash_utils.stash` is a `_LazyStash`: it connects on first attribute access, so `--help`, `--version` and the health check work while Stash is down. The connection uses `stash_scheme`, `stash_host`, `stash_port` and, when set, `stash_api_key`.

The underlying stashapi `StashInterface` is subclassed (`ResilientStashInterface`):

- every request gets a timeout of `(10, 300)` seconds (connect, read); `per_page=-1` queries can be slow;
- a response with a "database is locked" GraphQL error or HTTP 5xx raises `StashTemporaryError`;
- connection errors, timeouts and `StashTemporaryError` are retried after 2, 5, 10 and 20 s (5 attempts over about 40 s); the wait aborts on shutdown;
- other errors are raised at once.

Longer outages reach the main loops, where `StashOutage` waits 10 s, doubling up to 300 s, before choosing the next batch, and gives up after 10 failures in a row (exit 1). A success resets it.

Every write function (`claim_scene`, `release_scene`, `tag_scene_error`, `update_phash`, `update_cover`, `clear_error_tags`, `clear_hashing_tags`) only prints what it would do when `dry_run` is set.

## Distributed coordination

### Tags

All tag ids are configuration (`config.py`), validated at startup by `check_tags()`: each must be set (not 0/None), distinct, and exist in Stash.

| Setting | Meaning | Set by | Removed by |
|---|---|---|---|
| `hashing_tag` | scene or gallery is being processed (the claim) | `claim_scene`, `claim_for_work`, `claim_gallery` | `release_scene`/`release_work`/`release_gallery`, `tag_scene_error`, stale-claim recovery, `--clear-hashing-tags` |
| `hashing_error_tag` | bad oshash, file not found, phash failed (scene); image phash failed (image) | `tag_scene_error`, `tag_images_error` | `--retry-errors` (scenes), `--clear-error-tags` |
| `cover_error_tag` | cover extraction failed | `tag_scene_error` | same |
| `media_error_tag` | sprite or preview failed; image thumbnail failed; `None` = use `hashing_error_tag` | `tag_scene_error`, `tag_images_error` | same |

Integrated discovery excludes `hashing_tag`, `hashing_error_tag` and `cover_error_tag`; standalone sprite/preview scans skip `hashing_error_tag` and `media_error_tag()`.

### Claiming and the remaining race

Claiming is check-then-write, not atomic:

```
node A                              node B
fetch random page (scene 7)         fetch random page (scene 7)
is_scene_claimed(7) -> False        is_scene_claimed(7) -> False
claim_scene(7)                      claim_scene(7)        <- both process scene 7
```

The random page keeps the chance of two nodes choosing the same scene low, the already-claimed check narrows the window to the time between that read and the claim write, and standalone scans start at random pages. A duplicate is harmless apart from wasted work: phash and cover writes are idempotent and media outputs are replaced atomically.

### Stale-claim recovery

A node that crashes, loses power or is force-quit leaves `hashing_tag` on its scenes. At the start of every run (both modes) `release_stale_claims()` removes claims older than `stale_claim_hours` (default 6; 0 disables). The claim's age is taken from the scene's `updated_at`, since claiming updates the scene; later updates only make a claim look newer, which errs on the safe side.

So that a long job is not mistaken for an abandoned one, a node refreshes its own claims while it works. `claim_scene()` records each claim in `_held_claims`, and `release_scene()` and `tag_scene_error()` remove it. A daemon heartbeat thread checks every minute and re-applies every claim older than `stale_claim_hours / 4` (90 minutes by default) with one bulk REMOVE and one bulk ADD of `hashing_tag`. Both are real changes, so Stash bumps `updated_at`. The lock is held across those two requests, so a claim released in the meantime is never re-added. A failed refresh is retried on the next tick. There is no heartbeat in a dry run or when `stale_claim_hours` is 0.

Galleries claimed for image work are handled the same way: `claim_gallery()` holds the claim under the key `g:<id>`, the heartbeat refreshes it with `bulkGalleryUpdate` (gallery updates always bump `updated_at`), and `release_stale_gallery_claims()` runs at the start of the first image batch of a run.

`--status` shows the number of claims and the oldest one (galleries too when image work is on); `--clear-hashing-tags` releases all of them immediately.

## Error handling and logging

### What happens on each failure

| Failure | Tag | Effect |
|---|---|---|
| Invalid or missing oshash | `hashing_error_tag` | scene aborted before the claim |
| File missing after translation | `hashing_error_tag` | scene aborted before the claim |
| Claim failed | none | scene aborted, skipped for the rest of the run |
| Phash failed (any file) | `hashing_error_tag` | scene fails, markers skipped, other steps run |
| Cover failed | `cover_error_tag` | scene result unaffected |
| Sprite or preview failed | `media_error_tag()` | scene fails (integrated) or item fails (standalone) |
| Single preview clip failed | none | clip left out |
| Marker failed | none | logged; in standalone mode the item fails |
| Release failed | none | logged; stale-claim recovery releases it later |

`tag_scene_error(scene_id, tag, message)` marks the scene failed for this run, adds the error tag and removes `hashing_tag`. If tagging fails (Stash unreachable), the run-scoped skip still keeps the scene out of later batches in this run.

### Run-scoped skip

`stash_utils` keeps two in-memory sets: scenes that failed (`mark_failed_this_run`) and scenes that were processed (`mark_done_this_run`). `skip_this_run()` checks both and is applied in integrated discovery; the standalone scans skip failed scenes. This stops a scene from being picked again and again when tagging fails, in a dry run (nothing is written), or when Stash keeps matching a processed scene.

### Logging

- **Console:** every failure is printed as `<ts> ❌ Scene N — <file> failed during <step>: <error>` (`log_scene_failure`, console only) or the marker equivalent. `--verbose` adds per-scene results, progress bars and the encoder choice; `--debug` adds step timing and ffmpeg command lines.
- **Error log:** `error_log_path` (default `error_log.txt`, relative to the project). Lines come from `tag_scene_error` and `log_marker_failure`:

  ```
  [2026-12-05 14:32:15] Scene 12345: File not found after translation (stash: '/data/x.mp4', local: '/mnt/x.mp4')
  [2026-12-05 14:33:42] Marker 678 — Marker at 95.0s: marker generation failed: MP4 preview failed: ...
  ```

  When the file exceeds `error_log_max_mb` (default 10; 0 disables) it is renamed to `<path>.1`, replacing any previous one. Writes are serialised by a lock within the process.
- `ffmpeg_utils.error_detail()` turns a failed command into a short reason: the last stderr line, `timed out after Ns`, or the exit status/signal.

## Shutdown, exit codes and run totals

**Signals.** The first SIGINT or SIGTERM calls `ffmpeg_utils.request_shutdown()`: it sets `shutdown_event`, sends SIGTERM to every tracked child process group, and SIGKILL after 3 s to any that remain. Children run in their own session, so a Ctrl+C typed in the terminal reaches only Python. Inside workers, `run()` then raises `ShutdownRequested`; `finally` blocks release claims and remove temp files; the batch runner cancels queued items and waits for running ones. A second signal SIGKILLs all children, resets the terminal and calls `os._exit(130)` without cleanup: its claims are released by stale-claim recovery and its temp directory by the next run's dead-PID cleanup.

**Timeouts.** Every child process has one: phash binary 300 s, cover grab 120 s per seek, sprite frame 120 s, batched GPU grab 180 s, preview clip and concatenation 300 s, marker MP4 300 s / WebP 180 s / JPG 60 s, internal phash frame 60 s, ffprobe 60 s, vainfo 5 s, health-check encodes 30 s.

**Run total and exit codes.** `statistics.batch_stats` (scenes) and `statistics.image_stats` (image files) keep per-batch and whole-run counts. At the end the run prints `📈 Run total: N succeeded, M failed in B batch(es), <duration>` and, when images were done, an `📈 Image run total` line. The exit code is 1 when items were attempted and none of either kind succeeded (`combined_exit_code`).

| Code | When |
|---|---|
| 0 | normal end |
| 1 | missing required setting or invalid CLI value; health check or dry-run tag check failed; Stash unreachable after 10 attempts in a row; every attempted item failed (e.g. a missing mount); `--clear-hashing-tags` cancelled |
| 130 | stopped by a signal |

## Temporary files and atomic output

- **Temp directory:** each process uses `<project>/.tmp/<hostname>-<pid>/` (`ffmpeg_utils.tmp_path()`). Per-item directories inside it are `screenshots_<oshash>`, `preview_temp_<oshash>` and `cover_temp_<oshash>`; the internal phash, the CUDA probe and the health check put single files there.
- **Cleanup:** `clean_tmp()` runs before every batch. It removes this process's directory and the directories of dead processes on the same host (POSIX only), and leaves other live instances and other hosts sharing the project directory alone. At exit (`finally` in `main` and `atexit`) `clean_tmp(final=True)` also removes `.tmp` when it is empty. Each generator also removes its own directory when it finishes.
- **Atomic output:** `atomic_output(final_path)` yields `.partial-<pid>-<thread id>-<name>` in the destination directory (same extension, so ffmpeg picks the right muxer). On success a missing or empty file is an error, otherwise it is renamed over the final path; on any error or interruption it is deleted. Used for sprites, VTT files, previews and marker media.

## Module reference

| Module | Responsibility |
|---|---|
| `phash_videohasher_main.py` | CLI (`apply_cli_args`), signal handling, `_run` (config check, GPU resolution, utility commands, health check, dispatch), `run_scenes`, `run_images`, `run_standalone`, standalone workers, `run_batch`, `StashOutage`, `show_status` |
| `helpers/config_defaults.py` | `DEFAULTS` for optional settings, `REQUIRED` settings, `marker_path` and `image_thumbnail_path` defaults; applied on import |
| `helpers/image_discovery.py` | keyset scan of the image library; `image_jobs`, `gallery_jobs`, `iter_work_units` |
| `helpers/image_processor.py` | `ImageWork`: image batches, gallery claims, the worker pool, storing results; `worker_count` |
| `helpers/thumb_stage.py` | `ThumbStage`: local thumbnail stage, journal (`pending.jsonl`, `moving-*.jsonl`), folder-order moves, recovery |
| `helpers/thumb_todo.py` | `sweep()` (`--find-missing-thumbnails`) and `Todo`: the thumbnail to-do list, done files, discovery pages |
| `helpers/image_hash.py` | worker side: Stash-compatible image phash, thumbnails, reading zip members, the Go helper client |
| `tools/imagephash/` | Go image phash helper (Stash's decode + goimagehash); `build.sh` builds `bin/imagephash-linux` and `bin/imagephash-windows.exe`, which are committed |
| `helpers/scene_discovery.py` | `discover_scenes()`: random page of scenes needing a phash |
| `helpers/scene_processor.py` | `process_scene()`: phash, cover, sprite, preview, markers for one scene; `phash_from_binary_output()` |
| `helpers/stash_utils.py` | lazy resilient Stash client; scene filters; claims (`claim_scene`, `is_scene_claimed`, `claim_for_work`/`release_work`, `release_stale_claims`, `stale_claims`); error tags (`tag_scene_error`, `media_error_tag`, `error_tags`, `check_tags`); run-scoped skip sets; error log; maintenance queries (`get_error_scenes`, `clear_error_tags`, `get_hashing_scenes`, `clear_hashing_tags`); `iter_scenes_with_files` |
| `helpers/ffmpeg_utils.py` | `run()` (timeouts, process groups, process cap, low-memory brake), shutdown, `error_detail`, ffprobe helpers (duration, rotation, stream checks), encoder arguments, CUDA decode resolution, batched GPU frame extraction, `atomic_output`, temp directories |
| `helpers/phash_generator.py` | internal phash backend |
| `helpers/video_sprite_generator.py` | `VideoSpriteGenerator`: 9×9 sprite sheet and VTT |
| `helpers/preview_video_generator.py` | `PreviewVideoGenerator`: clip-based preview video |
| `helpers/marker_generator.py` | `MarkerGenerator`: marker MP4, WebP and JPG |
| `helpers/sprite_discovery.py`, `preview_discovery.py` | lazy scans for scenes missing sprites / previews |
| `helpers/marker_discovery.py` | paged scan for markers missing media |
| `helpers/paths.py` | `translate_path`, `is_excluded` |
| `helpers/vaapi_utils.py` | `vaapi_available()`: find a VAAPI device that can encode H.264 |
| `helpers/health_check.py` | startup checks, VAAPI/NVENC test encodes |
| `helpers/statistics.py` | `batch_stats`, `image_stats`: batch summary, run totals, `combined_exit_code` |
| `tools/phash_compare.py` | read-only comparison of phash methods (`select`, `run`, `report`, `export`): binary vs. internal with CPU, VAAPI and CUDA decode and CPU/GPU scaling |
| `tools/image_phash_compare.py` | read-only check of the image phash (and thumbnail size) against what Stash generated |

## Testing

The tests are in `tests/`, mostly `unittest` classes plus some pytest-style tests (fixtures such as `monkeypatch`) in `test_scan_fixes.py`. Run them with pytest from the project directory; `python -m unittest discover` silently skips the pytest-style ones.

```
python -m pytest -q tests
```

Every module imports `config`, so a `config.py` must be importable: each test file puts the project directory first on `sys.path`, so on a node the tests import that node's real `config.py` (elsewhere, point `PYTHONPATH` at a directory holding a copy of `config.py.example`). `tests/conftest.py` then points `config` at a closed local port, so the suite never reads or changes a real Stash: Stash calls are mocked in the tests, and one that is not fails instead. Tests that need real ffmpeg or a VAAPI device skip themselves when those are missing.

| File | Covers |
|---|---|
| `test_phash_algorithm.py` | hash format, determinism and similarity; nfnt resize |
| `test_gpu_phash.py` | VAAPI detection (encode entrypoint, dropped device); internal phash with rotation, multi-stream files and repeated GPU failures; binary backend without numpy |
| `test_media_generation.py` | sprites, previews and markers on synthetic clips; rotation; standalone claiming and random-start scans |
| `test_preview_generator.py` | clip start times, duration parsing |
| `test_scene_selection.py` | multi-file phashes, once-per-run, `media_error_tag`, filters and filemask, `check_tags`, batch-size flags |
| `test_excluded_paths.py`, `test_failed_this_run.py` | `excluded_paths`, oshash validation, run-scoped skip |
| `test_stash_resilience.py` | request timeouts and retries (against fake sessions), main-loop backoff, `run_batch` results, claim/release failures, dry-run single batch |
| `test_scan_fixes.py` | dry run, CLI overrides, path translation, filemask regex, `run()` wrapper, `atomic_output`, short-video plan |
| `test_enhancements.py` | stale claims, `--clear-hashing-tags` confirmation, `--status`, run totals and exit code, batched VAAPI sprite frames, fast seek |
| `test_statistics.py` | batch and run statistics |
| `test_followups.py` | multi-stream files vs. the GPU failure limit, utility commands with Stash down, health check of standalone outputs, claim heartbeat |
| `test_image_phash.py` | image hash arithmetic (resize, Go's YCbCr conversion), thumbnails, zip member names, discovery, gallery claims and batched writes, the image batch runner (threads and real worker processes), `image_order` in normal runs |
