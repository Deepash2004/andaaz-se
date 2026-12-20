import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  CookingPot,
  Upload,
  ChevronRight,
  ChevronLeft,
  AudioLines,
  Eye,
  Scan,
  Flag,
  Play,
  Pause,
  Lightbulb,
  LoaderCircle,
  ArrowLeft,
  Clock3,
  ListOrdered,
  TriangleAlert,
  Check,
  Volume2,
  VolumeX,
  Maximize,
} from "lucide-react";
import {
  DIRECT_S3_UPLOAD,
  run,
  savedJob,
  type Result,
  type RequestJob,
} from "./api";
import {
  beginSignIn,
  completeAuthCallback,
  isAuthEnabled,
  isSignedIn,
  signOut,
} from "./auth";
import "@fontsource-variable/dm-sans";
import "@fontsource-variable/fraunces";
import "./style.css";

function App() {
  const [result, setResult] = useState<Result>();
  const [upload, setUpload] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const [authed, setAuthed] = useState(() => isSignedIn());
  const current = useRef<AbortController | null>(null);
  const last = useRef<RequestJob>({});
  const demo = useRef<Result | null>(null);
  async function start(job: RequestJob) {
    current.current?.abort();
    const controller = (current.current = new AbortController());
    last.current = job;
    setResult(undefined);
    setUpload(false);
    setError("");
    setStatus(
      job.url
        ? "Checking status"
        : job.file
          ? "Uploading video"
          : "Opening synthetic demo",
    );
    try {
      const data = await run(job, controller.signal, setStatus);
      if (controller.signal.aborted) return;
      if (data.mode === "fixture") demo.current = data;
      setResult(data);
    } catch (e) {
      if (!controller.signal.aborted)
        setError(e instanceof Error ? e.message : "Connection failed");
    }
  }
  function clearSavedLink() {
    const url = new URL(window.location.href);
    if (url.searchParams.has("job")) {
      url.searchParams.delete("job");
      window.history.replaceState(null, "", url);
    }
  }
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const signedIn = await completeAuthCallback();
        if (!active) return;
        setAuthed(signedIn);
        if (signedIn) start(savedJob(window.location.search) ?? {});
      } catch (e) {
        if (!active) return;
        clearSavedLink();
        setError(e instanceof Error ? e.message : "Invalid saved job link.");
      }
    })();
    return () => {
      active = false;
      current.current?.abort();
    };
  }, []);
  function back() {
    clearSavedLink();
    current.current?.abort();
    setUpload(false);
    setError("");
    last.current = {};
    if (demo.current) setResult({ ...demo.current });
    else start({});
  }
  return (
    <>
      <header>
        <div className="wrap bar">
          <div className="brand">
            <CookingPot size={34} />
            Andaaz Se
          </div>
          {!authed ? (
            <button className="solid" onClick={() => void beginSignIn()}>
              Sign in
            </button>
          ) : upload || result?.mode === "upload" || last.current.resume ? (
            <button onClick={back}>
              <ArrowLeft />
              Synthetic demo
            </button>
          ) : (
            <button
              className="solid"
              onClick={() => {
                clearSavedLink();
                current.current?.abort();
                setUpload(true);
              }}
            >
              <Upload />
              Upload video
            </button>
          )}
        </div>
      </header>
      <main className="wrap">
        {!authed ? (
          <section className="panel center" role="status">
            {error ? (
              <>
                <TriangleAlert />
                <h1>Sign-in required</h1>
                <p>{error}</p>
              </>
            ) : (
              <>
                <CookingPot size={34} />
                <h1>Invite-only preview</h1>
                <p>Sign in with your invited account to view or upload recipes.</p>
              </>
            )}
            <button className="solid" onClick={() => void beginSignIn()}>
              Sign in
            </button>
          </section>
        ) : upload ? (
          <UploadForm submit={start} />
        ) : result ? (
          <Recipe key={result.media_url} data={result} />
        ) : (
          <section className="panel center" role="status">
            {error ? (
              <>
                <TriangleAlert />
                <h1>Recipe unavailable</h1>
                <p>{error}</p>
                {error === "Reload the page to sign in again." &&
                isAuthEnabled() ? (
                  <button className="solid" onClick={() => void beginSignIn()}>
                    Sign in again
                  </button>
                ) : (
                  <button onClick={() => start(last.current)}>Retry</button>
                )}
                {last.current.file && (
                  <button onClick={back}>Synthetic demo</button>
                )}
                {isAuthEnabled() && (
                  <button onClick={() => signOut()}>Sign out</button>
                )}
              </>
            ) : (
              <>
                <LoaderCircle className="spin" />
                <h2>{status}…</h2>
                {last.current.file && (
                  <button onClick={back}>Leave job and view demo</button>
                )}
              </>
            )}
          </section>
        )}
      </main>
    </>
  );
}
function UploadForm({ submit }: { submit: (job: RequestJob) => void }) {
  const [file, set] = useState<File>();
  const invalid =
    file &&
    (!file.size ||
      !file.name.toLowerCase().endsWith(".mp4") ||
      file.size > 150 * 1024 ** 2);
  return (
    <form
      className="panel center"
      onSubmit={(e) => {
        e.preventDefault();
        if (file && !invalid) submit({ file, key: crypto.randomUUID() });
      }}
    >
      <h1>Upload a cooking video</h1>
      <p>MP4 · Up to 5 minutes · 150 MiB maximum</p>
      <input
        aria-label="Cooking video"
        type="file"
        required
        accept="video/mp4,.mp4"
        onChange={(e) => set(e.target.files?.[0])}
      />
      {invalid && (
        <p role="alert">Choose a non-empty MP4 within the size limit.</p>
      )}
      <p>
        {DIRECT_S3_UPLOAD
          ? "Your video is uploaded privately to Amazon S3 and processed asynchronously with Amazon Transcribe and Amazon Bedrock."
          : "The local worker stores your video. Recipe extraction requires AWS and sends the video there when enabled."}
      </p>
      <label>
        <input type="checkbox" required /> I have permission to process this
        recording.
      </label>
      <button className="solid" disabled={!file || invalid}>
        Create recipe <ChevronRight />
      </button>
    </form>
  );
}
const clock = (seconds: number) =>
  Math.floor(seconds / 60) +
  ":" +
  String(Math.floor(seconds % 60)).padStart(2, "0");
