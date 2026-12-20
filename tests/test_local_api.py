import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from backend.local_api import Handler, Jobs, UploadConflict


class LocalApiTests(unittest.TestCase):
    def test_hosted_owner_protects_status_recipe_cue_and_media(self):
        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.jobs = Jobs(Path(directory), max_pending=4)
            server.public_origin = "https://recipes.example.com"
            server.proxy_token = "test-token"
            first = server.jobs.create("fixture", owner="first-user")
            server.jobs.pool.shutdown()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                    def request(method, path, user=None, token=None, extra=None):
                        headers = dict(extra or {})
                        if user is not None:
                            headers["X-Andaaz-User"] = user
                        if token is not None:
                            headers["X-Andaaz-Proxy-Token"] = token
                        client.request(method, path, headers=headers)
                        response = client.getresponse()
                        return response.status, response.read()

                    url = f"/api/jobs/{first}"
                    for suffix in ("", "/recipe", "/media", "/cues/500.jpg"):
                        self.assertEqual(request("GET", url + suffix, "first-user")[0], 401)
                        self.assertEqual(request("GET", url + suffix, "second-user", "test-token")[0], 404)
                    self.assertEqual(request("GET", url + "/media", "first-user", "test-token",
                                             {"Range": "bytes=0-7"})[0], 206)
                    self.assertEqual(request("GET", url + "/cues/500.jpg", "first-user", "test-token")[0], 200)
                    self.assertEqual(request("POST", "/api/fixtures", "first-user", "test-token",
                                             {"Origin": "https://other.example.com"})[0], 403)
            finally:
                server.shutdown()
                thread.join()

    def test_fixture_worker_playback_and_upload_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                server.jobs = Jobs(Path(directory))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                        def request(method, url, body=None, headers=None):
                            client.request(method, url, body, headers or {})
                            response = client.getresponse()
                            return response.status, response.read()

                        def wait(url):
                            for _ in range(100):
                                row = json.loads(request("GET", url)[1])
                                if row["status"] in {"ready", "failed"}:
                                    return row
                                time.sleep(.03)
                            self.fail("job failed to reach a terminal state")

                        status, payload = request("POST", "/api/fixtures", headers={"Origin": "https://example.com"})
                        self.assertEqual(status, 403)
                        status, payload = request("POST", "/api/fixtures")
                        self.assertEqual(status, 202)
                        url = json.loads(payload)["status_url"]
                        self.assertEqual(wait(url)["status"], "ready")
                        status, payload = request("GET", url + "/recipe")
                        self.assertEqual(status, 200)
                        recipe = json.loads(payload)
                        self.assertEqual(recipe["mode"], "fixture")
                        self.assertIn({"speech_ms": 100, "action_ms": 600}, recipe["recipe"]["links"])
                        steps = recipe["recipe"]["steps"]
                        cue = next(step for step in steps if step["action_ms"] == 600)
                        self.assertEqual(cue["cue_image_url"], url + "/cues/500.jpg")
                        client.request("GET", cue["cue_image_url"])
                        image = client.getresponse()
                        self.assertEqual(image.status, 200)
                        self.assertEqual(image.getheader("Content-Type"), "image/jpeg")
                        self.assertEqual(image.getheader("Cache-Control"), "no-store")
                        self.assertTrue(image.read().startswith(b"\xff\xd8"))
                        sugar = next(step for step in steps if step["action_ms"] == 3800)
                        self.assertIsNone(sugar["cue_image_url"])
                        self.assertEqual(request("GET", url + "/cues/3700.jpg")[0], 404)
                        self.assertEqual(request("GET", "/api/jobs/" + "0" * 32 + "/cues/500.jpg")[0], 404)
                        status, payload = request("GET", recipe["media_url"], headers={"Range": "bytes=0-7"})
                        self.assertEqual((status, len(payload)), (206, 8))
                        status, payload = request("POST", "/api/jobs", b"invalid mp4", {"Content-Type": "video/mp4"})
                        self.assertEqual(status, 202)
                        url = json.loads(payload)["status_url"]
                        self.assertEqual(wait(url)["error"], "invalid_media")
                        self.assertEqual(request("GET", url + "/recipe")[0], 409)
                        headers = {"Content-Type": "video/mp4", "Idempotency-Key": "fixture-attempt"}
                        status, first = request("POST", "/api/jobs", b"same payload", headers)
                        self.assertEqual(status, 202)
                        self.assertEqual(request("POST", "/api/jobs", b"same payload", headers), (202, first))
                        self.assertEqual(request("POST", "/api/jobs", b"different payload", headers)[0], 409)
                finally:
                    server.shutdown()
                    thread.join()
                    server.jobs.pool.shutdown()


    def test_upload_key_survives_concurrency_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = Jobs(root)

            def submit(store, content=b"fixture", owner=""):
                return store.create("upload", io.BytesIO(content), len(content), upload_key="retry", owner=owner)

            try:
                with ThreadPoolExecutor(2) as callers:
                    first, second = list(callers.map(submit, [jobs, jobs]))
                self.assertEqual(first, second)
                self.assertEqual(len([path for path in root.iterdir() if path.is_dir()]), 1)
            finally:
                jobs.pool.shutdown()

            restarted = Jobs(root)
            try:
                self.assertEqual(submit(restarted), first)
                with self.assertRaises(UploadConflict):
                    submit(restarted, b"other")
                invited = submit(restarted, owner="invited-user")
                self.assertNotEqual(invited, first)
                self.assertIsNone(restarted.get(invited))
                self.assertEqual(restarted.get(invited, owner="invited-user")["id"], invited)
            finally:
                restarted.pool.shutdown()
