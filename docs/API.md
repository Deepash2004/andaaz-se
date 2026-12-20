# Local API contract

Run from the repository root with FFmpeg installed:

```sh
uv run --locked python -m backend.local_api
```

The service listens on `127.0.0.1:8765`. Run one process per data directory. The worker persists job state in SQLite and resumes interrupted jobs on restart. Files default to the ignored `private/local-api/` directory. Use this service on your own machine. For a Vite UI on loopback, proxy `/api` to `http://127.0.0.1:8765` and use relative URLs for requests and video.

| Method and path | Request and response |
| --- | --- |
| `POST /api/fixtures` | Empty body. Returns 202 with `id` and `status_url`. Queues the existing synthetic alignment run. |
| `POST /api/jobs` | Raw MP4 body with `Content-Type: video/mp4`. Returns the same 202 shape. Input limit is 150 MiB and five minutes. With no AWS configuration a valid upload ends with `aws_processing_unavailable`. With AWS enabled it queues extraction and produces the no-agent recipe. |
| `GET /api/jobs/{id}` | Returns `id`, `mode` (`fixture` or `upload`), `status` (`queued`, `processing`, `ready`, `failed`) and nullable `error`. Poll until terminal. |
| `GET /api/jobs/{id}/recipe` | A ready job returns `mode`, `media_url`, `recipe` and `alignment`. Recipe follows `evaluation.protocol.Prediction`. A non-ready job returns 409. |
| `GET /api/jobs/{id}/media` | Ready source MP4 with support for a single forward byte range. |

For upload retries, generate an `Idempotency-Key` per intended job (for example a UUID). Send the same key with the same MP4 bytes on every retry. The API returns the original job ID with 202, even after restart. Different bytes with the same key return 409 `idempotency_key_conflict`. Uploads without a key and fixture requests create separate jobs. Unknown job IDs return 404. Error responses use `{"error":"code"}`.

Render the `fixture` mode as synthetic. Its blank MP4 carries the playback clock for authored timestamps. Recipe steps expose independently nullable `speech_ms`, `action_ms`, `cue_ms` and `cue_description`. Convert milliseconds to seconds when setting the player's `currentTime`. Match decisions are in `alignment`, including `uncertain_match`. The fixture worker writes the evaluator's `events.json`, `upstream.json`, `no-agent.json` and `report.json` into `private/local-api/{id}/fixture/`.


## Cloud API (ECS Fargate + S3 + SQS + DynamoDB)

When deployed with `backend.cloud_api` and `backend.sqs_worker` (see [deploy/README.md](../deploy/README.md)), the contract extends cleanly to stateless containers and S3 storage:

| Method and path | Request and response |
| --- | --- |
| `GET /api/health` | Returns `200 {"status":"ok"}` for ALB target health checks. |
| `POST /api/uploads` | JSON `{ "size": <bytes>, "content_type": "video/mp4" }`. Returns `200 { "upload_id", "upload_url", "expires_in" }` with a scoped S3 presigned `PUT` URL. |
| `POST /api/jobs` | JSON `{ "upload_id": "<32-hex>" }` (after uploading to S3) or raw `video/mp4` body, with optional `Idempotency-Key`. Validates object size/type in S3, persists DynamoDB state, enqueues to SQS, and returns `202 { "id", "status_url" }`. |
| `POST /api/fixtures` | Creates a `fixture` job in DynamoDB, enqueues to SQS, and returns `202`. |
| `GET /api/jobs/{id}` | Returns `id`, `mode`, `status`, and nullable `error` from DynamoDB (owner-scoped when Cognito JWT auth is enabled). |
| `GET /api/jobs/{id}/recipe` | Returns `{ mode, media_url, recipe, alignment }` with short-lived presigned S3 `GET` URLs for `media_url` and each available `cue_image_url`. |

In cloud mode, pass Cognito JWTs as `Authorization: Bearer <token>` (or set `ANDAAZ_AUTH_MODE=disabled` when auth is off). The SQS worker runs `AWSAdapter` with `whisper=None`, invoking **Amazon Transcribe** (`hi-IN`) and **Amazon Bedrock**, and writes structured JSON logs to stdout for **Amazon CloudWatch**.

## Enable the AWS worker

### Local Whisper with Bedrock

Install Whisper.cpp and a multilingual GGML model. For an AWS CLI profile created with `aws login`, run `uv sync --locked --extra aws-login` first. Use the CLI’s named profile for local development and omit the profile flag on EC2 to use the instance role.

```sh
uv run --locked --extra aws-login python -m backend.local_api \
  --aws-profile andaaz --aws-region ap-south-1 \
  --aws-model qwen.qwen3-vl-235b-a22b --aws-max-calls 2 \
  --whisper-model /path/to/ggml-base.bin
```

The worker extracts audio on the same machine, keeps Whisper's original `whisper.json` and records the first audio frame's offset in `whisper.timing.json`. `transcript.json` uses video-relative milliseconds. The standard run sends transcripts and sampled JPEG frames to Bedrock and keeps the original video on the worker. Use a separate data directory for the pilot while older Transcribe jobs are unfinished. Completed jobs can still replay locally.

The [pilot deployment runbook](../deploy/README.md) describes the EC2 and Cognito stack and HTTPS setup.

### Amazon Transcribe configuration

After approving the account, private prefix, processing geography, budget and recording consent, run:

