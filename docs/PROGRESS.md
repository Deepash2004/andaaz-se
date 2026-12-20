# M0 progress

## 17 December 2026 · Offline review screen

Built a local editor for original utterances, visible actions, cue windows and speech/action links. Starting from revision `b8b5da7`, generated a temporary two-second synthetic MP4 and used `python -m evaluation.annotations prepare` and `edit` to open a review sheet. A local headless Chrome run tested playback timestamps, rejection of a late cue, link creation, duplicate prevention, JSON download and layout at 375 px. Artifact references are `evaluation/editor.html` and the edit command in the README. This is offline tooling verification. Real annotation and the live M0 gate still require the inputs recorded below.

## 17 December 2026, event kickoff

Started the fresh local repository at approximately 12:36 IST. The verified kickoff time is after the event opening. The first implementation commit contains the locked environment, local annotation utility, offline checks and CI definition. No remote repository or hosted CI execution has been established.

| Command | Observed outcome |
| --- | --- |
| `git -C andaaz-se init -b main` from the planning workspace | Initialized a fresh event repository. |
| `UV_CACHE_DIR=/tmp/andaaz-m0-uv uv sync --python 3.12` | Downloaded public dependencies after the sandbox DNS restriction was cleared for this command. CPython 3.12.12, uv 0.12.10, boto3/botocore 1.45.2, Strands 1.70.0 and Pydantic 2.14.4. Artifact: `uv.lock`. |
| `UV_CACHE_DIR=/tmp/andaaz-m0-uv uv run --locked --offline python -m unittest discover -s tests -v` | Four tests passed after correcting boto3 client cleanup. Covers SDK operation names and provider construction, delayed and unmatched observations, invalid labels, and the annotation CLI with temporary synthetic media. Artifact: `tests/test_m0.py`. |
| `ffprobe -version` | FFmpeg/ffprobe n9.0.1 available. Actual phone-video timing and orientation still require a real recording. |
| `uv run --locked python -c 'import boto3; print(len(boto3.Session().available_profiles))'` | Local SDK profile inventory returned zero. No account identity or service permission was verified. |

**Live gate open.** The workspace contains no supplied cooking recording or gold labels. AWS identity, private bucket/prefix, usage and out-of-pocket caps, approved processing geography and consent scope are pending. No service calls, model outputs, baseline predictions, AWS usage measurements or benchmark scores have been recorded.

**Clean-checkout verification.** Tested revision `23adb48` in a fresh local clone using `UV_CACHE_DIR=/tmp/andaaz-m0-uv uv sync --locked --offline --python 3.12` followed by the offline test command above. All four tests passed with the locally cached packages.

**Next action.** Once a consented recording is supplied, prepare and check development annotations using the [README](../README.md). This can proceed independently of AWS access. With authorized access and a budget, verify identity and the chosen profile, then run private S3, Hindi batch transcription, Nova image/video, a Strands tool round-trip and the single-prompt baseline. Preserve private raw outputs and record redacted references, actual timings and measured usage here.

## Offline baseline and no-agent evaluation

From revision `a4d611a`, added a versioned baseline prompt, frozen whole-video/ASR request, raw-response adapter, pre-relook snapshot adapter, deterministic scorer, optional human-review scoring and pooling. Local verification used `uv run --locked --offline python -m unittest discover -s tests -v` with the project environment. Eight tests passed, including an end-to-end synthetic comparison, provenance rejection, scorer edge cases and repeatable report generation. See the [evaluation guide](../evaluation/README.md) and `tests/test_comparison.py` for the runnable fixture. Test inputs and responses were synthetic. No AWS request or real evaluation was performed. Next, collect independent human labels, record the first approved ASR and visual run, and connect the real pre-relook producer to the capture contract.

## Synthetic no-agent alignment

From revision `b0ab8b5`, implemented deterministic alignment, source bounds and quote validation, constrained cue projection, and evaluator-compatible snapshot generation in `backend/no_agent.py`. Ran `python -m evaluation.run_alignment_fixture` in the locked environment. The fixture scorer observed three of three expected links, one explicit abstention, zero wrong links and one of one annotated cue windows hit. The different-shot cue was omitted. Evidence artifacts are `upstream.json`, `no-agent.json` and `report.json` from the fixture command documented in the [evaluation guide](../evaluation/README.md). These are regression results on authored events. AWS, live extraction, genuine cooking footage and baseline comparison are pending.

