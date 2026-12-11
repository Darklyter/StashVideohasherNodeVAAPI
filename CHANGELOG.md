# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] - Unreleased

### Added
- **Image phash and image thumbnails** - Nodes can do Stash's "Image phashes" and "Image thumbnails" generate tasks, spread over the nodes like the video work. Off by default: `generate_image_phash` and `generate_image_thumbnails`
  - Normal runs include image batches, set by `image_order`: `"alternate"` (default) runs one image batch after every scene batch, `"after"` only once no scenes are left. `--images` runs images only
  - Galleries are the unit of work and are claimed with the hashing tag, with the same heartbeat and stale-claim recovery as scenes. Images in zip galleries are read out of the zip (or its local copy, below); nothing is extracted to disk
  - The phash follows Stash's Go decoder step by step (JPEGs are resized in YCbCr like Go's `image.YCbCr` path). Checked against 231 images Stash hashed itself, 0.7–108 MP: 230 identical, 1 off by 2 bits
  - Thumbnails are 640 px JPEGs (quality 70, metadata stripped, EXIF rotation applied) at the path Stash looks for: `<generated>/thumbnails/<md5[0:2]>/<md5[2:4]>/<md5>_640.jpg`. GIFs and animated WebPs get none
  - Hashing runs in worker processes (`image_workers`, default CPU cores − 1, at most one per 1.5 GB of available memory); images over 40 MP count as two or more workers
  - A failed image phash gets `hashing_error_tag` and a failed thumbnail `media_error_tag`, on the image
  - Settings: `image_paths` (limit to path prefixes), `image_batch_size` (default 20 galleries), `image_fast_decode` (1/8-size JPEG decode: much faster, about 1 in 10 hashes 2–4 bits off), `image_thumbnail_path` (default `thumbnails/` beside `preview_path`)
  - CLI: `--images`, `--generate-image-phash`, `--generate-image-thumbnails`, `--image-order`, `--image-batch-size`, `--image-workers`
  - `--status`, `--clear-error-tags` and `--clear-hashing-tags` cover galleries and images when image work is enabled
  - Images with transparency hash like Go (colour premultiplied by alpha) and their thumbnails are flattened onto black; 16-bit grayscale images are not clipped to white; MPO files are read as JPEGs, and APNG, MPO and multi-page TIFF get a thumbnail of their first frame
  - New scenes that arrive while images run are done before the next image batch, in both `image_order` modes