```sh
uv run --locked python -m backend.local_api \
  --aws-profile "$AWS_PROFILE_NAME" --aws-region "$AWS_REGION_NAME" \
  --aws-bucket "$PRIVATE_BUCKET" --aws-prefix "$PRIVATE_PREFIX" \
  --aws-model "$APPROVED_MODEL_PROFILE" --aws-max-calls 2
```

The numeric option is a per-job Bedrock extraction call ceiling. Two allows one speech call and one vision batch of up to five images. Higher values sample more frames. S3 and Transcribe also consume AWS usage. The CLI creates AWS clients only when all options are supplied. Use a bucket in the Transcribe region and a least-privilege profile. Use a private bucket lifecycle rule for the job prefix. The local API does not provision AWS resources.

The worker uploads under the job ID, requests Hindi batch transcription, and calls Bedrock independently for speech and visual events. It writes private raw responses, a frozen pack, event records and the no-agent snapshot in the job directory. Restart reuses completed captures and the Transcribe job name. A lost model response before checkpointing can still incur an extra request on restart. Examples of failed job codes are `aws_service_error`, `transcription_timeout`, `invalid_extraction` and `aws_config_changed`.

The live adapter uses coarse frame observations. Cue selection uses local hard-cut detection and model-proposed pre-action observations. Mocked tests exercise service integration and do not establish model quality, permissions or real cost.

### Capture baseline and re-look

Add `--aws-evaluate` to the approved AWS launch command to capture all three arms. The existing `--aws-max-calls` controls extraction only. Evaluation can add one baseline request, up to twelve Strands model turns and up to six frame-inspection model requests per upload. Include these calls in your budget before enabling the flag. The baseline sends the full private source MP4 and the same transcript used for extraction.

The private job folder contains `baseline.json` (or `baseline-error.json` for a service failure), `no-agent.json`, `relook.json` and the original `events.json`. Actual inspected JPEGs and raw inspection observations are saved in `inspection/`. The recipe route serves the reviewed projection when available. Use the [evaluation guide](../evaluation/README.md) to score the saved captures. The evaluator includes the dense inspection requests in re-look call totals.

### Pre-action cues

The AWS worker detects hard cuts locally with FFmpeg and supplies shot IDs with the sampled frames. A model-proposed cue survives only if its frame is in the action's batch and shot, strictly earlier than the observed action, and no more than two seconds away. Frames with missing or ambiguous visual evidence can leave the cue null. Hard-cut detection and coarse sampling can miss transitions. Validate the selected state on real footage before presenting cue quality claims.

### Cue images for the recipe UI

Every recipe step returned over HTTP has a nullable `cue_image_url`. Render it directly as an image source when present and use `cue_description` as the alt text. Keep `cue_ms` for seeking in the original video. The relative URL uses the same `/api` development proxy as playback. The API serves only selected cues for that ready job, as JPEG with `Cache-Control: no-store`. Missing images return 404 and have a null URL in the recipe. Recreate older fixture jobs to generate their synthetic JPEGs. Saved evaluator predictions keep their existing schema.

## Run the live AWS smoke test

For the Mumbai Whisper smoke test, use the approved short clip and omit whole-video evaluation. Qwen3 VL accepts sampled images and text. The smoke test checks transcript, visual events and recipe output.

```sh
uv run --locked --extra aws-login python -m backend.aws_smoke private/smoke.mp4 \
  --aws-profile andaaz --aws-region ap-south-1 \
  --aws-model qwen.qwen3-vl-235b-a22b --aws-max-calls 2 \
  --whisper-model /path/to/ggml-base.bin --confirm-live-aws
```

### Whole-video evaluation with Transcribe

Use a consented MP4 excerpt of at most 60 seconds with an audible Hindi instruction and at least one visible cooking action. Supply the approved AWS settings from the worker setup above. Run it from the repository root:

```sh
uv run --locked python -m backend.aws_smoke private/smoke.mp4 \
  --aws-profile "$AWS_PROFILE_NAME" --aws-region "$AWS_REGION_NAME" \
  --aws-bucket "$PRIVATE_BUCKET" --aws-prefix "$PRIVATE_PREFIX" \
  --aws-model "$APPROVED_MODEL_PROFILE" --aws-max-calls 2 --confirm-live-aws
```

The confirmation applies to media consent, permitted processing geography and approved spend. This command always enables evaluation and uses the same worker as the API. Each invocation creates a fresh job under `private/aws-smoke/` and can incur new charges. Use the baseline and re-look call estimates above when setting the budget.

Exit status 0 means the worker produced timestamped speech, visual events, a recipe, a parseable raw baseline result and a re-look snapshot linked to its no-agent input. The summary reports hashes, counts and the private artifact location. A short clear clip can have zero re-look calls. Use `--require-inspection` with an ambiguous clip to verify at least one dense inspection model request. A failed run returns nonzero and leaves any captured evidence in the private run directory. This is a feasibility check. Human annotations and offline scoring establish accuracy separately.

### Reopen an existing smoke-test job in the UI

Use the private `artifacts` path and `job_id` printed by the smoke command. On the machine holding the approved run, start the backend with the run directory (the parent of the job's artifact directory), then start the frontend.

```sh
uv run --locked python -m backend.local_api --data private/aws-smoke/run-YOUR_RUN_DIRECTORY
npm --prefix frontend run dev
```

Open `http://127.0.0.1:5173/?job=YOUR_JOB_ID` with the 32-character job ID. The app polls and fetches that existing job without creating a new upload. A ready job works with the worker's AWS configuration disabled. The synthetic demo button returns to the normal demo. Use a completed approved run and retain its original source and artifacts privately.