const stamp = (ms: number) =>
  clock(ms / 1000) +
  "." +
  String(ms % 1000)
    .padStart(3, "0")
    .replace(/0{1,2}$/, "");
function Recipe({ data }: { data: Result }) {
  const { recipe, alignment } = data;
  const { steps, ingredients } = recipe;
  const demo = data.mode === "fixture";
  const [index, set] = useState(0),
    [guided, guide] = useState(false),
    [done, finish] = useState(false);
  const [playing, play] = useState(false),
    [time, tick] = useState(0),
    [duration, length] = useState(0),
    [muted, mute] = useState(false),
    [problem, warn] = useState("");
  const video = useRef<HTMLVideoElement>(null);
  const step = steps[index];
  const ingredient = ingredients.find((i) =>
    step.action_ms != null
      ? i.visual_ms === step.action_ms && i.speech_ms === step.speech_ms
      : step.speech_ms != null && i.speech_ms === step.speech_ms,
  );
  const phrase =
    ingredient?.original_phrase ??
    (step.action_ms === null && step.speech_ms !== null
      ? step.instruction
      : null);
  const review =
    alignment.some((a) => a.match_type === "uncertain_match") ||
    recipe.uncertainties.length > 0;
  function seek(ms: number, auto = true) {
    const v = video.current!;
    v.currentTime = ms / 1000;
    tick(v.currentTime);
    if (auto) v.parentElement?.scrollIntoView({ block: "nearest" });
    if (auto)
      v.play().catch((e) => {
        if (e.name !== "AbortError")
          warn("Playback unavailable. Check the video format.");
      });
    else v.pause();
  }
  function select(n: number) {
    set(n);
    finish(false);
    const s = steps[n];
    seek(s.speech_ms ?? s.action_ms ?? 0, false);
  }
  return (
    <div className={guided ? "guided" : ""}>
      <div className="intro">
        <div>
          <div className="meta">
            <span className="tag">
              {demo ? "Synthetic demo" : "Uploaded video"}
            </span>
            <ListOrdered />
            {steps.length} steps <Clock3 />
            {clock(duration)}
          </div>
          <h1>{recipe.title}</h1>
        </div>
        <button aria-pressed={guided} onClick={() => guide(!guided)}>
          <Scan />
          {guided ? "Exit guided mode" : "Guided cooking"}
        </button>
      </div>
      <div className="layout">
        <div className="source">
          <div className="player">
            <video
              ref={video}
              aria-label={
                demo ? "Silent synthetic timeline" : "Original recording"
              }
              src={data.media_url}
              playsInline
              muted={muted}
              onLoadedMetadata={(e) => length(e.currentTarget.duration)}
              onTimeUpdate={(e) => tick(e.currentTarget.currentTime)}
              onPlay={() => play(true)}
              onPause={() => play(false)}
              onError={() => warn("This video could not be loaded.")}
            />
            {demo && <div className="art" />}
            <button
              className="toggle"
              aria-label={playing ? "Pause video" : "Play video"}
              onClick={() =>
                playing
                  ? video.current?.pause()
                  : seek(time >= duration ? 0 : time * 1000)
              }
            >
              {playing ? <Pause /> : <Play />}
            </button>
            <div className="controls">
              <span>
                {clock(time)} / {clock(duration)}
              </span>
              <input
                aria-label="Video position"
                type="range"
                min="0"
                max={duration}
                step=".001"
                value={time}
                onChange={(e) => seek(+e.target.value * 1000, playing)}
              />
              {!demo && (
                <button
                  aria-label={muted ? "Unmute" : "Mute"}
                  onClick={() => mute(!muted)}
                >
                  {muted ? <VolumeX /> : <Volume2 />}
                </button>
              )}
              <button
                aria-label="Full screen"
                onClick={() =>
                  document.fullscreenElement
                    ? document.exitFullscreen()
                    : video.current?.parentElement?.requestFullscreen?.()
                }
              >
                <Maximize />
              </button>
            </div>
          </div>
          {problem && <p role="alert">{problem}</p>}
          {demo && (
            <small>
              Illustrated demo · The sample video has no sound or footage.
            </small>
          )}
        </div>
        <section className="panel active">
          <div aria-live="polite">
            <div className="eyebrow">
              {done ? "Complete" : `Step ${index + 1} of ${steps.length}`}
              <div className="dots">
                {steps.map((_, i) => (
                  <i key={i} className={i <= index ? "filled" : ""} />
                ))}
              </div>
            </div>
            <h2>{done ? "All steps reviewed" : step.instruction}</h2>
            {!done && (
              <>
                <p className="quote">
                  {phrase
                    ? "“" + phrase + "”"
                    : step.speech_ms == null
                      ? "Needs review · No linked speech"
                      : "Transcript excerpt unavailable"}
                </p>
                <p className="amount">
                  {!ingredient || ingredient.quantity_status === "unspecified"
                    ? "Quantity unspecified"
                    : ingredient.quantity_status === "relative_estimate"
                      ? "Estimated · " +
                        (ingredient.relative_reference ??
                          ingredient.quantity_text ??
                          "Unresolved")
                      : (ingredient.quantity_text ?? "Quantity unresolved")}
                </p>
              </>
            )}
          </div>
          {!done && (
            <>
              <div className="actions">
                {(
                  [
                    ["Hear the cook", step.speech_ms, AudioLines],
                    ["See the action", step.action_ms, Eye],
                  ] as const
                ).map(([label, ms, Icon]) => (
                  <button
                    key={label}
                    disabled={ms == null}
                    onClick={() => ms != null && seek(ms)}
                  >
                    <Icon />
                    {label}
                    <small>{ms == null ? "Unavailable" : stamp(ms)}</small>
                  </button>
                ))}
              </div>
              {step.cue_ms != null ? (
                <button
                  className="cue"
                  onClick={() => seek(step.cue_ms!, false)}
                >
                  {!demo && step.cue_image_url ? (
                    <img src={step.cue_image_url} alt="Before the action" />
                  ) : (
                    <Lightbulb />
                  )}
                  <span>
                    <b>Before the action · {stamp(step.cue_ms)}</b>
                    {step.cue_description}
                  </span>
                  <ChevronRight />
                </button>
              ) : (
                <p className="missing">No pre-action cue available</p>
              )}
            </>
          )}
          <div className="nav">
            <button
              disabled={!index && !done}
              aria-label="Previous step"
              onClick={() => select(done ? index : index - 1)}
            >
              <ChevronLeft />
            </button>
            <button
              className="solid"
              onClick={() =>
                done
                  ? select(0)
                  : index + 1 < steps.length
                    ? select(index + 1)
                    : (video.current?.pause(), finish(true))
              }
            >
              {done
                ? "Start again"
                : index + 1 === steps.length
                  ? "Finish"
                  : "Next step"}
              {index + 1 === steps.length && !done ? (
                <Check />
              ) : (
                <ChevronRight />
              )}
            </button>
          </div>
        </section>
      </div>
      <div className="sub">
        <h3>Recipe steps</h3>
        {review && (
          <a href="#review">
            <Flag />
            Needs review
          </a>
        )}
      </div>
      {!guided && (
        <nav>
          {steps.map((s, i) => (
            <button
              key={i}
              aria-current={index === i ? "step" : undefined}
              onClick={() => {
                select(i);
                video.current?.parentElement?.scrollIntoView({
                  block: "nearest",
                });
              }}
            >
              <b>{i + 1}</b>
              <span>
                {s.instruction}
                <small>
                  {s.speech_ms == null || s.action_ms == null
                    ? "Needs review"
                    : s.action_ms != null
                      ? stamp(s.action_ms)
                      : ""}
                </small>
              </span>
            </button>
          ))}
        </nav>
      )}
      <details>
        <summary>Source transcript excerpts</summary>
        {steps
          .filter((s) => s.action_ms === null && s.speech_ms != null)
          .map((s, i) => (
            <button key={i} onClick={() => seek(s.speech_ms!)}>
              {stamp(s.speech_ms!)} · {s.instruction}
            </button>
          ))}
        {ingredients
          .filter((i) => i.original_phrase && i.speech_ms != null)
          .map((i, n) => (
            <button key={n} onClick={() => seek(i.speech_ms!)}>
              {stamp(i.speech_ms!)} · {i.original_phrase}
            </button>
          ))}
        <p>Only linked excerpts are available.</p>
      </details>
      {review && (
        <aside id="review">
          <strong>Needs review</strong> · Some words could not be matched
          confidently to an action. Check the source before cooking.
          {recipe.uncertainties.map((u, i) => (
            <div key={i}>{u}</div>
          ))}
        </aside>
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