- **Fast image discovery** (`image_discovery`, default `"auto"`) - With phashes on, Stash's SQL query lists the images that have no phash, so a node finds work in seconds. Reading every image page by page took hours between finds once much of the library was done (all nodes nearly idle for 3 hours at 20% done on a 55M-image library), and every node's scan loaded Stash. Falls back to the scan if Stash refuses the query; `"scan"` forces it (it also finds images that lack only a thumbnail)
- **Thumbnail stage** (`image_thumbnail_stage`, off by default) - Workers write thumbnails to a local folder and a background thread moves them to the share in folder order (`image_thumbnail_stage_gb` = 20, `image_thumbnail_stage_minutes` = 60, `image_thumbnail_move_threads` = 8). On a 55M-image NAS share, each new thumbnail went into a random one of Stash's 65,536 thumbnail folders, which the NAS first had to read from disk: 7–50 creates/s (1,350/s in fresh folders), and the workers waited 70–300 ms per thumbnail; five nodes made 105 images/s with thumbnails and 417/s without. With the stage they made 287/s. (Copying each gallery zip to the node before hashing, to turn many small reads into one sequential read, was measured too and made no difference: 94 vs 108 images/s with five nodes.) With phashes on, an image's phash is stored and its gallery released only after its thumbnail is on the share, so a lost stage loses nothing (the images are found again); leftovers are moved at the next start, and on Ctrl+C before exit (a second Ctrl+C leaves them for the next start). CLI: `--[no-]image-thumbnail-stage`, `--image-thumbnail-stage-gb`, `--image-thumbnail-stage-minutes`
- **Thumbnail to-do list** (`--find-missing-thumbnails`) - Reads every image's md5 from Stash in id order (about 25 min for 55M images), files them locally by md5 prefix, and lists each thumbnail folder once; the images that lack a thumbnail go to `thumbnail-todo/` beside the thumbnail folder (`image_thumbnail_todo_path`). Resumes after a stop. Thumbnail-only runs (`--no-generate-image-phash`) work from the list gallery by gallery with no per-image check of the share, and record finished galleries in `done-<host>.txt` so nodes don't repeat each other. Grouping work by thumbnail folder instead was measured and rejected: reading one image from each of a folder's ~400 zips ran at 33–69 images/s
- **`--image-timings`** (`image_timings`) - Each gallery's line shows the average ms per image for reading, phash, making and writing the thumbnail
- **`--no-generate-image-phash`, `--no-generate-image-thumbnails`** - Turn either off for one run
- **Free-space guard for thumbnails** (`image_thumbnail_min_free_gb`, default 20) - Free space where thumbnails go is checked before each image batch and once a minute; below the limit, thumbnails stop for the rest of the run (phashes continue). A thumbnail write that hits a full disk or quota stops them the same way and is not error-tagged, so a full disk can't tag every image with `media_error_tag`
- **Image progress** - A line when each gallery starts (with its zip or folder name and image count) and one when it finishes; with `--verbose`, a progress bar over the batch's images that also shows the current gallery's count. A gallery's time now counts from its first image, not from the start of the batch
- **`--filemask` ignores case** - `"joonmali*"` now matches `JoonMali 2024.mp4`, the same as `--path-filter`
- **`config.py.example` reorganized** - Numbered sections with a contents list at the top: the required settings first (connection, tags, translations, generated folders), then one block of on/off switches for everything a run can make, then file filters, batches, claims, tools, hardware and per-feature options. Each setting's explanation sits above it, with the CLI flag that overrides it. Same settings and defaults as before
- **`--path-filter TEXT`** (`path_filter`) - Only videos, galleries and images whose path contains the text, ignoring case; repeatable. Applies to every mode, including images and standalone markers. With images, matching galleries are listed first, then images outside galleries are searched by path (slow on a large library)
- **`tools/image_phash_compare.py`** - Read-only check of the image phash, and thumbnail sizes, against what Stash generated. `--go` checks the Go helper too, and each way's time per image is shown
- **Go helper for exact image phashes** (`image_phash_backend`, default `"auto"`) - The default uses the Go helper wherever it runs (builds for Linux and Windows x86-64 ship in `bin/`) and the Python hash elsewhere, or when `image_fast_decode` is on; `"go"` and `"python"` force one. `tools/imagephash` runs Stash's own decode and goimagehash code, built with the Go version of the Stash release (go1.25.9 for v0.32.0) by `tools/imagephash/build.sh`. About 3x faster than the Python hash (0.8 s vs 2.6 s per 26 MP image). All 231 reference images match Stash exactly, including the one the Python hash is 2 bits off on: that difference turned out to come from Go's JPEG decoder, which changed after Go 1.25. One helper process per image worker; images Go can't decode fall back to the Python hash; `image_fast_decode` does not apply. A health check verifies the helper runs (`image_phash_go_binary`)

## [1.5.2] - 2026-12-06

### Fixed
- **Markers lost the claim after a sprite or preview failure** - Tagging the media error released the scene before its markers were made, so another node could pick it up. The error tag is now applied after the markers
- **Extra scene files ignored `excluded_paths`** - A scene with several files hashed all of them, including files under an excluded path. Those are now skipped
- **Damaged files counted as GPU failures** - A file that fails in software as well (for example frames past its real end) is a file problem; only a GPU error whose file then hashes in software counts towards turning GPU decode off
- **Claim refresh left a gap** - The heartbeat removed and re-added the "In Process" tag in two requests, so for a moment the scenes looked unclaimed. It is now one request
- **`tools/phash_compare.py` recorded software results as GPU results** - Once GPU decode was switched off for the run, or fell back for one file, the GPU methods silently hashed in software. Each GPU method now starts fresh, and a fallback is recorded as an error
- **Health-check test depended on the node's config** - It now sets the preview and marker settings it needs

### Changed
- README and `config.py.example`: `stale_claim_hours` must be the same on every node

## [1.5.1] - 2026-12-06

