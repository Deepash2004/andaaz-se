import { getAuthHeaders } from "./auth";

const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
export const DIRECT_S3_UPLOAD =
  import.meta.env.VITE_DIRECT_S3_UPLOAD === "true";

function apiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  return `${API_BASE}${path}`;
}

type Time = number | null;
export type Step = {
  instruction: string;
  speech_ms: Time;
  action_ms: Time;
  cue_ms: Time;
  cue_description: string | null;
  cue_image_url?: string | null;
};
type Ingredient = {
  name: string;
  original_phrase: string | null;
  quantity_status: "stated" | "unspecified" | "relative_estimate";
  quantity_text: string | null;
  relative_reference: string | null;
  speech_ms: Time;
  visual_ms: Time;
};
export type Result = {
  mode: "fixture" | "upload";
  media_url: string;
  recipe: {
    title: string;
    steps: Step[];
    ingredients: Ingredient[];
    uncertainties: string[];
  };
  alignment: { match_type: string }[];
};
export type RequestJob = {
  file?: File;
  key?: string;
  url?: string;
  resume?: boolean;
};

export function savedJob(search: string): RequestJob | null {
  const params = new URLSearchParams(search);
  if (!params.has("job")) return null;
  const id = params.get("job") ?? "";
  if (!/^[0-9a-f]{32}$/.test(id)) {
    throw new Error("Invalid saved job link. Open a local job ID.");
  }
  return { url: "/api/jobs/" + id, resume: true };
}
const errors: Record<string, string> = {
  aws_processing_unavailable:
    "Cloud processing is off. The worker cannot extract a recipe from this upload.",
  invalid_media: "Choose a playable MP4 up to five minutes long.",
  upload_size_limit: "Choose an MP4 up to 150 MiB.",
  expected_mp4: "Choose an MP4 video.",
  no_speech_detected: "Choose a video with audible cooking instructions.",
  queue_full: "The worker is busy. Try uploading again in a moment.",
  queue_unavailable: "The job queue is temporarily unavailable. Please retry.",
  pilot_upload_limit: "This pilot has reached its upload limit.",
  sign_in_required: "Reload the page to sign in again.",
  not_found: "This job is no longer available.",
};
async function request<T>(
  url: string,
  signal: AbortSignal,
  options?: RequestInit,
): Promise<T> {
  const response = await fetch(apiUrl(url), {
    ...options,
    headers: {
      ...getAuthHeaders(),
      ...(options?.headers ?? {}),
    },
    signal: AbortSignal.any([signal, AbortSignal.timeout(90000)]),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok || !data)
    throw new Error(
      errors[data?.error] ??
        data?.error ??
        "Check that the API worker is running.",
    );
  return data;
}
export async function run(
  job: RequestJob,
  signal: AbortSignal,
  update: (message: string) => void,
) {
  const { file, key } = job;
  if (!job.url) {
    if (file && DIRECT_S3_UPLOAD) {
      update("Preparing upload");
      const grant = await request<{ upload_id: string; upload_url: string }>(
        "/api/uploads",
        signal,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ size: file.size, content_type: "video/mp4" }),
        },
      );
      update("Uploading video to S3");
      const put = await fetch(grant.upload_url, {
        method: "PUT",
        headers: { "Content-Type": "video/mp4" },
        body: file,
        signal: AbortSignal.any([signal, AbortSignal.timeout(300000)]),
      });
      if (!put.ok) throw new Error("Video upload to S3 failed.");
      update("Queueing video");
      const created = await request<{ status_url: string }>(
        "/api/jobs",
        signal,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Idempotency-Key": key!,
          },
          body: JSON.stringify({ upload_id: grant.upload_id }),
        },
      );
      job.url = created.status_url;
    } else {
      const created = await request<{ status_url: string }>(
        file ? "/api/jobs" : "/api/fixtures",
        signal,
        {
          method: "POST",
          body: file,
          headers: file
            ? { "Content-Type": "video/mp4", "Idempotency-Key": key! }
            : undefined,
        },
      );
      job.url = created.status_url;
    }
  }
  while (!signal.aborted) {
    const state = await request<{
      status: string;
      error: string;
      mode?: string;
    }>(job.url, signal);
    if (state.status === "failed")
      throw new Error(
        errors[state.error] ?? state.error ?? "Processing failed.",
      );
    if (state.status === "ready") {
      const data = await request<Result>(job.url + "/recipe", signal);
      const expectedMode = job.resume
        ? state.mode
        : file
          ? "upload"
          : "fixture";
      if (
        !["upload", "fixture"].includes(expectedMode ?? "") ||
        data.mode !== expectedMode
      )
        throw new Error("Unexpected recipe source.");
      if (!data.recipe.steps.length)
        throw new Error("No cooking steps were found.");
      return data;
    }
    if (!["queued", "processing"].includes(state.status))
      throw new Error("Unknown worker status.");
    update(
      state.status === "queued" ? "Queued for processing" : "Processing video",
    );
    await new Promise((resolve) => setTimeout(resolve, 850));
  }
  throw signal.reason;
}
