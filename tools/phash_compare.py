#!/usr/bin/env python3
"""
tools/phash_compare.py

Read-only comparison of phash methods. Nothing is written to Stash or to the
generated folders: videos are only read and hashed. Needs numpy and scipy (the
internal backend is imported at load), whichever methods are compared.

  select  pick a codec/resolution-balanced sample of scenes that already have a phash
  run     hash every sampled scene with every method available on this machine
  report  summarise one or more result files
  export  print a compact one-line-per-scene dump, for moving results between machines

Methods:
  binary            the videohashes binary (baseline)
  cpu               internal backend, software decode and scale
  vaapi-cpuscale    internal, VAAPI decode, CPU scale
  vaapi-gpuscale    internal, VAAPI decode, GPU scale
  cudaN-cpuscale    internal, CUDA decode on GPU N, CPU scale
  cudaN-gpuscale    internal, CUDA decode on GPU N, GPU scale

Example:
  python tools/phash_compare.py select --out sample.json
  python tools/phash_compare.py run --ids sample.json --out results.jsonl
  python tools/phash_compare.py report results.jsonl
"""

import argparse
import collections
import json
import os
import random
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from helpers import ffmpeg_utils  # noqa: E402
from helpers.paths import translate_path  # noqa: E402
from helpers import phash_generator  # noqa: E402
from helpers.phash_generator import compute_phash  # noqa: E402
from helpers.stash_utils import stash  # noqa: E402
from helpers.vaapi_utils import vaapi_available  # noqa: E402

FRAGMENT = "id files { path video_codec width height duration bit_rate fingerprints { type value } }"


def _file_info(scene):
    files = scene.get('files') or []
    if not files:
        return None
    f = files[0]
    phash = next((fp['value'] for fp in f.get('fingerprints') or [] if fp['type'].lower() == 'phash'), None)
    return {
        'id': str(scene['id']), 'path': f['path'], 'codec': f.get('video_codec'),
        'width': f.get('width'), 'height': f.get('height'), 'duration': f.get('duration'),
        'stored_phash': phash,
    }


def _bucket(height):
    for limit, name in ((480, 'sd'), (720, '720'), (1080, '1080')):
        if (height or 0) <= limit:
            return name
    return 'uhd'


def cmd_select(args):
    rng = random.Random(args.seed)
    total, _ = stash.find_scenes(f={"phash": {"value": "", "modifier": "NOT_NULL"}},
                                 filter={"per_page": 1}, fragment="id", get_count=True)
    pages = max(1, total // args.page_size)
    groups = collections.defaultdict(list)
    seen = set()
    for page in rng.sample(range(1, pages + 1), min(args.pages, pages)):
        scenes = stash.find_scenes(f={"phash": {"value": "", "modifier": "NOT_NULL"}},
                                   filter={"per_page": args.page_size, "page": page, "sort": "id", "direction": "ASC"},
                                   fragment=FRAGMENT)
        for scene in scenes:
            info = _file_info(scene)
            if not info or info['id'] in seen or not info['stored_phash']:
                continue
            if (info['duration'] or 0) < 30 or not os.path.exists(translate_path(info['path'])):
                continue
            seen.add(info['id'])
            groups[(info['codec'], _bucket(info['height']))].append(info)
    for members in groups.values():
        rng.shuffle(members)
    picked = []
    while len(picked) < args.count and any(groups.values()):
        for key in sorted(groups, key=str):
            if groups[key] and len(picked) < args.count:
                picked.append(groups[key].pop())
    summary = collections.Counter((p['codec'], _bucket(p['height'])) for p in picked)
    with open(args.out, 'w') as fh:
        json.dump([p['id'] for p in picked], fh)
    print(f"Selected {len(picked)} scenes from {len(seen)} candidates ({total} scenes have a phash) -> {args.out}")
    for key, n in sorted(summary.items(), key=str):
        print(f"  {key[0]:>10} {key[1]:>5}: {n}")


def _cuda_devices():
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=index,name', '--format=csv,noheader'],
                             capture_output=True, text=True, timeout=20)
        if out.returncode != 0:
            return []
        return [tuple(part.strip() for part in line.split(',', 1)) for line in out.stdout.strip().splitlines() if line.strip()]
    except Exception:
        return []


