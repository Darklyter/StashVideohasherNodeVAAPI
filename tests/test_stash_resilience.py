"""
Batch 1: Stash problems must not hang or kill a node.
- every Stash request has a timeout; temporary errors are retried
- the main loops back off and continue after Stash errors
- each scene's real result is recorded (no fake per-scene timeout)
- a failed claim/release never turns into a crash or a wrong result
- --dry-run does a single batch
"""

import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

import config
import phash_videohasher_main as main_mod
from helpers import ffmpeg_utils, scene_processor, stash_utils


class _FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code, self.reason, self._payload = status, "x", payload or {"data": {"ok": 1}}

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, outcomes):
        self.outcomes, self.calls = list(outcomes), []

    def request(self, method, url, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class _FakeBase:
    """Mimics stashapi's GQLWrapper: _GQL posts through self.s and hands the response on."""
    def __init__(self, session):
        self.s = session

    def _GQL(self, query, variables={}):
        return self._handle_GQL_response(self.s.request("POST", "http://stash/graphql"))

    def _handle_GQL_response(self, response):
        if response.status_code != 200:
            raise Exception(f"{response.status_code} query failed")
        return response.json()["data"]


def _client(outcomes):
    session = _FakeSession(outcomes)
    return stash_utils._resilient_interface_class(_FakeBase)(session), session


class TestStashRequests(unittest.TestCase):
    def setUp(self):
        p = patch.object(stash_utils, "STASH_RETRY_DELAYS", (0, 0, 0, 0))
        p.start()
        self.addCleanup(p.stop)

    def test_timeout_is_always_set(self):
        client, session = _client([_FakeResponse()])
        client._GQL("query")
        self.assertEqual(session.calls[0]["timeout"], stash_utils.STASH_TIMEOUT)

    def test_connection_errors_are_retried(self):
        client, session = _client([requests.exceptions.ConnectionError("restarting"),
                                   requests.exceptions.ReadTimeout("slow"), _FakeResponse()])
        self.assertEqual(client._GQL("query"), {"ok": 1})
        self.assertEqual(len(session.calls), 3)

    def test_database_locked_and_5xx_are_retried(self):
        locked = _FakeResponse(200, {"errors": [{"message": "database is locked"}], "data": None})
        client, session = _client([locked, _FakeResponse(502), _FakeResponse()])
        self.assertEqual(client._GQL("query"), {"ok": 1})
        self.assertEqual(len(session.calls), 3)

    def test_real_errors_are_not_retried(self):
        client, session = _client([_FakeResponse(400), _FakeResponse()])
        with self.assertRaises(Exception):
            client._GQL("query")
        self.assertEqual(len(session.calls), 1)

    def test_gives_up_after_all_attempts(self):
        client, session = _client([requests.exceptions.ConnectionError("down")] * 5)
        with self.assertRaises(requests.exceptions.ConnectionError):
            client._GQL("query")
        self.assertEqual(len(session.calls), 5)

    def test_hanging_server_times_out(self):
        """A real request to a server that accepts but never answers must not hang."""
        import socket
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/graphql"

        class Base:
            def __init__(self):
                self.s = requests.session()

            def _GQL(self, query, variables={}):
                return self.s.post(url, json={"query": query})

        client = stash_utils._resilient_interface_class(Base)()
        start = time.time()
        with patch.object(stash_utils, "STASH_TIMEOUT", (1, 1)), \
             patch.object(stash_utils, "STASH_RETRY_DELAYS", ()):
            with self.assertRaises(requests.exceptions.Timeout):
                client._GQL("query")
        self.assertLess(time.time() - start, 10)


def _args(**kw):
    defaults = dict(retry_errors=False)
    defaults.update(kw)
    return MagicMock(**defaults)


class TestMainLoopSurvivesStash(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(main_mod.StashOutage, "FIRST_WAIT", 0),
                  patch.object(main_mod.ffmpeg_utils, "clean_tmp"),
                  patch.object(config, "batch_sleep", 0),
                  patch.object(config, "once", False),
                  patch.object(config, "dry_run", False),
                  patch.object(main_mod, "release_stale_claims", return_value=[])):
            p.start()
            self.addCleanup(p.stop)
        ffmpeg_utils.shutdown_event.clear()

    def test_transient_error_is_survived(self):
        counts = MagicMock(side_effect=[ConnectionError("Stash restarting"), 0])
        with patch.object(main_mod, "get_total_scene_count", counts):
            code = main_mod.run_scenes(_args(), False, None)
        self.assertEqual(code, 0)
        self.assertEqual(counts.call_count, 2)

    def test_gives_up_after_repeated_errors(self):
        counts = MagicMock(side_effect=ConnectionError("down"))
        with patch.object(main_mod, "get_total_scene_count", counts):
            code = main_mod.run_scenes(_args(), False, None)
        self.assertEqual(code, 1)
        self.assertEqual(counts.call_count, main_mod.StashOutage.MAX_FAILURES)

    def test_retry_mode_keeps_scenes_when_clearing_fails(self):
        scenes = [{"id": "1"}, {"id": "2"}]
        clear = MagicMock(side_effect=[ConnectionError("down"), None])
        batches = []
        with patch.object(main_mod, "get_error_scenes", return_value=scenes), \
             patch.object(main_mod, "clear_error_tags", clear), \
             patch.object(main_mod, "run_batch", side_effect=lambda items, *a: batches.append(items)):
            main_mod.run_scenes(_args(retry_errors=True), False, None)
        self.assertEqual(batches, [scenes])

    def test_dry_run_does_one_batch(self):
        run_batch = MagicMock()
        with patch.object(config, "dry_run", True), \
             patch.object(main_mod, "get_total_scene_count", return_value=3), \
             patch.object(main_mod, "discover_scenes", return_value=[{"id": "1"}]), \
             patch.object(main_mod, "run_batch", run_batch):
            main_mod.run_scenes(_args(), False, None)
        self.assertEqual(run_batch.call_count, 1)

    def test_standalone_scan_restarts_after_stash_error(self):
        calls = {"n": 0}

        def scan():
            calls["n"] += 1
            if calls["n"] == 1:
                def broken():
                    raise ConnectionError("down")
                    yield
                return broken()
            return iter([])

        args = MagicMock(standalone_sprites=True, standalone_previews=False, standalone_markers=False,
                         sprite_batch_size=5)
        with patch("helpers.sprite_discovery.iter_missing_sprites", scan):
            code = main_mod.run_standalone(args, False, None)
        self.assertEqual(code, 0)
        self.assertEqual(calls["n"], 2)


class TestRunBatchRecordsRealResults(unittest.TestCase):
    def test_slow_success_counts_as_success(self):
        ffmpeg_utils.shutdown_event.clear()

        def worker(item, *a):
            time.sleep(1.2)
            return {"success": True, "elapsed_time": 1.2}

        with patch.object(config, "max_workers", 1), patch.object(config, "verbose", False):
            main_mod.run_batch([1], worker, "d", "scene", 1, False, None)
        self.assertEqual(main_mod.batch_stats.successful, 1)
        self.assertEqual(main_mod.batch_stats.failed, 0)


class TestClaimAndRelease(unittest.TestCase):
    def setUp(self):
        stash_utils._failed_this_run.clear()
        self.video = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        self.video.close()
        self.addCleanup(os.unlink, self.video.name)
        for p in (patch.object(scene_processor, "translate_path", return_value=self.video.name),
                  patch.object(scene_processor, "is_scene_claimed", return_value=False),
                  patch.object(scene_processor, "log_scene_failure"),
                  patch.object(config, "dry_run", True),
                  patch.object(config, "generate_sprite", False),
                  patch.object(config, "generate_preview", False),
                  patch.object(config, "generate_markers", False)):
            p.start()
            self.addCleanup(p.stop)

    def _scene(self):
        return {"id": "9", "files": [{"id": "f9", "path": "/data/v.mp4",
                                      "fingerprints": [{"type": "oshash", "value": "abc"}]}],
                "paths": {"screenshot": None}}

    def test_failed_claim_marks_scene_and_does_not_raise(self):
        with patch.object(scene_processor, "claim_scene", side_effect=Exception("tag 0 not found")), \
             patch.object(scene_processor, "release_scene") as release:
            out = scene_processor.process_scene(self._scene())
        self.assertFalse(out["success"])
        self.assertTrue(stash_utils.failed_this_run("9"))
        release.assert_called_once()

    def test_failed_release_keeps_result(self):
        with patch.object(scene_processor, "claim_scene"), \
             patch.object(scene_processor, "release_scene", side_effect=ConnectionError("down")):
            out = scene_processor.process_scene(self._scene())
        self.assertIn("success", out)


if __name__ == "__main__":
    unittest.main()