## Offline Strands re-look

From revision `2df23c0`, added the bounded Strands tool loop and deterministic proposal validation in `backend/relook.py`. The ambiguous carrot fixture invoked the inspection tool, returned two plausible frames, recorded an explicit abstention and retained the no-agent prediction. Tests also exercised a forced unsupported choice, distinguishing evidence, an out-of-window request and the model turn ceiling. Run `uv run --locked --offline python -m unittest discover -s tests -v` in the locked environment. Artifact references are `tests/test_relook.py` and the [evaluation guide](../evaluation/README.md). No AWS calls or live frame extraction were performed. Live integration requires the approved model and an inspector tied to the approved recording and its timestamps.

## Re-look arm evaluation

From revision `8d704e1`, extended the evaluator with an optional re-look arm and paired gain reports. The fixture with two plausible carrot actions stayed at three of three annotated links in both arms, with one abstention each. The separate clear-evidence fixture added a fourth gold link. The no-agent arm recovered three of four links and abstained once. Re-look recovered four of four with zero abstentions and zero wrong links. Both fixtures ran through the scripted Strands loop and evaluator. The test verifies pairing, pooling, three-arm output and rejection of edited projections. Run `uv run --locked --offline python -m unittest discover -s tests -v`. See `tests/test_relook.py` and the [evaluation guide](../evaluation/README.md). These are synthetic regression results. Live footage and AWS execution remain pending.

## Issue 3 · Independent evaluation and release preparation

At revision `4257640`, the source annotation procedure and fully reviewed three-arm replay command are in [the rubric](../evaluation/RUBRIC.md). The [release draft](../evaluation/RELEASE.md) identifies the shots, evidence and permissions needed for a 2:50 edit. No recording was supplied for this milestone. Zero real recordings have been evaluated here. No real failure case, measured AWS usage, excerpt clearance or signed-out demo check is available.

Fresh local checkout from PowerShell:

```powershell
git clone --quiet --no-local --branch codex/issue-3-evaluation-release . "$env:TEMP/andaaz-issue3-4257640"
Set-Location "$env:TEMP/andaaz-issue3-4257640"
git rev-parse HEAD
git status --porcelain
git diff --check HEAD^ HEAD
git diff --exit-code HEAD^ HEAD -- backend 'evaluation/*.py' tests .github/workflows pyproject.toml uv.lock
uv run --offline --locked python -m unittest discover -s tests -v
```