def _available_methods():
    methods = collections.OrderedDict()
    methods['binary'] = None
    methods['cpu'] = dict(hw='cpu')
    hardware = {}
    ok, device = vaapi_available()
    if ok:
        hardware['vaapi'] = device
        methods['vaapi-cpuscale'] = dict(hw='vaapi', device=device, gpu_scale=False)
        methods['vaapi-gpuscale'] = dict(hw='vaapi', device=device, gpu_scale=True)
    for index, name in _cuda_devices():
        hardware[f'cuda{index}'] = name
        methods[f'cuda{index}-cpuscale'] = dict(hw='cuda', device=index, gpu_scale=False)
        methods[f'cuda{index}-gpuscale'] = dict(hw='cuda', device=index, gpu_scale=True)
    return methods, hardware


def _hash_with(method, kwargs, path):
    if method == 'binary':
        proc = ffmpeg_utils.run([config.binary, '-json', path], timeout=900)
        return json.loads(proc.stdout.decode('utf-8'))['phash'].rjust(16, '0')
    hw = kwargs.get('hw')
    if hw and hw != 'cpu':
        # Each GPU method is measured on its own: an earlier file's failures
        # must not switch this one to software (the run-wide latch).
        phash_generator._gpu_failures = 0
        phash_generator._gpu_disabled = False
    phash_generator.last_decoder = None
    value = compute_phash(path, **kwargs)['phash']
    if hw and hw != 'cpu' and phash_generator.last_decoder != hw:
        # compute_phash fell back to software: that is not a result of this method
        raise RuntimeError(f"{hw} decode failed; the phash came from software decode")
    return value


def cmd_run(args):
    methods, hardware = _available_methods()
    if args.methods:
        wanted = args.methods.split(',')
        methods = collections.OrderedDict((m, methods[m]) for m in wanted if m in methods)
    ids = json.load(open(args.ids))
    if args.limit:
        ids = ids[:args.limit]
    done = set()
    if os.path.exists(args.out):
        for line in open(args.out):
            rec = json.loads(line)
            if rec.get('type') == 'scene':
                done.add(rec['id'])
    ffmpeg_version = subprocess.run([config.ffmpeg, '-version'], capture_output=True, text=True).stdout.splitlines()[0]
    host = socket.gethostname()
    with open(args.out, 'a') as out:
        out.write(json.dumps({'type': 'header', 'host': host, 'ffmpeg': ffmpeg_version, 'hardware': hardware,
                              'methods': list(methods), 'cpus': os.cpu_count(), 'started': time.time()}) + "\n")
        out.flush()
        names = list(methods)
        for n, scene_id in enumerate(ids):
            if str(scene_id) in done or ffmpeg_utils.shutdown_event.is_set():
                continue
            scene = stash.find_scene(scene_id, fragment=FRAGMENT)
            info = _file_info(scene) if scene else None
            if not info:
                continue
            path = translate_path(info.pop('path'))
            rec = dict(type='scene', host=host, **info, results={})
            if not os.path.exists(path):
                rec['error'] = 'file not found on this machine'
            else:
                # Rotate the order so no method always pays the cold file-cache cost
                order = names[n % len(names):] + names[:n % len(names)]
                rec['order'] = order
                for method in order:
                    start = time.time()
                    try:
                        value = _hash_with(method, methods[method], path)
                        rec['results'][method] = {'phash': value, 'seconds': round(time.time() - start, 3)}
                    except Exception as e:
                        rec['results'][method] = {'error': ffmpeg_utils.error_detail(e)[:300],
                                                  'seconds': round(time.time() - start, 3)}
            out.write(json.dumps(rec) + "\n")
            out.flush()
            ref = rec['results'].get('binary', {}).get('phash')
            line = ' '.join(
                f"{m}={'ERR' if 'error' in r else _distance(ref, r['phash'])}/{r['seconds']:.1f}s"
                for m, r in rec['results'].items())
            print(f"[{n + 1}/{len(ids)}] {scene_id} {info['codec']} {info['height']}p  {line}", flush=True)
    print("done", flush=True)


