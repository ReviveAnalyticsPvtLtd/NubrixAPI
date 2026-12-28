"""A process forked while the log shipper is uploading must still be able to make requests and ship its own lines.

Celery forks its workers about when the shipper's first upload starts. A lock held by the upload thread at that
moment stayed locked for good in the worker, which then froze at its first `requests` call or database connection.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# The first upload imports `netrc` inside requests; that import is held for a second so the fork lands in it.
FORK_DURING_UPLOAD = """
import collections, importlib.abc, importlib.machinery, os, signal, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import msgpack, requests

shipped = []

class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if body != b"ping":
            shipped.extend(event["message"] for event in msgpack.unpackb(body))
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass

server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
threading.Thread(target=server.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{server.server_port}"
os.environ["LOGTAIL_HOST"] = url

uploading = threading.Event()

class SlowNetrc(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name != "netrc":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        load = spec.loader.exec_module
        def slowLoad(module):
            uploading.set()
            time.sleep(1)
            load(module)
        spec.loader.exec_module = slowLoad
        return spec

sys.meta_path.insert(0, SlowNetrc())

from utils.logger import logger, logtailHandler

logger.info("parent-first")
assert uploading.wait(10), "the shipper did not start"
logger.info("parent-queued")

pid = os.fork()
if pid == 0:
    signal.alarm(20)  # a frozen child is killed instead of hanging the test
    requests.post(url, data=b"ping", timeout=5)
    logger.info("child-line")
    logtailHandler.flush()
    os._exit(0)

assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0, "the forked process froze"
logtailHandler.flush()
counts = collections.Counter(line.split(" - ")[-1].strip() for line in shipped)
assert counts == {"parent-first": 1, "parent-queued": 1, "child-line": 1}, counts
os._exit(0)
"""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_processForkedDuringAnUploadKeepsWorking(tmp_path):
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG") if key in os.environ}
    child = subprocess.run(
        [sys.executable, "-c", FORK_DURING_UPLOAD], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env=env | {"PYTHONPATH": str(ROOT), "LOGTAIL_TOKEN": "test-only-token"},
    )
    assert child.returncode == 0, child.stderr[-3000:]
