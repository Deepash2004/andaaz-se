import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from backend.auth import CognitoAuth, DisabledAuth
from backend.cloud_api import CloudSettings, create_app
from backend.cloud_store import MAX_BYTES, InvalidUpload, PilotUploadLimit, UploadConflict


def _make_rsa_keys():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key, private_key.public_key()


class CloudApiTests(unittest.TestCase):
    def test_cognito_jwt_auth_accepts_id_and_access_tokens_and_rejects_invalid(self):
        priv, pub = _make_rsa_keys()
        jwk_client = Mock()
        jwk_client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=pub)
        auth = CognitoAuth("ap-south-1", "ap-south-1_pool", "client-123", jwk_client=jwk_client)

        now = int(time.time())
        id_token = jwt.encode(
            {"sub": "user-abc", "aud": "client-123", "iss": auth.issuer, "token_use": "id", "exp": now + 300},
            priv,
            algorithm="RS256",
        )
        access_token = jwt.encode(
            {"sub": "user-xyz", "client_id": "client-123", "iss": auth.issuer, "token_use": "access", "exp": now + 300},
            priv,
            algorithm="RS256",
        )
        bad_aud = jwt.encode(
            {"sub": "user-abc", "aud": "wrong-client", "iss": auth.issuer, "token_use": "id", "exp": now + 300},
            priv,
            algorithm="RS256",
        )

        self.assertEqual(auth.authenticate(f"Bearer {id_token}"), "user-abc")
        self.assertEqual(auth.authenticate(f"Bearer {access_token}"), "user-xyz")
        for bad in (None, "", "Basic abc", f"Bearer {bad_aud}", "Bearer not-a-jwt"):
            with self.assertRaises(Exception):
                auth.authenticate(bad)

    def test_cloud_api_upload_fixture_recipe_auth_and_cors(self):
        priv, pub = _make_rsa_keys()
        jwk_client = Mock()
        jwk_client.get_signing_key_from_jwt.return_value = SimpleNamespace(key=pub)
        auth = CognitoAuth("ap-south-1", "ap-south-1_pool", "client-123", jwk_client=jwk_client)
        now = int(time.time())

        def token_for(sub: str) -> str:
            return jwt.encode(
                {"sub": sub, "aud": "client-123", "iss": auth.issuer, "token_use": "id", "exp": now + 300},
                priv,
                algorithm="RS256",
            )

        jobs = {}
        idemp = {}
        job_store = Mock()

        def create_job(job_id, mode, *, owner="", upload_key=None, digest=None):
            if upload_key is not None:
                key = f"{owner}:{upload_key}"
                if key in idemp:
                    if idemp[key][0] != digest:
                        raise UploadConflict()
                    return idemp[key][1], False
                idemp[key] = (digest, job_id)
            jobs[job_id] = {"id": job_id, "mode": mode, "status": "queued", "error": None, "owner": owner}
            return job_id, True

        def get_job(job_id, *, owner=""):
            row = jobs.get(job_id)
            if not row or row["owner"] != owner:
                return None
            return {k: row[k] for k in ("id", "mode", "status", "error")}

        job_store.create.side_effect = create_job
        job_store.get.side_effect = get_job

        artifact_store = Mock()
        artifact_store.create_presigned_upload.return_value = "https://bucket.s3.ap-south-1.amazonaws.com/put"
        artifact_store.verify_staged_upload.return_value = ("jobs/uploads/1/source.mp4", 1024, "fp-1")
        artifact_store.promote_upload.return_value = "jobs/1/source.mp4"
        artifact_store.build_recipe_response.return_value = {
            "mode": "upload",
            "media_url": "https://bucket.s3.ap-south-1.amazonaws.com/media",
            "recipe": {"title": "Halwa", "steps": [], "ingredients": [], "uncertainties": []},
            "alignment": [],
        }

        sqs = Mock()
        settings = CloudSettings(
            region="ap-south-1",
            bucket="bucket",
            prefix="jobs",
            queue_url="https://sqs.ap-south-1.amazonaws.com/123/jobs",
            table_name="andaaz-jobs",
            allowed_origins=["https://main.d123.amplifyapp.com"],
            auth_mode="cognito",
            cognito_user_pool_id="ap-south-1_pool",
            cognito_client_id="client-123",
        )
        app = create_app(settings, job_store=job_store, artifact_store=artifact_store, sqs_client=sqs, auth=auth)
        client = TestClient(app)

        # Health check requires no auth
        self.assertEqual(client.get("/api/health").status_code, 200)

        # CORS preflight works for Amplify origin
        preflight = client.options(
            "/api/uploads",
            headers={"Origin": "https://main.d123.amplifyapp.com", "Access-Control-Request-Method": "POST"},
        )
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(preflight.headers["access-control-allow-origin"], "https://main.d123.amplifyapp.com")

        # Unauthenticated calls fail
        self.assertEqual(client.post("/api/fixtures").status_code, 401)
        self.assertEqual(client.post("/api/uploads", json={"size": 100}).status_code, 401)

        alice_headers = {"Authorization": f"Bearer {token_for('alice')}"}
        bob_headers = {"Authorization": f"Bearer {token_for('bob')}"}

        # Presigned upload validation & creation
        self.assertEqual(client.post("/api/uploads", headers=alice_headers, json={"size": MAX_BYTES + 1}).status_code, 413)
        self.assertEqual(
            client.post("/api/uploads", headers=alice_headers, json={"size": 10, "content_type": "video/avi"}).status_code,
            415,
        )
        grant = client.post("/api/uploads", headers=alice_headers, json={"size": 1024, "content_type": "video/mp4"})
        self.assertEqual(grant.status_code, 200)
        upload_id = grant.json()["upload_id"]

        # Create upload job + idempotent replay + conflict
        created = client.post(
            "/api/jobs",
            headers={**alice_headers, "Idempotency-Key": "retry-1"},
            json={"upload_id": upload_id},
        )
        self.assertEqual(created.status_code, 202)
        job_id = created.json()["id"]
        self.assertEqual(sqs.send_message.call_count, 1)

        replay = client.post(
            "/api/jobs",
            headers={**alice_headers, "Idempotency-Key": "retry-1"},
            json={"upload_id": upload_id},
        )
        self.assertEqual((replay.status_code, replay.json()["id"]), (202, job_id))
        self.assertEqual(sqs.send_message.call_count, 1)

        artifact_store.verify_staged_upload.return_value = ("jobs/uploads/2/source.mp4", 2048, "fp-other")
        conflict = client.post(
            "/api/jobs",
            headers={**alice_headers, "Idempotency-Key": "retry-1"},
            json={"upload_id": upload_id},
        )
        self.assertEqual((conflict.status_code, conflict.json()["error"]), (409, "idempotency_key_conflict"))

        # Owner isolation & 409 before ready
        self.assertEqual(client.get(f"/api/jobs/{job_id}", headers=bob_headers).status_code, 404)
        self.assertEqual(client.get(f"/api/jobs/{job_id}/recipe", headers=alice_headers).status_code, 409)

        jobs[job_id]["status"] = "ready"
        recipe = client.get(f"/api/jobs/{job_id}/recipe", headers=alice_headers)
        self.assertEqual(recipe.status_code, 200)
        self.assertEqual(recipe.json()["media_url"], "https://bucket.s3.ap-south-1.amazonaws.com/media")
        self.assertEqual(client.get(f"/api/jobs/{job_id}/recipe", headers=bob_headers).status_code, 404)

        # Fixture endpoint enqueues SQS fixture job
        fix = client.post("/api/fixtures", headers=alice_headers)
        self.assertEqual(fix.status_code, 202)
        body = json.loads(sqs.send_message.call_args.kwargs["MessageBody"])
        self.assertEqual(body["mode"], "fixture")

        # Staging upload error mapping & upload limit mapping
        artifact_store.verify_staged_upload.side_effect = InvalidUpload("upload_size_limit")
        self.assertEqual(
            client.post("/api/jobs", headers=alice_headers, json={"upload_id": upload_id}).status_code,
            413,
        )
        artifact_store.verify_staged_upload.side_effect = None
        job_store.create.side_effect = PilotUploadLimit()
        self.assertEqual(
            client.post("/api/jobs", headers=alice_headers, json={"upload_id": upload_id}).status_code,
            429,
        )

    def test_disabled_auth_allows_raw_mp4_fallback(self):
        job_store = Mock()
        job_store.create.return_value = ("f" * 32, True)
        artifact_store = Mock()
        artifact_store.key.return_value = "jobs/" + "f" * 32 + "/source.mp4"
        sqs = Mock()
        app = create_app(job_store=job_store, artifact_store=artifact_store, sqs_client=sqs, auth=DisabledAuth())
        client = TestClient(app)
        resp = client.post("/api/jobs", content=b"mp4-bytes", headers={"Content-Type": "video/mp4"})
        self.assertEqual(resp.status_code, 202)
        artifact_store.put_bytes.assert_called_once()
        sqs.send_message.assert_called_once()