### Fixed
- **Long jobs lost their claim** - Stale-claim recovery judges a claim by the scene's last update, so a scene that took longer than `stale_claim_hours` could be released by another node and processed twice. A node now refreshes its own claims every `stale_claim_hours / 4` while it works
- **Multi-stream files switched GPU phashing off** - Files with several video streams are hashed in software by design, but they counted as GPU failures, and five in a row turned GPU decode off for the rest of the run. They no longer count
- **Tracebacks from utility commands** - `--status`, `--clear-error-tags` and `--clear-hashing-tags` print a one-line error and exit 1 when Stash fails
- **Health check for standalone modes** - The output folder of each standalone mode being run is checked, even when its `generate_*` setting is off
- **Tests could touch a live Stash** - On a node the tests import its real `config.py`; `tests/conftest.py` now points it at a closed port, and the tests that called the stale-claim release mock it

## [1.5.0] - 2026-12-06

### Added
- **Stale-claim recovery** - A node that dies (power loss, `kill -9`, out of memory) used to leave its scenes tagged "In Process" for good. At startup, claims older than `stale_claim_hours` (default 6, judged by the scene's last update in Stash) are now released. `0` turns this off
- **`--status`** - Shows from Stash how many scenes still need a phash, how many are in process (and the age of the oldest claim), and the count on each error tag
- **Run totals and exit codes** - Totals for the whole run are printed at exit. Exit code is 1 when every item attempted failed (for example a missing mount), when Stash stays unreachable, or when a health check fails; 130 after Ctrl+C
- **`media_error_tag`** (optional) - Sprite and preview failures get their own tag instead of `hashing_error_tag`, so a scene with a good phash stays out of the phash error list. A failed sprite or preview no longer blocks marker generation
- **Tag check at startup** - The health check, and a dry run, check that the tag IDs are set, distinct and known to Stash
- **`sprite_fast_seek`** (opt-in) - For long videos, sprite frames come from the next keyframe instead of an exact seek. Much faster with software decode; a frame the fast seek misses is grabbed exactly. Only for videos whose sprite frames are more than 10 s apart (about 13.5 minutes or longer). No effect with CUDA decode; with VAAPI it grabs one frame per ffmpeg process instead of in batches
- **`phash_gpu_scale`** (default `False`) - With GPU decode, the internal backend scales frames on the CPU, which gives the same pixels as the binary. `True` scales on the GPU: faster, but hashes may differ by a few bits
- **`cuda_device`** - Which NVIDIA GPU CUDA frame decode uses when there are several (`None` = first)
- **`tools/phash_compare.py`** - Read-only comparison of every phash method this machine supports against the phashes Stash already has (`select`, `run`, `report`, `export`)
- **Standalone modes claim scenes** - `--standalone-sprites`, `--standalone-previews` and `--standalone-markers` claim scenes like the default mode, skip scenes another node holds, and start at a random point so nodes don't work in lockstep
- **CUDA decode for frame extraction** - On NVIDIA systems without VAAPI, sprite frames and the internal phash backend can decode and scale on the GPU. Frames are grabbed several per ffmpeg process, because starting a CUDA context for every frame is slower than software decode. Controlled by `cuda_decode` (`None` follows `nvenc`); falls back to software per video. The `binary` phash backend runs its own ffmpeg and is not affected
- **GPU decode for previews and marker clips** - With VAAPI, or NVENC plus CUDA decode, clips are now decoded, scaled and encoded on the GPU (`hw_decode = True`, the default). A video the GPU cannot decode falls back to CPU decode with the same encoder
- **Defaults for settings missing from `config.py`** - A `config.py` written for an older release no longer fails with `module 'config' has no attribute ...`; settings it lacks get built-in defaults: the `config.py.example` values, except `ffmpeg`/`ffprobe` (taken from PATH), `translations` (none) and `marker_path` (the folder above `preview_path`). Required settings (`stash_host`, the three tag IDs, `sprite_path`, `preview_path`) are checked at startup

- **Low-memory brake** - When available system memory falls below `low_memory_mb` (default: 10% of RAM, between 1 and 4 GB), ffmpeg processes are started one at a time instead of in parallel, and below half of that each start pauses for up to two minutes. Set `low_memory_mb = 0` to turn it off. Linux only (reads `/proc/meminfo`)

### Fixed
- **Stash outages** - Every Stash request has a timeout (10 s connect, 300 s read); connection errors, timeouts, 5xx responses and "database is locked" are retried. The main loops wait and retry (10 s doubling to 5 min) instead of exiting with a traceback, and give up after 10 failures in a row
- **Scenes picked again and again** - A scene that failed is not retried in the same run, even when its error tag could not be written (Stash down, `--dry-run`). In the default mode `--dry-run` does one batch and exits
- **Slow scenes counted as failures** - The 10-minute per-scene "timeout" could not stop anything and counted slow successes as failures. It now only prints a "still running" notice; each ffmpeg command and Stash request has its own timeout
- **Multi-file scenes** - Every file of a scene without a phash is hashed, not only the first
- **Rotated (phone) videos** - Sprites, previews and marker clips came out sideways with GPU decode, and the internal backend with `phash_gpu_scale` hashed them sideways. They are now scaled on the CPU, where autorotation applies (#1)
- **Files whose audio outlasts the video** - Sprites and previews are planned from the video stream's duration, not the container's. A sprite frame that cannot be grabbed reuses the previous one instead of failing the sprite; preview clips without video are left out
- **VAAPI detection** - Only a device that can encode H.264 is chosen. An auto-detected device that fails the startup test encode is dropped instead of aborting the run
- **Internal phash backend** - Files with several video streams hash the same stream as the binary; GPU failures are reported and, after 5 in a row, the rest of the run uses software decode; a frame grab with no output gives a clear error
- **numpy/scipy no longer needed for the binary backend** - They are only imported when `phash_backend = "internal"`
- **`--retry-errors` and `--clear-error-tags`** respect `excluded_paths` and `--filemask`; `--standalone-sprites` and `--standalone-previews` respect `--filemask` (`--standalone-markers` does not)
- **VAAPI previews failing with exit 244** - The clip length (`-t`) now limits the input instead of the output, so the decoder no longer runs past the clip and runs out of VAAPI surfaces
- **Internal phash timestamps** - The duration is rounded to two decimals before the 25 frame times are chosen, as the videohashes binary does
- **Cover-error retries** - A scene retried only for a cover error is not re-hashed
- **Batch sizes below 1** - `--sprite-batch-size` and `--preview-batch-size` reject them
- **`--filemask` with `[` or `]`** - Only `*` and `?` are wildcards, the same in the Stash query and the local check
- **Missing-file errors** name both the Stash path and the translated local path
- **Memory use of batched GPU frame extraction** - One ffmpeg process decoding 8 frames of a 4K file held several GB, and three ran at once. Decoders per process now shrink with the frame size, each is single-threaded, and at most two processes run together
- **Meaningless phashes for damaged files** - A file whose duration cannot be read got a phash built from 25 copies of its first frame. Such hashes are now rejected and the scene is tagged with the hashing error tag
- **NVENC health check on newer NVIDIA cards** - The test frame was smaller than the minimum those cards accept
- **10-bit sources** - Previews and marker clips encoded with NVENC or libx264 after CPU decode are now always 8-bit 4:2:0. 10-bit input failed outright on NVENC and produced a profile browsers cannot play with libx264

### Changed
- `--clear-hashing-tags` warns that it also releases live claims of other nodes, and asks for `yes` when run from a terminal
- VAAPI sprite frames are grabbed several per ffmpeg process, like CUDA
- Pillow 9.1.0 or newer is required
- The internal phash backend's description no longer says "~75% bit-exact": frames are taken the same way as the binary, and on the files tested its hashes matched Stash's

## [1.4.0] - 2026-11-24

### Fixed
- **`--dry-run` wrote to Stash** - `dry_run` (and `verbose`, `nvenc`, `max_workers`) were copied at import time, before CLI flags were applied. All modules now read `config.<name>` live, so `--dry-run` no longer claims, tags or clears anything, and `--nvenc` / `--verbose` / `--max-workers` reach the generators
- **`config.py` values overwritten by CLI defaults** - `dry_run`, `verbose`, `once`, `debug` and `generate_markers` are now only overridden when the flag is actually passed. **Note:** `generate_markers = True` in `config.py` now takes effect
- **Ctrl+C** - One Ctrl+C now stops within about a second. ffmpeg children run in their own process group and are terminated deliberately; interrupted scenes are released, not tagged as errors; a second Ctrl+C forces an exit
- **Partial output files** - Previews, sprites, VTTs and marker media are written to a temp name and renamed on success, so an interrupted or failed job never leaves a truncated file that later looks finished
- **`--filemask` / `excluded_paths` ended runs early** - Both are now applied in the Stash query, so the random page always contains eligible scenes and the totals are accurate
- **Standalone modes could loop forever** - The library is scanned once per run; failed sprites/previews are tagged with the hashing error tag and skipped by later runs; generators now raise on failure instead of reporting success
- **`--retry-errors` looped forever** - Takes one snapshot of the error scenes, works through it in batches, and exits
- **Path translation** - Only prefixes are translated (a folder named like a mount point mid-path is left alone); several entries with the same `orig` are tried in order until the file exists
- **Missing timeouts** - Every external process now has a timeout
- **Short videos** - Videos too short for the configured preview sampling get a single-clip preview instead of failing
- **Cover check with authentication** - The API key is now sent when checking for the placeholder cover
- **VAAPI detection** - All `/dev/dri/renderD*` nodes are tried, not just `renderD128`
- **Standalone modes ignored `--dry-run`**
- Stash is contacted on first use instead of at import, so `--help` and `--version` work when Stash is unreachable
- Relative paths in `config.py` resolve against the project directory regardless of where the script is started

### Changed
- **Aspect ratio preserved** - Sprite tiles are 160px wide with height following the video (as Stash's own generator does); previews are 640px wide with proportional height. Existing files are not regenerated
- **Preview clips joined with a stream copy** instead of a second encode
- Sprites fall back to software decoding when VAAPI decoding fails for a file
- Internal phash backend extracts frames with `scale=160:-2`, matching the `videohashes` binary
- Marker generation only creates the files that are missing
- A scene already claimed by another node is skipped instead of processed twice
- Temp files live in `.tmp/<hostname>-<pid>/`, so several instances can share one checkout
- `--windows` is deprecated and ignored (the platform is auto-detected)
- New optional `max_ffmpeg_procs` setting caps concurrent ffmpeg processes (default: no cap)
- `config.py` is no longer tracked; the test suite now is

## [1.3.0] - 2026-04-03

### Added
- **Pure-Python phash backend** - Eliminates the hard dependency on Peolic's `videohashes` binary
  - Implements the goimagehash `PerceptionHash` algorithm used by Stash in pure Python (numpy/scipy)
  - Selectable via `config.phash_backend`: `"internal"` or `"binary"` (default)
  - Accuracy: ~75% of hashes are bit-for-bit identical; remainder differ by Hamming distance 2–4, well within Stash's identical-match threshold. Use `"binary"` if exact hash reproduction is required
  - Benefits from VAAPI hardware decode during frame extraction when VAAPI is available
  - Health check updated: validates numpy/scipy for `"internal"` backend; validates binary path/executable bit for `"binary"` backend
  - `requirements.txt` updated with `numpy` and `scipy` dependencies
- **`batch_sleep` configuration** - Configurable inter-batch delay (default: 5 seconds)
  - `config.batch_sleep = 5` — set to 0 to disable delay entirely
  - `--batch-sleep N` CLI flag overrides config at runtime
- **`--version` flag** - Print version and exit (`python phash_videohasher_main.py --version`)
- **Paginated discovery** - Standalone discovery modules (`sprite_discovery`, `preview_discovery`, `marker_discovery`) now fetch scenes and markers in pages of 100 instead of loading the entire database into memory at once; early-exits as soon as the requested batch limit is reached
- **`--clear-hashing-tags` flag** - Recover from hard kills that leave scenes stuck with the in-process hashing tag; clears the tag from all affected scenes and exits
- **`excluded_paths` filtering in all discovery modules** - `sprite_discovery`, `preview_discovery`, and `marker_discovery` now respect `config.excluded_paths`; previously only `scene_discovery` filtered by path
- **Configurable error log path and rotation** - `config.error_log_path` and `config.error_log_max_mb` (default: `"error_log.txt"`, 10 MB); log is rotated to `.1` when size limit is reached
- **Test suite** - 53 tests across 4 test files covering the phash algorithm, preview generator, excluded-path filtering, oshash validation, and batch statistics

### Fixed
- **VAAPI device `None` crash** - All three generators now guard `use_vaapi` with `bool(self.use_vaapi) and bool(self.vaapi_device)`; VAAPI falls back to software if device is `None` rather than passing `None` as a literal string to ffmpeg
- **PIL file handle exhaustion in sprite assembly** - `create_sprite()` previously opened all 81 frame images simultaneously; images are now opened one at a time inside `with` blocks, preventing "Too many open files" errors
- **Silent ffmpeg failures** - All `subprocess.run(check=True)` calls in generators now capture `stderr`; the last line of ffmpeg output is included in error messages instead of being discarded
- **Bare `except:` in `VideoSpriteGenerator.get_video_duration()`** - Replaced with `except (ValueError, TypeError)` that raises a `RuntimeError` with the actual ffprobe error message; also fixed `stderr=subprocess.STDOUT` merging ffprobe errors into the duration output
- **Stash `update_scenes` ids not wrapped in lists** - All five `update_scenes` calls now pass `[scene_id]` instead of a bare string (`tag_scene_error`, `claim_scene`, `release_scene`, `clear_error_tags`)
- **`excluded_paths` substring matching** - Changed from `ep in path` to `path.startswith(ep)` in both `scene_discovery.py` and `stash_utils.py`; prevents partial-match false positives (e.g. `/mnt/archive/` no longer matches `/mnt/archive2/`)
- **Invalid oshash replaced with random string** - Instead of silently substituting a random 12-character hash, scenes with missing or malformed oshash are now tagged with an error and skipped
- **`filename_pretty` regex crash** - Replaced fragile `re.search(r'.*[/\\](.*?)$', ...).group(1)` with `os.path.basename()`
- **Requests call with no timeout** - Cover image screenshot check now uses `timeout=10`
- **Duplicate `sprite_start` timer reset** - The second `sprite_start = time.time()` (after generator creation) now only runs outside debug mode, preserving the debug timing set before generator setup
- **Hardcoded `/dev/dri/renderD128` fallback removed** from all three generator constructors
- **`ThreadPoolExecutor` max_workers hardcoded to 4** in sprite and preview generators; now uses `config.max_workers`
- **Case-sensitive `.jpg` extension check** in `VideoSpriteGenerator.create_sprite()` changed to `.lower().endswith('.jpg')`
- **Dead `preview_cmd` variable** removed from `scene_processor.py` — shell string was constructed but never executed; debug output it produced didn't match the actual ffmpeg command run by `PreviewVideoGenerator`
- **Dead `detect_vaapi()` function** removed from `phash_generator.py` along with its unused import
- **Dead `get_scenes_to_process()` function** removed from `stash_utils.py` — was replaced in an earlier refactor but never deleted
- **`--standalone-markers` incorrectly enabled integrated marker generation** - `apply_cli_args` was setting `config.generate_markers = args.generate_markers or args.standalone_markers`; standalone marker mode no longer enables the integrated marker step
- **`get_total_scene_count()` loaded full database** - When no `excluded_paths` are set, now uses a count-only query (`per_page=1, get_count=True`) instead of fetching all scene IDs; significantly faster on large databases
- **Benchmark scripts used hardcoded `max_workers=4`** - `preview_benchmark.py` and `sprite_benchmark.py` now use `config.max_workers`

### Changed
- Ctrl+C and SIGTERM during inter-batch sleep now exit immediately — replaced `time.sleep()` with `threading.Event.wait()` so the shutdown signal wakes the sleep instantly rather than waiting for the full delay to expire

## [1.2.0] - 2026-04-01

### Added
- **NVENC hardware encoder support** - NVIDIA GPU acceleration for preview and marker MP4 generation
  - `config.nvenc` toggle (default: False)
  - `--nvenc` CLI flag overrides config
  - Applies to preview clip extraction, concatenation, and marker MP4 previews
- **Hardware encoder priority** - Control which GPU encoder wins when both VAAPI and NVENC are configured
  - `config.hw_priority = "vaapi"` (default) or `"nvenc"`
  - `--hw-priority {vaapi,nvenc}` CLI flag overrides config
- **VAAPI enable/disable control** - Opt out of VAAPI without using the CLI
  - `config.vaapi = True/False` (default: True — use VAAPI if detected)
  - `--vaapi` / `--novaapi` CLI flags still override config at runtime
- **`excluded_paths` filtering** - Exclude scenes from processing by file path substring
  - `config.excluded_paths` list (default: empty)
  - Applied to both batch discovery and total scene count
- **`stash_scheme` configuration** - Choose `"http"` or `"https"` for the Stash API connection
- **Functional hardware encode tests in health check** - `--health-check` now performs a real encode using a synthetic video source
  - VAAPI encode test: verifies ffmpeg can use the GPU (not just that the device file exists)
  - NVENC encode test: verifies NVIDIA encoder is working
  - Health check only tests the encoder that will actually be used (respects `hw_priority`)

### Fixed
- **`include_audio` ignored in preview generator** — `config.preview_audio = True` had no effect; all codec branches (VAAPI, NVENC, libx264) now correctly include or exclude audio
- **Invalid VAAPI FFmpeg flags** — `h264_vaapi` does not support `-crf` or `-preset`; corrected to `-global_quality` in preview generator and marker generator
- **`get_total_scene_count()` ignored `excluded_paths`** — count shown to the user was inflated by excluded scenes; now filtered correctly
- **`debug` not declared in `config.py`** — dynamic attribute risked `AttributeError` if `process_scene` ran without CLI initialization; now declared with default `False`
- **UnicodeEncodeError crash in `log_scene_failure()`** — bare `print()` could crash on Windows with non-ASCII filenames; now has safe fallback
- **UnicodeEncodeError crash in `log_marker_failure()`** — same fix applied
- **Error log written without `encoding="utf-8"`** — could fail on Windows with non-ASCII characters in error messages; fixed in both `tag_scene_error()` and `log_marker_failure()`
- **Health check tested both encoders regardless of `hw_priority`** — when `hw_priority=vaapi`, NVENC was also tested even though it wouldn't be used; now mutually exclusive
- **Marker generator VAAPI command used `-crf` flag** — same invalid flag as preview generator; corrected to `-global_quality`

### Changed
- Hardware encoder resolution now follows a user defined priority chain.  For Example: VAAPI (if active) → NVENC (if configured) → libx264
- Encoder selection logged at startup with `--verbose`
- `--vaapi` / `--novaapi` / `--nvenc` help text updated to clarify they override config, not replace it
- **`benchmarking/preview_benchmark.py` rewritten** — now mirrors `PreviewVideoGenerator` pipeline exactly: VAAPI/NVENC/software encoder selection via `resolve_encoder()`, parallel clip extraction with `ThreadPoolExecutor`, correct VAAPI flags (`-global_quality`), `--all` flag for side-by-side encoder comparison
- **`benchmarking/sprite_benchmark.py` rewritten** — now mirrors `VideoSpriteGenerator` pipeline exactly: VAAPI device auto-detected and passed through (no hardcoded path), parallel frame extraction with `ThreadPoolExecutor`, correct software command (`-q:v 2`), PIL resize with `Image.Resampling.LANCZOS`, default grid updated to 9×9 (81 frames), `--all` flag for side-by-side comparison

## [1.1.0] - 2026-03-30

### Added
- Initial public release
- Comprehensive documentation (README.md, ARCHITECTURE.md)
- MIT License
- **Marker generation system** - Generate MP4 previews (20s), WebP thumbnails (5s animations), and JPG screenshots for scene markers
  - Integrated mode: Generate marker media during scene processing (--generate-markers)
  - Standalone mode: Batch process missing marker media (--standalone-markers)
  - Media type filters: --marker-preview-only, --marker-thumbnail-only, --marker-screenshot-only
  - VAAPI hardware acceleration support for MP4 preview generation
  - Configurable durations and quality settings
  - Error isolation: Marker failures don't affect scene processing
- **Standalone generation modes** - Generate sprites, previews, or markers without full scene processing
  - --standalone-sprites: Batch generate sprites only
  - --standalone-previews: Batch generate previews only
  - --standalone-markers: Batch generate marker media only
  - Configurable batch sizes for each mode
  - Combined mode support (run multiple standalone modes together)
- **Discovery modules** - New helper modules for finding missing media
  - sprite_discovery.py: Find scenes missing sprite sheets
  - preview_discovery.py: Find scenes missing preview videos
  - marker_discovery.py: Find markers missing media files
- **Enhanced CLI help** - Organized argument groups with comprehensive usage examples
- **Worker functions** - Dedicated functions for standalone sprite/preview/marker processing
- **Stash API key authentication** - Optional API key support for secured Stash instances
- **Health check system** - Validates configuration, paths, and dependencies before processing
- **Statistics tracking** - Shows success rate, average time, and total processing time after each batch
- **Signal handling** - Graceful shutdown on SIGTERM and SIGINT for systemd/cron compatibility
- **Thread-safe error logging** - Prevents race conditions when writing error_log.txt
- **Timeout protection** - 10-minute timeout per scene prevents hanging on problem videos
- **CLI error management** - New flags: --health-check, --retry-errors, --clear-error-tags
- **Filemask filtering** - Filter scenes by filename pattern for reproducible testing (--filemask)

### Fixed
- **Critical: Scene claim leak** - Scenes now always released via try/finally blocks
- **Critical: KeyboardInterrupt crash** - Executor reference moved outside context manager
- **Critical: Preview concatenation bug** - Now respects --novaapi flag instead of always using VAAPI
- **Performance: Per-frame VAAPI detection** - Moved out of 81× loop, saving 4-8 seconds per video
- **Bug: Unhandled worker exceptions** - Added exception handling around future.result()
- **Bug: Redundant scene claiming** - Removed duplicate claiming from batch loop
- **Bug: Ambiguous working directory** - clean_temp_dirs now uses explicit os.getcwd()
- **Bug: Hardcoded VAAPI device** - Now uses detected device path (renderD128, card0, card1, etc.)
- **Code quality: Duplicate imports** - Removed duplicate sys import in scene_processor.py
- **Code quality: Unused imports** - Removed unused claim_scene import from main

### Changed
- VAAPI detection now runs once at startup instead of hundreds of times per batch
- VAAPI device path now passed throughout pipeline instead of hardcoded
- Removed vaapi_available() calls from generator classes (now passed from parent)
- Scene processor now returns success/failure status for statistics tracking
- Error logging now includes timestamps for better debugging

### Performance
- Eliminated ~2,100 subprocess calls per batch (VAAPI detection optimization)
- Saved 4-8 seconds per video (per-frame VAAPI detection fix)
- Overall batch processing ~40-50% faster with VAAPI enabled

## [0.1.0] - 2026-02-05

### Added
- Core processing pipeline
  - Perceptual hash generation using videohashes binary
  - Cover image extraction from video frames
  - Sprite sheet generation (9×9 grid, 81 thumbnails)
  - Preview video generation (15 clips × 1 second)
- VAAPI hardware acceleration support
  - Automatic GPU detection
  - Fallback to software encoding
  - CLI override flags (--vaapi, --novaapi)
- Distributed processing support
  - Random batch selection for multi-system coordination
  - Scene claiming via Stash tags
  - Graceful error handling and recovery
- CLI interface
  - Configurable batch size and worker count
  - Dry-run mode for testing
  - Verbose and debug output modes
  - Single-batch mode (--once) for cron jobs
- Configuration system
  - Path translation for network storage
  - Customizable tag IDs
  - Preview and sprite settings
- Error handling
  - Per-scene error isolation
  - Comprehensive error logging (error_log.txt)
  - Specific error tags (phash errors vs. cover errors)
- Thread pool parallelism
  - Configurable worker count
  - Graceful shutdown on Ctrl+C
  - Exception handling for worker threads

### Documentation
- Inline code comments throughout
- Function docstrings for key methods
- Debug output for troubleshooting

---

## Version History

- **v1.5.1** - Claim heartbeat for long jobs, multi-stream files no longer switch GPU phashing off, clean errors from utility commands, health check for standalone outputs, test isolation from a live Stash
- **v1.5.0** - Stale-claim recovery, `--status`, run totals and exit codes, `media_error_tag`, Stash outage handling, CUDA and GPU decode for frames, previews and markers, low-memory brake, defaults for older `config.py`, fixes for multi-file scenes and rotated videos
- **v1.4.0** - `--dry-run` really read-only, Ctrl+C handling, atomic output files, filters applied in the Stash query, aspect ratio preserved in sprites and previews, per-process temp dirs, `max_ffmpeg_procs`
- **v1.3.0** - Pure-Python phash backend, paginated discovery, `--version`/`--clear-hashing-tags` flags, excluded_paths in all discovery modules, configurable error log, test suite (53 tests), bug fixes: VAAPI None crash, PIL file leak, silent ffmpeg errors, oshash validation, standalone-markers flag, count query optimization
- **v1.2.0** - NVENC support, hardware encoder priority, excluded paths, audio fix, health check encode tests
- **v1.1.0** - Marker generation, standalone modes, API key support, and performance fixes
- **v0.1.0** - Initial release with core functionality

---

For upgrade instructions and migration guides, see the [README.md](README.md).