def _distance(a, b):
    if not a or not b:
        return None
    return bin(int(a, 16) ^ int(b, 16)).count('1')


def cmd_report(args):
    for path in args.files:
        header, scenes = None, []
        for line in open(path):
            rec = json.loads(line)
            if rec.get('type') == 'header':
                header = header or rec
            elif rec.get('type') == 'scene':
                scenes.append(rec)
        usable = [s for s in scenes if s.get('results')]
        print(f"\n=== {header['host']} — {header['ffmpeg'][:40]} — {header['cpus']} threads — {json.dumps(header['hardware'])}")
        print(f"scenes hashed: {len(usable)} (not found here: {len(scenes) - len(usable)})")
        stored_vs_binary = collections.Counter()
        for s in usable:
            ref = s['results'].get('binary', {}).get('phash')
            d = _distance(ref, s.get('stored_phash'))
            stored_vs_binary['n/a' if d is None else d] += 1
        print(f"binary here vs phash stored in Stash, distance -> count: {dict(sorted(stored_vs_binary.items(), key=str))}")
        print(f"{'method':<16} {'ok':>4} {'err':>4} {'=binary':>8} {'<=2':>5} {'<=4':>5} {'max':>4} {'mean s':>7} {'median s':>9} {'total s':>8}")
        methods = [m for m in header['methods']]
        for m in methods:
            rows = [s['results'][m] for s in usable if m in s['results']]
            good = [r for r in rows if 'phash' in r]
            dists = []
            for s in usable:
                r = s['results'].get(m, {})
                d = _distance(s['results'].get('binary', {}).get('phash'), r.get('phash'))
                if d is not None:
                    dists.append(d)
            secs = sorted(r['seconds'] for r in good)
            if not secs:
                print(f"{m:<16} {0:>4} {len(rows):>4}")
                continue
            print(f"{m:<16} {len(good):>4} {len(rows) - len(good):>4} {sum(d == 0 for d in dists):>8} "
                  f"{sum(d <= 2 for d in dists):>5} {sum(d <= 4 for d in dists):>5} {max(dists) if dists else '-':>4} "
                  f"{sum(secs) / len(secs):>7.2f} {secs[len(secs) // 2]:>9.2f} {sum(secs):>8.0f}")
        if args.details:
            for s in usable:
                ref = s['results'].get('binary', {}).get('phash')
                diffs = {m: _distance(ref, r.get('phash')) for m, r in s['results'].items() if m != 'binary'}
                errors = {m: r['error'][:80] for m, r in s['results'].items() if 'error' in r}
                if any(d for d in diffs.values()) or errors:
                    print(f"  scene {s['id']} {s['codec']} {s['width']}x{s['height']}: {diffs} {errors or ''}")


def cmd_export(args):
    """Compact one-line-per-scene dump, for sending results between machines."""
    for line in open(args.file):
        rec = json.loads(line)
        if rec.get('type') == 'header':
            print('#' + json.dumps({k: rec[k] for k in ('host', 'ffmpeg', 'hardware', 'cpus')}))
        elif rec.get('type') == 'scene':
            parts = [f"{m}={r.get('phash', 'ERR')}:{r['seconds']}" for m, r in sorted(rec.get('results', {}).items())]
            print(f"{rec['id']} {rec.get('error', '').replace(' ', '_')} " + ' '.join(parts))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('select')
    p.add_argument('--count', type=int, default=110)
    p.add_argument('--pages', type=int, default=30)
    p.add_argument('--page-size', type=int, default=200)
    p.add_argument('--seed', type=int, default=1)
    p.add_argument('--out', required=True)
    p.set_defaults(func=cmd_select)
    p = sub.add_parser('run')
    p.add_argument('--ids', required=True)
    p.add_argument('--out', required=True)
    p.add_argument('--methods', help="comma-separated subset (default: everything this machine supports)")
    p.add_argument('--limit', type=int)
    p.set_defaults(func=cmd_run)
    p = sub.add_parser('report')
    p.add_argument('files', nargs='+')
    p.add_argument('--details', action='store_true')
    p.set_defaults(func=cmd_report)
    p = sub.add_parser('export')
    p.add_argument('file')
    p.set_defaults(func=cmd_export)
    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
