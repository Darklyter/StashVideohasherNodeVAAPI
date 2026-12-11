# 📼 StashVideohasherNode (VAAPI)

**Spread the heavy video work of a big [Stash](https://github.com/stashapp/stash) library across as many machines as you like.**

Each node picks scenes that still need work, generates the media on its own CPU or GPU, and reports back to Stash. Nodes coordinate through Stash tags, so you can start one, two or ten without them stepping on each other.

| It generates | Details |
|---|---|
| 🔑 **Phash** | Perceptual hash for StashDB matching and duplicate detection, the same hash Stash computes |
| 🖼️ **Cover** | Taken from the video when the scene has no cover |
| 🎞️ **Sprite + VTT** | 9×9 thumbnail grid for timeline scrubbing |
| ▶️ **Preview** | Short highlight reel (15 × 1 s clips by default) |
| 📍 **Marker media** | MP4 clip, animated WebP and JPG for every scene marker |
| 🗂️ **Image phash + thumbnails** | For images and galleries (zips too): the same phash and 640 px thumbnail Stash's image tasks make |

GPU acceleration covers Intel/AMD (VAAPI) and NVIDIA (NVENC and CUDA). One failed scene never stops a batch, and a node that loses Stash for a while waits and carries on.

---

## Contents

- [Quick start](#quick-start)
- [Setup](#setup)
- [Phash backends](#phash-backends)
- [GPU acceleration](#gpu-acceleration)
- [Running it](#running-it)
- [Images](#images)
- [Running on several machines](#running-on-several-machines)
- [When things fail](#when-things-fail)
- [Configuration reference](#configuration-reference)
- [CLI reference](#cli-reference)
- [Troubleshooting](#troubleshooting)
- [Tools and tests](#tools-and-tests)

---

## Quick start

```bash
git clone https://github.com/Darklyter/StashVideohasherNodeVAAPI.git
cd StashVideohasherNodeVAAPI
pip install -r requirements.txt
cp config.py.example config.py      # then edit it, see Setup below

python phash_videohasher_main.py --health-check                    # everything green?
python phash_videohasher_main.py --once --batch-size 5 --verbose   # small test run
python phash_videohasher_main.py                                   # work through the backlog
```

**You need:**

- Python 3.9 or newer
- FFmpeg **and** FFprobe (set `ffmpeg` / `ffprobe` in `config.py` if they aren't on your PATH)
- For Intel/AMD GPUs: an FFmpeg build with VAAPI, the VA driver for your GPU, and `vainfo`
- For NVIDIA GPUs: an FFmpeg build with NVENC/CUDA

> [!IMPORTANT]
> Generated files are named by **oshash**. In Stash, set the **Generated file naming hash** (Settings → System) to **oshash**, or Stash won't find the sprites and previews this script writes. Scenes whose file has no oshash fingerprint are tagged with the hashing error tag.

---

## Setup

All settings live in `config.py`, which you copy from `config.py.example`. The example is split into numbered sections, listed at its top: the settings you must fill in come first ([1]–[4]: connection, tags, path translations, generated folders, the same as steps 1–4 below), then [5] with the on/off switch for everything a run can make, [6] with the file filters, and the tuning options after that. Git doesn't track `config.py`, so pulling updates never overwrites it. If a setting is left out, its built-in default applies. These settings have no default, and the script won't start without them: `stash_host`, `hashing_tag`, `hashing_error_tag`, `cover_error_tag`, `sprite_path` and `preview_path`.

### 1. Connect to Stash

```python
stash_scheme  = "http"        # "http" or "https"
stash_host    = "127.0.0.1"   # your Stash server
stash_port    = 9999
stash_api_key = None          # Stash → Settings → Security → API Key, if Stash needs auth
```

### 2. Point it at Stash's generated folder

Use the paths **as this machine sees them**:

```python
sprite_path  = "/mnt/stash/generated/vtt"           # {oshash}_sprite.jpg + {oshash}_thumbs.vtt
preview_path = "/mnt/stash/generated/screenshots"   # {oshash}.mp4
marker_path  = "/mnt/stash/generated"               # markers/{oshash}/… (optional: defaults to the folder above preview_path)
```

### 3. Create the tags

Create these tags in Stash and put their IDs here. The ID is in the tag's URL: `/tags/12345` means ID 12345.

```python
hashing_tag       = 12345   # "In Process": a node is working on this scene
hashing_error_tag = 12346   # "Phash Error": phash failed, file missing, or no oshash
cover_error_tag   = 12347   # "Cover Error": cover extraction failed
media_error_tag   = 12348   # "Media Error": sprite or preview failed (optional)
```

The IDs must all be different. Every run checks that they exist in Stash. `media_error_tag` is optional: without it, sprite and preview failures get the phash error tag.

### 4. Translate paths (if the node sees files elsewhere)

If Stash stores a file as `/mnt/storage/…` but this machine mounts it at `/mnt/nas/…`:

```python
translations = [
    {'orig': '/mnt/storage/', 'local': '/mnt/nas/'},
]
```

Only path **prefixes** are translated. To try several mounts for the same Stash path, list several entries with the same `orig`; the first one where the file exists wins.

### 5. Exclude folders (optional)

```python
excluded_paths = ["/mnt/archive/"]   # Stash paths (before translation), skipped in every mode
```

To work on only part of the library instead, use `path_filter` (or `--path-filter` for one run): see [Everyday commands](#everyday-commands).

### 6. Run the health check

```bash
python phash_videohasher_main.py --health-check
```

It checks:

- the Stash connection and tag IDs
- the phash backend
- ffmpeg and ffprobe
- that the output folder of each media type the run makes is writable (for standalone modes, the folders of those modes)
- the temp folder
- a real test encode on your GPU encoder

The same checks run automatically before every normal run, which stops with exit code 1 if any check fails.

---

## Phash backends

Pick one with `phash_backend` in `config.py`.

| | `"binary"` (default) | `"internal"` |
|---|---|---|
| What | [Peolic's videohashes](https://github.com/peolic/videohashes) binary | Pure Python, same algorithm as Stash (goimagehash) |
| Hash | Exactly what Stash computes | Takes frames the same way; matched Stash's stored hashes on the files tested |
| Decode | CPU (runs its own ffmpeg) | CPU, or GPU with VAAPI / CUDA |
| Needs | The binary in `bin/` | `numpy` and `scipy` (in `requirements.txt`) |

**Binary setup:** download it to `bin/videohashes-linux` (Linux) or `bin\videohashes-windows.exe` (Windows), or set `binary` to its path. On Linux, make it executable with `chmod +x bin/videohashes-linux`.

**Internal backend on a GPU:** the GPU decodes frames and the CPU scales them, which gives the same pixels as the binary. With `phash_gpu_scale = True` the GPU scales them as well. That is faster, but hashes can differ by a few bits. Rotated (phone) videos are always scaled on the CPU. After 5 GPU failures in a row, the rest of the run hashes in software. Files with several video streams are hashed in software and don't count as failures.

---

## GPU acceleration

| | Intel / AMD | NVIDIA |
|---|---|---|
| Encoder | VAAPI (found automatically) | NVENC (turn on with `nvenc = True` or `--nvenc`) |
| Frame decode (sprites, internal phash) | VAAPI | CUDA (`cuda_decode`, follows `nvenc` by default) |
| Preview / marker clips | Decoded, scaled and encoded on the GPU | Same, when CUDA decode works |

**How the encoder is chosen.** With the default `hw_priority = "vaapi"`:

1. **VAAPI**, if a working device is found.
2. **NVENC**, if `nvenc = True`.
3. **libx264** (software) otherwise.

With `hw_priority = "nvenc"` and NVENC turned on, NVENC wins over VAAPI.

**VAAPI detection.** At startup the script checks `/dev/dri/renderD*`, then `/dev/dri/card*`. It takes the first device that `vainfo` says can encode H.264, then runs a test encode on it. If that test fails, the run continues without VAAPI.

```bash
python phash_videohasher_main.py --vaapi      # force on: no startup test, aborts if the device can't encode
python phash_videohasher_main.py --novaapi    # force off
python phash_videohasher_main.py --nvenc      # turn on NVENC
python phash_videohasher_main.py --hw-priority nvenc
```

**NVIDIA notes:**

- A failed NVENC test encode fails the health check, and the run stops. There is no automatic switch to software.
- CUDA decode gets a test decode at startup. If that fails, frames are decoded on the CPU and a warning is printed.
- With several NVIDIA GPUs, `cuda_device = N` picks the one CUDA frame decode uses.

**Fallbacks.** A video the GPU can't decode falls back to CPU decode and keeps the same encoder. Rotated (phone) videos are always decoded on the CPU so that they come out upright. Set `hw_decode = False` to keep preview and marker decoding on the CPU.

> In one benchmark of 25 comparable scenes, VAAPI was about 35% faster than NVENC. Your results depend on your GPU, driver and videos, but any GPU beats software.

---

## Running it

### Everyday commands

```bash
python phash_videohasher_main.py                          # loop until no scene needs a phash
python phash_videohasher_main.py --once --batch-size 25   # one batch, then exit (good for cron)
python phash_videohasher_main.py --status                 # backlog, claims and error counts across all nodes
python phash_videohasher_main.py --dry-run --verbose      # show what one batch would do, change nothing
python phash_videohasher_main.py --filemask "JoonMali*"   # only files whose name matches (* and ? only, any case)
python phash_videohasher_main.py --path-filter "Dane Jones"   # only paths containing this text (videos and images)
```

`--path-filter TEXT` limits every mode to videos, galleries and images whose full path (folders included) contains `TEXT`, ignoring case. Repeat it to allow several texts. Unlike `--filemask`, it works for images too, so `--images --path-filter "Dane Jones" --once` tries image work on one studio. With images, matching galleries are found in one query (about 30 s on a 400k-gallery library); after them, images that are in no gallery are searched by path, which makes Stash read every image path and can take several minutes. Galleries match by their own path, so an image whose file name contains the text inside a gallery that doesn't match is not picked.

A run picks scenes that have no phash yet. For each one it makes the phash and the cover, plus whatever is enabled in `config.py`:

| Setting | Default | CLI to force on |
|---|---|---|
| `generate_sprite` | `True` | `--generate-sprite` |
| `generate_preview` | `True` | `--generate-preview` |
| `generate_markers` | `False` | `--generate-markers` |

Marker media are only made for a scene whose phash succeeded in that run.

### Backfill media for scenes that already have a phash

The normal run only touches scenes without a phash. To fill in sprites, previews or marker media for the rest of the library, use the standalone modes:

```bash
python phash_videohasher_main.py --standalone-sprites  --sprite-batch-size 50
python phash_videohasher_main.py --standalone-previews --preview-batch-size 25
python phash_videohasher_main.py --standalone-markers  --marker-batch-size 100   # 100 scenes, with all their markers
python phash_videohasher_main.py --standalone-sprites --standalone-previews --standalone-markers
```

- Each mode scans the library once per run. With `--once`, each mode runs a single batch.
- Scenes are claimed like in a normal run, so several nodes can backfill together.
- Scenes whose file this node can't reach are skipped without an error tag.
- Sprite and preview modes skip scenes with the phash or media error tag, and they honour `--filemask` and `--path-filter`.
- Marker mode honours neither error tags nor `--filemask`, but it does honour `--path-filter`.
- To make only one kind of marker media, add `--marker-preview-only`, `--marker-thumbnail-only` or `--marker-screenshot-only`.

### Stopping

Press **Ctrl+C** once, or send SIGTERM (for example `systemctl stop`). Running ffmpeg jobs stop, claimed scenes are released, nothing is tagged as an error, and partial files are thrown away. Press Ctrl+C a second time to quit immediately. Any scenes left claimed are released by a later run (see [Running on several machines](#running-on-several-machines)).

---

## Images

Nodes can also do Stash's two image tasks (Tasks → Generate → **Image phashes** and **Image thumbnails**) for your images and galleries. Both are off by default; turn them on in `config.py`:

```python
generate_image_phash      = True    # phash for images that have none
generate_image_thumbnails = True    # 640 px thumbnails for images larger than 640 px
```

```bash
python phash_videohasher_main.py                          # normal run: scenes and images (see image_order)
python phash_videohasher_main.py --images                 # images only
python phash_videohasher_main.py --images --once --image-batch-size 5 --verbose   # a small test
python phash_videohasher_main.py --images --path-filter "Dane Jones" --once --verbose   # test on one studio
```

The node prints a line when it starts each gallery (with the zip or folder name and the number of image files) and one when it finishes it. With `--verbose` there is also a progress bar over the batch's images, showing the current gallery's count.

**Normal runs** mix images with scenes according to `image_order` (or `--image-order`):

| `image_order` | What a normal run does |
|---|---|
| `"alternate"` (default) | One image batch after every scene batch, so new videos never wait behind a big image backlog |
| `"after"` | Image batches only once no scene needs work |

In both modes, once the scenes run out, the node checks for new scenes before every image batch and does them first.

With `--once`, a run does one scene batch, plus one image batch in `alternate` mode. `--retry-errors` and `--filemask` runs are scenes only.

**How it works.**

- **Finding work.** Stash can't filter images by "has no phash", so each node reads the library page by page in id order, starting at a random place. A page of 1,000 images takes about 0.2 s, so a full pass over a big library takes a few hours of queries. With `--path-filter`, the node instead lists the matching galleries (one query) and then searches images outside galleries by path.
- **Galleries are the unit of work.** The node tags the gallery "In Process" (one write for all its images), reads its images straight out of the zip (or the folder) over the network, and stores the results in a few batched requests. Images that are in no gallery are done in small groups without a claim.
- **Workers.** Hashing runs in worker processes: CPU cores − 1 by default, at most one per 1.5 GB of available memory (`image_workers` to set it). Images over 40 MP count as two or more workers while they run, so a gallery of 100 MP photos can't run the machine out of memory.
- **Same results as Stash.** By default the phash comes from a small Go helper that runs Stash's own code: identical to Stash's on all 231 images Stash hashed itself (0.7–108 MP). Where the helper can't run, a Python version that follows Stash's decoder step for step is used: 230 identical, 1 off by 2 bits (see below). Thumbnails go where Stash looks for them, `<generated>/thumbnails/<md5[0:2]>/<md5[2:4]>/<md5>_640.jpg`, at JPEG quality 70 with metadata stripped, like Stash's own. GIFs and animated WebPs get no thumbnail, as in Stash. Stash doesn't record which WebPs are animated, so each run reads an animated WebP's file again to find out (its phash is stored the first time).
- **Failures.** An image whose phash fails gets `hashing_error_tag`, and one whose thumbnail fails gets `media_error_tag`. Each goes on the image, not the gallery, so one bad file doesn't flag a whole set.
- **Disk space.** Thumbnails average about 30 KB, so a library of tens of millions of images needs over a terabyte for them, in Stash's `thumbnails` folder (which can be moved to another disk on the Stash machine; point `image_thumbnail_path` at it). Before each image batch, and once a minute during one, the node checks the free space where thumbnails go. Below `image_thumbnail_min_free_gb` (default 20 GB) it stops making thumbnails for the rest of the run, says so once, and carries on with phashes. A write that fails because the disk is full stops thumbnails the same way, and the image is not error-tagged. The check reads the free space the mount reports: over SMB that is usually the disk at the root of the share, so if the thumbnails folder is a different disk mounted below it, the number is for the wrong disk (the full-disk stop still works).

**Exact hashes: the Go helper.** The Python hash gets about 1 image in 300 2 bits off Stash v0.32's. The cause is Go's own JPEG decoder, which changed after Go 1.25: the Python hash matches the newer decoder, and Stash v0.32 was built with Go 1.25.9. That doesn't matter for finding duplicates (Stash treats hashes up to about 8 bits apart as matches), but by default (`image_phash_backend = "auto"`) nodes use the Go helper wherever it runs, which gives hashes identical to Stash's. It is also about 3 times faster: on sloth, 0.8 s per image instead of 2.6 s for 26 MP photos, and 0.017 s instead of 0.055 s for 0.5 MP ones. The helper is `tools/imagephash`, a small Go program that runs Stash's own decoding and hashing code. It is built with the same Go version as your Stash release, because the decoder changed between Go versions: built with Go 1.25.9, it matched all 231 reference images from Stash v0.32.0. Builds for Linux and Windows on x86-64 ship in `bin/`, so there's nothing to install. On other machines (macOS, ARM), `"auto"` uses the Python hash; the startup health check says which one a node uses. To build it yourself, for another platform or another Stash release, use any Go 1.21 or newer (the right toolchain is downloaded automatically):

```bash
sh tools/imagephash/build.sh      # writes bin/imagephash-linux and bin/imagephash-windows.exe
```

`image_phash_backend = "go"` requires the helper (the health check fails without it), and `"python"` never uses it. Images Go can't decode (Stash converts those with ffmpeg) are hashed the Python way instead. Thumbnails are still made in Python, since Stash makes them with vips or ffmpeg, not Go. For a different Stash release, build with its Go version (from its `docker/compiler/Dockerfile`): `GO_TOOLCHAIN=go1.27.4 sh tools/imagephash/build.sh`. Stash's development branch already uses Go 1.27, so a future Stash release may itself hash about 1 JPEG in 300 2 bits differently from v0.32.

`image_fast_decode = True` hashes JPEGs from a 1/8-size decode: about 25 times faster on large photos, but about 1 in 10 hashes then differ from Stash's by 2–4 bits. That's fine for finding duplicates, but those hashes aren't identical to Stash's. It is a Python-only mode, so with `"auto"` it switches the node to the Python hash.

> [!NOTE]
> A full pass reads every image once. On a library of tens of millions of images that is tens of terabytes, so the network link to your storage usually sets the pace, not the CPU. `path_filter` (any text in the path) or `image_paths` (path prefixes) limits the work to part of the library.

---

## Running on several machines

Start the script on as many machines as you like, all pointing at the same Stash:

1. Each node picks a **random page** of scenes that still need work. Scenes already tagged "In Process" are left out.
2. A worker tags its scene **"In Process"** when it starts. If another node got there first, the scene is skipped.
3. When the scene is done, or fails, the tag is removed.

Two nodes can still grab the same scene in a very small window, but the random pages make that rare.

**Stale claims.** A node that dies (power loss, `kill -9`) leaves its scenes tagged "In Process". At startup, every node releases claims older than `stale_claim_hours` (default 6 hours, judged by the scene's last update in Stash). A node that is still working refreshes its own claims every 90 minutes, so a long job is never mistaken for an abandoned one. Set it to `0` to turn this off and release claims by hand with `--clear-hashing-tags`.

Use the same `stale_claim_hours` on every node. A node refreshes its claims on its own setting, but other nodes judge them by theirs: a node with `0` never refreshes, so a node with `6` would release its long jobs, and a node with a shorter setting can release claims that a node with a longer one has not refreshed yet.

**If Stash goes away.** Requests time out instead of hanging. Temporary errors, including "database is locked", are retried. Between batches the node waits (10 s, doubling up to 5 min) and tries again. After 10 failures in a row it gives up with exit code 1.

---

## When things fail

**One failure never stops the batch.** Each scene is handled on its own:

| What failed | What happens |
|---|---|
| Phash, missing file, or no oshash | Tagged with `hashing_error_tag` |
| Cover | Tagged with `cover_error_tag` |
| Sprite or preview | Tagged with `media_error_tag` (or `hashing_error_tag` if unset) |
| Marker media | Not tagged: logged and retried on the next run |
| Image phash | The image gets `hashing_error_tag` |
| Image thumbnail | The image gets `media_error_tag` (or `hashing_error_tag` if unset) |

- Every failure is written to `error_log.txt` (`error_log_path`). The log rotates to `.1` when it passes 10 MB (`error_log_max_mb`).
- A scene that fails is not retried within the same run.
- Scenes with an error tag are skipped until you deal with them. Either command below respects `--filemask`, `--path-filter` and `excluded_paths`:

```bash
python phash_videohasher_main.py --retry-errors       # clear the tags batch by batch and process those scenes again
python phash_videohasher_main.py --clear-error-tags   # only remove the tags, so normal runs pick the scenes up
```

Every ffmpeg command and every Stash request has its own timeout. A scene still running after 10 minutes prints a "still running" notice (after 5 minutes for a standalone marker). That notice is not a failure.

At the end of a run you get a total, for example `📈 Run total: 24 succeeded, 1 failed in 1 batch(es), 6m 12s`.

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Finished, with at least one success or nothing to do |
| `1` | See the list below |
| `130` | Stopped with Ctrl+C or SIGTERM |

The script exits with code `1` when:

- everything it attempted failed (for example, a mount is missing)
- a health check or tag check failed
- `config.py` lacks a required setting
- a batch size or `--max-workers` below 1 was given
- Stash stayed unreachable
- you declined a confirmation

---

## Configuration reference

Every option, with its default, is in [`config.py.example`](config.py.example). The ones you're most likely to change:

<details>
<summary><b>Processing and resources</b></summary>

| Setting | Default | |
|---|---|---|
| `per_page` | `25` | Scenes per batch (`--batch-size`) |
| `max_workers` | `4` | Scenes processed at once, and ffmpeg jobs per scene (`--max-workers`) |
| `max_ffmpeg_procs` | `0` | Cap on ffmpeg processes across all threads (0 = none; the uncapped peak is max_workers × max_workers) |
| `low_memory_mb` | `None` | Below this much free memory, ffmpeg jobs start one at a time, and below half of it each start pauses for up to 2 minutes. `None` = 10% of RAM (1–4 GB), `0` = off. Linux only |
| `batch_sleep` | `5` | Seconds between batches (`--batch-sleep`) |
| `stale_claim_hours` | `6` | Release "In Process" claims older than this at startup (0 = never) |

</details>

<details>
<summary><b>Which files</b></summary>

| Setting | Default | |
|---|---|---|
| `excluded_paths` | `[]` | Stash path prefixes skipped in every mode, videos and images |
| `path_filter` | `None` | Only videos, galleries and images whose path contains this text, any case; a list for several (`--path-filter`) |
| `filemask` | `None` | Only video files whose name matches a `*`/`?` pattern, any case; videos only (`--filemask`) |
| `image_paths` | `[]` | Only images under these Stash path prefixes (`[]` = all) |

</details>

<details>
<summary><b>Sprites and previews</b></summary>

| Setting | Default | |
|---|---|---|
| `generate_sprite` | `True` | 9×9 sprite (160 px tiles) + VTT |
| `sprite_fast_seek` | `False` | For long videos (frames more than 10 s apart), grab sprite frames from keyframes: much faster without GPU decode, but a tile can be up to one keyframe interval late. No effect with CUDA decode |
| `generate_preview` | `True` | 640 px wide preview |
| `preview_clips` | `15` | Number of clips |
| `preview_clip_length` | `1` | Seconds per clip |
| `preview_skip_seconds` | `15` | Skip the intro (short videos get a single clip from the start) |
| `preview_audio` | `False` | Keep the audio |

</details>

<details>
<summary><b>Markers</b></summary>

| Setting | Default | |
|---|---|---|
| `generate_markers` | `False` | Make marker media during normal runs |
| `marker_preview_enabled` | `True` | `{seconds}.mp4` clip (640 px, no audio) |
| `marker_thumbnail_enabled` | `True` | `{seconds}.webp` animation |
| `marker_screenshot_enabled` | `True` | `{seconds}.jpg` frame |
| `marker_preview_duration` | `20` | MP4 length in seconds |
| `marker_thumbnail_duration` | `5` | WebP length in seconds |
| `marker_thumbnail_fps` | `12` | WebP frame rate |
| `marker_batch_size` | `50` | Scenes per batch in `--standalone-markers` (all their markers included) |

Files go to `{marker_path}/markers/{oshash}/{seconds}.{mp4,webp,jpg}`, where `{seconds}` is the marker time in whole seconds.

</details>

<details>
<summary><b>Images</b></summary>

| Setting | Default | |
|---|---|---|
| `generate_image_phash` | `False` | Phash for images without one |
| `generate_image_thumbnails` | `False` | 640 px thumbnails for images larger than 640 px |
| `image_order` | `"alternate"` | Normal runs: `"alternate"` = an image batch after every scene batch, `"after"` = images once no scenes are left |
| `image_paths` | `[]` | Only images under these Stash path prefixes (`[]` = all); `excluded_paths` apply too |
| `image_batch_size` | `20` | Galleries per image batch |
| `image_discovery` | `"auto"` | `"auto"` = when phashes are on, Stash's SQL query lists the images with no phash (seconds at any progress), else a scan; `"scan"` = read every image (slow once most are done, but also finds images missing only a thumbnail) |
| `image_workers` | `None` | Worker processes; `None` = CPU cores − 1, at most one per 1.5 GB of available memory |
| `image_thumbnail_stage` | `False` | Write thumbnails to a local stage and move them to the share in folder order (each folder read once for all its new thumbnails). With phashes on, a phash is stored only once its thumbnail is on the share |
| `image_thumbnail_stage_path` | `None` | The local stage folder; `None` = `thumbnail-stage/` in the project |
| `image_thumbnail_stage_gb` | `20` | Move when this much is staged |
| `image_thumbnail_stage_minutes` | `60` | With phashes on, also move when the oldest staged gallery is this old |
| `image_thumbnail_move_threads` | `8` | Folders moved at the same time |
| `image_thumbnail_todo` | `True` | Thumbnail-only runs work from the to-do list (`--find-missing-thumbnails`) when there is one |
| `image_thumbnail_todo_path` | `None` | The to-do list folder; `None` = `thumbnail-todo/` beside `image_thumbnail_path` |
| `image_thumbnail_sweep_threads` | `16` | Folders listed at the same time by `--find-missing-thumbnails` |
| `image_timings` | `False` | Add each gallery's average ms per image for reading, phash, thumbnail and writing to its log line (`--image-timings`) |
| `image_phash_backend` | `"auto"` | `"auto"` = the Go helper where it runs (hashes identical to Stash's, about 3× faster), else Python; `"go"` or `"python"` to force one |
| `image_phash_go_binary` | `./bin/imagephash-linux` | The Go helper (`.\bin\imagephash-windows.exe` on Windows) |
| `image_fast_decode` | `False` | JPEG phash from a 1/8-size decode: much faster, about 1 in 10 hashes 2–4 bits off Stash's (`"python"` backend only) |
| `image_thumbnail_path` | `<generated>/thumbnails` | Stash's thumbnails folder; defaults to `thumbnails/` beside `preview_path` |
| `image_thumbnail_min_free_gb` | `20` | Stop thumbnails for the rest of the run when that disk has less free space than this (0 = no check); phashes continue |

</details>

<details>
<summary><b>Hardware</b></summary>

| Setting | Default | |
|---|---|---|
| `vaapi` | `True` | Use VAAPI when a working device is found |
| `nvenc` | `False` | Use NVIDIA NVENC |
| `hw_priority` | `"vaapi"` | Which wins when both are available |
| `hw_decode` | `True` | GPU decode for preview and marker clips |
| `cuda_decode` | `None` | CUDA frame decode (`None` = follow `nvenc`); ignored while VAAPI is in use |
| `cuda_device` | `None` | NVIDIA GPU index for CUDA frame decode (`None` = first) |
| `phash_gpu_scale` | `False` | Internal backend: scale frames on the GPU too |

</details>

---

## CLI reference

```text
Basic options
  --batch-size N            Scenes per batch (default: 25)
  --max-workers N           Scenes processed at once (default: 4)
  --batch-sleep N           Seconds between batches (default: 5, 0 = none)
  --once                    One batch, then exit
  --dry-run                 Show what would happen; change nothing
  --verbose                 Progress bars and more detail
  --debug                   Also print ffmpeg commands and timings
  --filemask PATTERN        Only files whose name matches (* and ? only, any case); not used by --standalone-markers
  --path-filter TEXT        Only videos, galleries and images whose path contains TEXT (any case); repeatable
  --version                 Print the version

Normal runs (scenes without a phash)
  --generate-sprite         Force sprites on
  --generate-preview        Force previews on
  --generate-markers        Force marker media on

Standalone backfill (any scene missing the media)
  --standalone-sprites      --sprite-batch-size N   (default: 25)
  --standalone-previews     --preview-batch-size N  (default: 25)
  --standalone-markers      --marker-batch-size N   (scenes, default: 50)
  --marker-preview-only     Only MP4 clips
  --marker-thumbnail-only   Only WebP animations
  --marker-screenshot-only  Only JPG screenshots

Images (normal runs include them when enabled)
  --images                  Images only: phash and/or thumbnails, as enabled
  --generate-image-phash    Force image phashes on
  --[no-]generate-image-thumbnails  Force image thumbnails on (or off)
  --image-order {alternate,after}
  --image-batch-size N      Galleries per image batch (default: 20)
  --image-workers N         Image worker processes (default: CPU cores - 1, limited by memory)
  --[no-]generate-image-phash  Force image phashes on (or off)
  --[no-]image-thumbnail-stage Stage thumbnails locally and move them in folder order
  --image-thumbnail-stage-gb N / --image-thumbnail-stage-minutes N  When to move
  --find-missing-thumbnails  Make the thumbnail to-do list and exit
  --image-timings           Show ms per image for each step in the gallery lines

Hardware
  --vaapi / --novaapi       Force VAAPI on or off
  --nvenc                   Turn on NVIDIA NVENC
  --hw-priority {vaapi,nvenc}

Utilities
  --health-check            Check the setup and exit
  --status                  Backlog, claims and error counts across all nodes (galleries and images too, when enabled)
  --retry-errors            Process scenes with an error tag again (scenes only)
  --clear-error-tags        Remove the error tags and exit (from images too, when image work is enabled)
  --clear-hashing-tags      Remove every "In Process" tag and exit, galleries included when image work is enabled
                            (asks for 'yes' in a terminal; stop all nodes first)
```

---

## Troubleshooting

**VAAPI isn't used.** Run `--health-check` and `vainfo`. You need the VA driver for your GPU, an FFmpeg build with VAAPI, and read/write access to `/dev/dri/renderD*`. A device that can only decode is skipped; the script needs one that can encode H.264.

<details>
<summary>Installing VAAPI drivers on Ubuntu</summary>

| Hardware | Install |
|---|---|
| Intel, Broadwell and newer | `sudo apt install intel-media-va-driver vainfo` (or `intel-media-va-driver-non-free` for more codecs), see [intel/media-driver](https://github.com/intel/media-driver) |
| Intel, Haswell and older | `sudo apt install i965-va-driver vainfo` |
| AMD | `sudo apt install mesa-va-drivers vainfo` plus the AMDGPU firmware |

More help: the [FFmpeg VAAPI guide](https://trac.ffmpeg.org/wiki/Hardware/VAAPI) and the [Ubuntu hardware video acceleration wiki](https://help.ubuntu.com/community/HardwareVideoAcceleration).

</details>

**Error tags piling up.** Look in `error_log.txt` for the reason and fix it (a wrong path translation is the usual one: the message names both the Stash path and the local path). Then run `--retry-errors`.

**Scenes stuck "In Process".** They are released automatically after `stale_claim_hours`. To release them now, stop every node and run `--clear-hashing-tags`. That also releases scenes that running nodes are working on.

**Slow sprites on long videos.** Set `sprite_fast_seek = True`.

**Running out of memory.** Lower `max_workers`, or set `max_ffmpeg_procs`. On Linux the low-memory brake (`low_memory_mb`) also slows things down by itself when memory runs short.

**Leftover temp files.** Temp files go in `.tmp/<hostname>-<pid>/` in the project folder, and they're removed when the run ends, including after Ctrl+C. On Linux, folders left behind by a hard kill are removed by the next run on the same machine.

---

## Tools and tests

**Compare phash methods.** `tools/phash_compare.py` is read-only. It hashes a sample of your library with every method this machine supports and compares the results with the phashes Stash already has:

```bash
python tools/phash_compare.py select --out sample.json
python tools/phash_compare.py run --ids sample.json --out results.jsonl
python tools/phash_compare.py report results.jsonl
```

**Check the image phash.** `tools/image_phash_compare.py` is read-only too. It hashes images that Stash has already hashed (Tasks → Generate → Image phashes) and reports how many match:

```bash
python tools/image_phash_compare.py --limit 0 --thumbnails     # every image with a phash, thumbnail sizes too
python tools/image_phash_compare.py --path /data/galleries --fast
python tools/image_phash_compare.py --go                       # the Go helper too, with the time each way takes
```

**Run the tests.** The tests need pytest and a `config.py` on the import path (a copy of `config.py.example` will do). Tests that need real ffmpeg or a VAAPI device skip themselves when those aren't available.

```bash
python -m pytest tests
```

For how the code fits together, see [ARCHITECTURE.md](ARCHITECTURE.md). For release notes, see [CHANGELOG.md](CHANGELOG.md).

---

## License and credits

MIT, see [LICENSE](LICENSE).

- [Stash](https://github.com/stashapp/stash), the media organizer this was built for
- [goimagehash](https://github.com/corona10/goimagehash), the perceptual hash algorithm the internal backend and the image phash implement, and that the Go image helper runs
- [Peolic's videohashes](https://github.com/peolic/videohashes), the default phash binary
- Everyone who filed bugs and tested fixes

> **Pro tip:** run it on a few machines at once with `--batch-size 50` and let it chew through your backlog overnight.
