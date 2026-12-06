"""
Keep the test suite away from any real Stash server.

The test modules put the project root first on sys.path, so on a node they
import that node's real config.py. Point it at a closed local port before any
test runs: a test that forgets to mock a Stash call then fails (after the
client's retries) instead of reading or changing a live library.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

config.stash_scheme = "http"
config.stash_host = "127.0.0.1"
config.stash_port = 9          # discard port: nothing listens, connections are refused at once
config.stash_api_key = None

# A node's config.py may turn image work on; tests that want it switch it on themselves
config.generate_image_phash = False
config.generate_image_thumbnails = False
