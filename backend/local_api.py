"""Loopback job API with a durable queue and a single local worker."""
import argparse
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from backend.aws_adapter import ProcessingError, add_aws_arguments, configured_adapter
from evaluation.annotations import source_metadata
from evaluation.protocol import read
from evaluation.run_alignment_fixture import run

MAX_BYTES = 150 * 1024 * 1024
JOB_PATH = re.compile(r"/api/jobs/([0-9a-f]{32})(?:/(recipe|media|cues/([0-9]{1,9})\.jpg))?")


class UploadConflict(Exception):
    """An upload key was reused for different bytes."""


class QueueFull(Exception):
    pass


class PilotUploadLimit(Exception):
    pass


class Jobs:
    def __init__(self, root, adapter=None, *, max_pending=None, max_uploads=None):
        self.root = root
        self.adapter = adapter
        self.max_pending = max_pending
        self.max_uploads = max_uploads
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = root / "jobs.sqlite"
        self.pool = ThreadPoolExecutor(max_workers=1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
                owner TEXT NOT NULL DEFAULT '')""")
            if "owner" not in {column[1] for column in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
            db.execute("""CREATE TABLE IF NOT EXISTS upload_keys (
                key TEXT PRIMARY KEY, digest TEXT NOT NULL, job_id TEXT NOT NULL)""")
            db.execute("UPDATE jobs SET status = 'queued' WHERE status = 'processing'")
            pending = db.execute("SELECT id, mode FROM jobs WHERE status = 'queued'").fetchall()
        for job, mode in pending:
            self.pool.submit(self.process, job, mode)

    def create(self, mode, source=None, length=0, upload_key=None, *, owner=""):
        job = uuid.uuid4().hex
        folder = self.root / job
        folder.mkdir(mode=0o700)
        digest = hashlib.sha256() if upload_key is not None else None
        if owner and upload_key is not None:
            upload_key = f"{owner}:{upload_key}"
        if source is not None:
            try:
                with (folder / "source.mp4").open("xb") as target:
                    while length:
                        chunk = source.read(min(length, 65536))
                        if not chunk:
                            raise ValueError("incomplete upload")
                        target.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                        length -= len(chunk)
            except (OSError, ValueError):
                shutil.rmtree(folder)
                raise
        existing = None
        try:
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if digest is not None:
                    fingerprint = digest.hexdigest()
                    inserted = db.execute("INSERT OR IGNORE INTO upload_keys VALUES (?, ?, ?)",
                                          (upload_key, fingerprint, job))
                    if not inserted.rowcount:
                        existing = db.execute("SELECT digest, job_id FROM upload_keys WHERE key = ?",
                                              (upload_key,)).fetchone()
                if existing is None:
                    if mode == "upload" and self.max_uploads is not None:
                        count = db.execute("SELECT count(*) FROM jobs WHERE mode = 'upload'").fetchone()[0]
                        if count >= self.max_uploads:
                            raise PilotUploadLimit
                    if self.max_pending is not None:
                        pending = db.execute(
                            "SELECT count(*) FROM jobs WHERE status IN ('queued', 'processing')"
                        ).fetchone()[0]
                        if pending >= self.max_pending:
                            raise QueueFull
                    db.execute("INSERT INTO jobs (id, mode, status, owner) VALUES (?, ?, 'queued', ?)",
                               (job, mode, owner))
        except (sqlite3.Error, QueueFull, PilotUploadLimit):
            shutil.rmtree(folder)
            raise
        if existing is not None:
            shutil.rmtree(folder)
            if existing[0] != fingerprint:
                raise UploadConflict()
            return existing[1]
        self.pool.submit(self.process, job, mode)
        return job

    def set_state(self, job, status, error=None):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE jobs SET status = ?, error = ? WHERE id = ?", (status, error, job))

    def get(self, job, *, owner=""):
        with closing(sqlite3.connect(self.db)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT id, mode, status, error FROM jobs WHERE id = ? AND owner = ?",
                             (job, owner)).fetchone()
        return dict(row) if row else None

    def process(self, job, mode):
        self.set_state(job, "processing")
        folder = self.root / job
        try:
            if mode == "fixture":
                output = folder / "fixture"
                if output.exists():
                    shutil.rmtree(output)
                run(output)
                prediction = read(output / "upstream.json")["prediction"]
                for timestamp in {step["cue_ms"] for step in prediction["steps"]} - {None}:
                    subprocess.run(
                        ["ffmpeg", "-nostdin", "-v", "error", "-ss", str(timestamp / 1000),
                         "-i", str(output / "fixture.mp4"), "-frames:v", "1",
                         str(output / f"cue-{timestamp}.jpg")],
                        check=True, capture_output=True, timeout=15,
                    )
                self.set_state(job, "ready")
                return
            metadata = source_metadata(folder / "source.mp4")
            if metadata["duration_ms"] > 300000:
                self.set_state(job, "failed", "duration_limit")
            elif self.adapter is None:
                self.set_state(job, "failed", "aws_processing_unavailable")
            else:
                self.adapter.process(job, folder, metadata)
                self.set_state(job, "ready")
        except ProcessingError as error:
            self.set_state(job, "failed", str(error))
        except (ValueError, OSError, subprocess.SubprocessError, ArithmeticError, KeyError):
            self.set_state(job, "failed", "fixture_failed" if mode == "fixture" else "invalid_media")
        except Exception:
            logging.exception("Local worker failed for job %s", job)
            self.set_state(job, "failed", "processing_failed")


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def send_body_headers(self, status, content_type, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def reply(self, status, body):
        payload = json.dumps(body).encode()
        self.send_body_headers(status, "application/json", len(payload))
        self.wfile.write(payload)

    def local_host(self):
        return self.headers.get("Host", "").split(":")[0] in {"127.0.0.1", "localhost"}

    def request_owner(self):
        if not self.local_host():
            self.reply(403, {"error": "loopback_required"})
            return None
        token = getattr(self.server, "proxy_token", None)
        if token is None:
            return ""
        owner = self.headers.get("X-Andaaz-User", "")
        supplied = self.headers.get("X-Andaaz-Proxy-Token", "")
        if not secrets.compare_digest(supplied.encode(), token.encode()) or not re.fullmatch(
                r"[A-Za-z0-9._@|-]{1,255}", owner):
            self.reply(401, {"error": "sign_in_required"})
            return None
        return owner

    def do_POST(self):
        owner = self.request_owner()
        if owner is None:
            return
        # Same-origin clients (including a dev proxy) only. Reject cross-origin browser writes.
        origin = self.headers.get("Origin")
        public_origin = getattr(self.server, "public_origin", None)
        if public_origin and origin != public_origin:
            return self.reply(403, {"error": "cross_origin"})
        if not public_origin and origin and not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost)(?::[0-9]+)?", origin):
            return self.reply(403, {"error": "cross_origin"})
        try:
            self.create_job(owner)
        except QueueFull:
            self.reply(503, {"error": "queue_full"})
        except PilotUploadLimit:
            self.reply(429, {"error": "pilot_upload_limit"})

    def create_job(self, owner):
        if self.path == "/api/fixtures":
            job = self.server.jobs.create("fixture", owner=owner)
        elif self.path == "/api/jobs":
            if self.headers.get_content_type() != "video/mp4":
                return self.reply(415, {"error": "expected_mp4"})
            length = self.headers.get("Content-Length", "")
            if not length.isascii() or not length.isdecimal() or len(length) > 10:
                return self.reply(411, {"error": "content_length_required"})
            size = int(length)
            if not 0 < size <= MAX_BYTES:
                return self.reply(413, {"error": "upload_size_limit"})
            key = self.headers.get("Idempotency-Key")
            if key is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key):
                return self.reply(400, {"error": "invalid_idempotency_key"})
            try:
                job = self.server.jobs.create("upload", self.rfile, size, upload_key=key, owner=owner)
            except UploadConflict:
                return self.reply(409, {"error": "idempotency_key_conflict"})
            except (ValueError, TimeoutError):
                return self.reply(400, {"error": "incomplete_upload"})
        else:
            return self.reply(404, {"error": "not_found"})
        self.reply(202, {"id": job, "status_url": f"/api/jobs/{job}"})

    def do_GET(self):
        owner = self.request_owner()
        if owner is None:
            return
        match = JOB_PATH.fullmatch(self.path)
        jobs = self.server.jobs
        row = jobs.get(match[1], owner=owner) if match else None
        if row is None:
            return self.reply(404, {"error": "not_found"})
        if match[2] is None:
            return self.reply(200, row)
        if row["status"] != "ready":
            return self.reply(409, {"error": "recipe_unavailable"})
        folder = jobs.root / match[1]
        if row["mode"] == "fixture":
            folder = folder / "fixture"
        if match[2] == "media":
            return self.serve_media(folder / ("fixture.mp4" if row["mode"] == "fixture" else "source.mp4"))
        reviewed = folder / "relook.json"
        snapshot = read(reviewed if reviewed.exists() else folder / "upstream.json")
        recipe = snapshot["prediction"]
        cues = self.cue_files(folder, row["mode"], recipe)
        if match[3] is not None:
            path = cues.get(int(match[3]))
            if path is None:
                return self.reply(404, {"error": "not_found"})
            payload = path.read_bytes()
            self.send_body_headers(200, "image/jpeg", len(payload))
            self.wfile.write(payload)
            return
        for step in recipe["steps"]:
            timestamp = step["cue_ms"]
            step["cue_image_url"] = (
                f"/api/jobs/{match[1]}/cues/{timestamp}.jpg" if timestamp in cues else None
            )
        self.reply(200, {"mode": row["mode"], "media_url": f"/api/jobs/{match[1]}/media",
                         "recipe": recipe, "alignment": snapshot["alignment"]})

    @staticmethod
    def cue_files(folder, mode, recipe):
        steps = [step for step in recipe["steps"] if step["cue_ms"] is not None]
        if not steps:
            return {}
        if mode == "fixture":
            candidates = {step["cue_ms"]: folder / f"cue-{step['cue_ms']}.jpg" for step in steps}
        else:
            events = read(folder / "events.json")
            frames = {frame["id"]: frame for frame in events["frames"]}
            by_action = {}
            for event in events["visual"]:
                key = event["cue_frame_id"]
                if key and re.fullmatch(r"frame-[0-9]{3}", key) and key in frames:
                    pair = (event["interval"]["start_ms"], frames[key]["timestamp_ms"])
                    by_action.setdefault(pair, set()).add(key)
            by_timestamp = {}
            for step in steps:
                timestamp = step["cue_ms"]
                keys = by_action.get((step["action_ms"], timestamp), set())
                by_timestamp.setdefault(timestamp, set()).update(keys)
            candidates = {timestamp: folder / f"{next(iter(keys))}.jpg"
                          for timestamp, keys in by_timestamp.items() if len(keys) == 1}
        return {timestamp: path for timestamp, path in candidates.items() if path.is_file()}


    def serve_media(self, path):
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        extra = {"Accept-Ranges": "bytes"}
        requested = self.headers.get("Range")
        if requested is not None:
            match = re.fullmatch(r"bytes=(\d{1,12})-(\d{0,12})", requested)
            if match:
                start = int(match[1])
                end = min(int(match[2]), end) if match[2] else end
            if not match or start > end:
                self.send_body_headers(416, "video/mp4", 0, {"Content-Range": f"bytes */{size}"})
                return
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_body_headers(status, "video/mp4", end - start + 1, extra)
        with path.open("rb") as source:
            source.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = source.read(min(remaining, 65536))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=Path("private/local-api"))
    parser.add_argument("--public-origin", help="HTTPS origin of the authenticated reverse proxy")
    add_aws_arguments(parser)
    args = parser.parse_args()
    proxy_token = os.environ.get("ANDAAZ_PROXY_TOKEN")
    if args.public_origin or proxy_token:
        origin = urlsplit(args.public_origin or "")
        if (origin.scheme != "https" or not origin.hostname or origin.username or origin.path
                or origin.query or origin.fragment or not re.fullmatch(r"[A-Za-z0-9_-]{32,}", proxy_token or "")):
            parser.error("hosted mode requires an HTTPS origin and an ANDAAZ_PROXY_TOKEN of at least 32 URL-safe characters")
    try:
        adapter = configured_adapter(args)
    except ValueError as error:
        parser.error(str(error))
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.public_origin = args.public_origin
        server.proxy_token = proxy_token
        server.jobs = Jobs(args.data, adapter, max_pending=4 if args.public_origin else None,
                           max_uploads=8 if args.public_origin else None)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.jobs.pool.shutdown()


if __name__ == "__main__":
    main()