The clean checkout resolved to `4257640b7f32a81340f9dbff8dd8adee3f397dc1`. The status and diff checks passed. The offline test command stopped before discovery because this Windows host lacked Python 3.12. The unchanged evaluator, fixtures and lockfile passed the [base revision's CI workflow](https://github.com/Dewolf1/andaaz-se/actions/runs/50050362493) at `459610e`. The [PR workflow at 4257640](https://github.com/Dewolf1/andaaz-se/actions/runs/50053538262) reported `action_required`. These checks concern synthetic fixtures only.

Next, obtain the private consented development source, label and freeze it before opening predictions, and reserve separate recordings if available. The AWS owner supplies the saved captures and usage. The UI owner supplies the source-linked workflow. Confirm excerpt permissions with Dewolf1 before editing the public demo.

## Issue 1 local API and worker

Added a loopback HTTP API and SQLite-backed single worker. The fixture endpoint runs the existing deterministic pipeline and serves recipe, source playback and evaluator artifacts. Uploads accept bounded MP4 bytes and validate locally. Live AWS execution remains pending and returns an explicit status. See the [shared API contract](API.md). The HTTP integration test exercises queue completion, timestamps, byte ranges, origin checks and invalid upload behavior.

## Issue 1 AWS worker adapter

Wired opt-in S3 upload, Hindi batch Transcribe, FFmpeg frame extraction and independent Bedrock extraction into the existing local worker. The mocked test exercises the actual worker and FFmpeg and verifies checkpoint reuse, timestamps and the no-agent result. See [the API contract](API.md) for launch settings. Live AWS calls, usable model outputs, consented recording and spend validation remain pending.

## Issue 1 baseline and Strands inspection

Added opt-in worker evaluation with `--aws-evaluate`. The worker captures the first baseline response for the frozen video and transcript, branches re-look from the no-agent snapshot, and stores private inspection frames and responses. The evaluator includes inspection calls in added usage. The integration test uses FFmpeg on the synthetic carrot fixture, mocked Bedrock responses and a scripted Strands model to verify the tool loop, abstention and artifact reuse. Live input, AWS access and the first consented run remain pending.

## Issue 1 pre-action cue selection

Added FFmpeg hard-cut detection, shot IDs and a deterministic timing and same-shot filter for Bedrock-proposed cues. The mocked AWS worker test uses a synthetic video with a detectable cut. It verifies that a same-shot earlier candidate is retained and that later and cross-cut candidates are omitted from the final recipe. Real-video cue usefulness and missed-cut behavior remain pending.

## Issue 1 upload retry safety

Added optional upload idempotency keys to the shared API. SQLite maps each key and source digest to one job using the same transaction that queues it. Offline integration tests cover HTTP replay and conflicts, concurrent retries and reuse after worker restart. Live AWS execution remains pending.

## Issue 1 cue images in the local API

Added nullable cue image URLs to served recipe steps and a job-scoped JPEG route. The offline HTTP test fetches the synthetic cue and verifies null and 404 behavior for unavailable cues. The mocked AWS worker test checks that image lookup returns the actual selected sampled JPEG. Saved evaluation artifacts retain their original schema.

## Issue 3 · Completed offline verification

A fresh Windows checkout of upstream merge `ddbcce8` passed all 19 tests. A second fresh checkout of `9eb7768` passed all 20 tests in 15.526 seconds, including replay of the saved synthetic three-arm comparison. The checkout was clean afterward. Both runs used CPython 3.12.16 with the locked dependencies and FFmpeg Essentials 9.0.2 on PATH.

```powershell
git clone --no-local --branch codex/issue-3-offline-verification . "$env:TEMP/andaaz-offline-9eb7768"
Set-Location "$env:TEMP/andaaz-offline-9eb7768"
$env:PATH = (Get-ChildItem "$env:LOCALAPPDATA/Microsoft/WinGet/Packages/Gyan.FFmpeg*" -Recurse -Filter ffmpeg.exe).DirectoryName + ';' + $env:PATH
uv sync --locked --offline --python 3.12
uv run --locked --offline python -m unittest discover -s tests -v
git status --porcelain
```

The [saved report](../evaluation/fixtures/clear/expected.json) contains the frozen fixture inputs' hashes, counts, synthetic semantic reviews and local re-look timing. The [replay instructions and failure case](../evaluation/README.md#replay-a-saved-three-arm-fixture-without-media) describe its limits. Live recording annotation, AWS usage, publication clearance and demo verification are deferred at the operator's request. Resume with source-only annotation when the operator supplies the private recording and consent scope.

## Recipe source navigation fix

From merged UI revision `09c75cc`, reproduced a source-switch regression using intercepted synthetic responses in headless Chrome. Returning from step six of an uploaded recipe to the five-step demo failed to render demo step one with the original component. Keying the recipe view by its media URL resets the selected step and guided state for each source.

`npm --prefix frontend run typecheck` and `npm --prefix frontend run build` passed. The targeted browser check passed at 375 px and 1366 px with no page errors after the fix. The same check failed against the original code. The persistent regression is included in `frontend/browser-check.js`, using its existing successful-upload fixture. This is local synthetic verification. The real recording and demo checks remain pending under issue #3.

At revision 1b07994, the required backend command, python -m unittest discover -s tests -v, also passed all 20 tests in 45.415 seconds using the locked temporary Python environment with FFmpeg on PATH.

## Issue 1 repeatable AWS smoke test

Added `python -m backend.aws_smoke` using the same worker and AWS configuration as the local API. The command requires explicit live confirmation, verifies private artifacts and emits counts and hashes suitable for a redacted progress note. The offline integration test verifies the command with mocked S3, Transcribe and Bedrock, plus the confirmation and required-inspection failure paths. See the [runbook](API.md). Live execution awaits approved inputs.

## 19 December · Integrated offline quickstart

From merged main revision `b156394`, checked the public README against the merged worker and frontend. Ran `UV_CACHE_DIR=/tmp/andaaz-m0-uv uv run --locked --offline python -m unittest discover -s tests -v` with loopback enabled: all 21 tests passed. Ran `npm --prefix frontend ci`, `npm --prefix frontend run typecheck` and `npm --prefix frontend run build`: all passed. Started local API and Vite in temporary processes and checked the fixture job, recipe JSON, cue JPEG and 206 byte-range playback through Vite's proxy. An initial request reached the proxy before the backend started; the readiness-aware rerun passed. The temporary processes and data were cleaned up. This is integrated synthetic verification. Live cooking footage and AWS checks remain open.

## 19 December · Demo and submission rehearsal

Starting from merged revision `8acac03`, updated the [demo and writeup draft](../evaluation/RELEASE.md) to match the verified frontend controls and current consent and live-run status. Added a report-driven comparison card that displays denominators, explicit synthetic provenance, missing measurements and additional re-look work. Verified the offline fixture render and reviewed a local Chrome screenshot. Ran the locked offline suite with loopback enabled using `uv run --locked --offline python -m unittest discover -s tests -v`; all 24 tests passed. No live footage or AWS service data was used. The final cut, scores and submission are pending issues #1, #3, #12, #13 and #14.

## 19 December · Reopen the measured recipe for the demo

From merged revision `1006312`, added a local `?job=<id>` frontend entry point and runbook steps for opening a completed smoke job using its private data directory. This allows the demonstration to use the same artifacts as the evaluated run. Verified `npm --prefix frontend run typecheck`, `npm --prefix frontend run build` and the complete `frontend/browser-check.js` suite using local API, Vite, Playwright and Chrome. Browser discovery of a real synthetic fixture and a simulated saved upload passed, including refresh, source switching, cue decoding and rejection of invalid links; no POST was issued while reopening those jobs. Ran `uv run --locked --offline python -m unittest discover -s tests -v` with loopback enabled; 24 tests passed. The live measured job and final demo remain pending.

## 20 December · Mumbai Whisper pilot

Started from `8cba328`. Added Whisper.cpp, kept its raw capture and timing offset separate, and used the existing playback-timed transcript and extraction pipeline. A source-authored synthetic clip was labelled before the adapter change. The real local Whisper process and mocked Bedrock completed that clip and saved a recipe. The audio lane was delayed and the normalized transcript began at 1204 ms. `uv run --locked --offline python -m unittest discover -s tests -v` passed 25 tests, including the pilot with mocked Bedrock and owner isolation. `npm --prefix frontend run typecheck` and `npm --prefix frontend run build` passed.

AWS returned an active Free Plan and eligible EC2 instances in `ap-south-1`. One `aws bedrock-runtime converse` request to `qwen.qwen3-vl-235b-a22b` successfully identified the colour in a generated test image and returned valid JSON. The response reported 103 input and 8 output tokens. `aws cloudformation validate-template --region ap-south-1 --template-body file://deploy/pilot.yaml` and `uvx cfn-lint -r ap-south-1 -t deploy/pilot.yaml` passed. The template, worker unit and proxy configuration are in [the deployment runbook](../deploy/README.md). The account preflight and template validation did not provision any resources.

An approved 30-second excerpt at 45–75 seconds of the source went through the Whisper pilot command in [the API runbook](API.md#run-the-live-aws-smoke-test). The first live response wrapped otherwise parseable JSON in a code fence and included one unsupported quote. The worker now accepts a single enclosing fence and drops unsupported Whisper quotes using the existing evidence rules. Reused the saved speech response and used only the remaining authorized vision call. The smoke test passed with five transcript segments, four visual events, six recipe steps and no selected visual cues. The two Bedrock calls reported 2617 input and 788 output tokens. Verified a `200` recipe and `206` video range through the local frontend proxy. These are counts from one live clip. Accuracy and cue usefulness remain unevaluated. Source and model outputs are in ignored private storage.
