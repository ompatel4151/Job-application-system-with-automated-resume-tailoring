// Typed API client. Calls are made to the app's own /api routes, which are
// proxied server-side to the FastAPI backend (see src/app/api/[...path]).
// The browser therefore never talks to the backend directly and never sees
// the backend API key.
import { listPath } from "./pages";
import type {
  ApplicationCreate,
  ResumeContent,
  ApplicationOut,
  ApplicationPage,
  ApplicationStatus,
  ApplicationUpdate,
  AtsReport,
  Fact,
  FactsSaved,
  MemoryOut,
  PipelineStats,
  ResumeCreate,
  ResumeOut,
  ResumePage,
  TailoredResumeOut,
  TailoredResumePage,
} from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  // A file upload (FormData) needs the browser to set its own multipart
  // Content-Type, boundary included; everything else is JSON.
  const json = !(init?.body instanceof FormData);
  const res = await fetch(`/api${path}`, {
    ...init,
    headers: {
      ...(json ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers ?? {}),
    },
    cache: "no-store",
  });

  // Session expired or signed out in another tab: back to the sign-in page.
  if (res.status === 401 && typeof window !== "undefined") {
    // A full reload on purpose: this helper runs outside React, and the reload
    // drops every cached query from the old session.
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination
    window.location.assign("/login");
  }

  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      // Non-JSON error body; keep the status text.
    }
    throw new ApiError(detail, res.status);
  }

  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

// A create sent with the same key twice is only performed once by the backend.
// Callers keep one key per user action and reuse it if they retry.
function idempotencyHeader(key?: string): Record<string, string> {
  return key ? { "Idempotency-Key": key } : {};
}

// Only with STREAMING_TAILORING on in the backend (PLAN_STREAMING.md), so it
// isn't in the generated schema.
type TailoringJob = {
  status: "queued" | "succeeded" | "failed";
  tailored_resume_id: number | null;
  error: string | null;
};

const POLL_MS = 2_000;
const MAX_POLLS = 150; // 5 minutes

// Wait for a queued tailoring. Giving up is safe: trying again with the same
// idempotency key picks up the same job.
async function finishedJob(jobId: string): Promise<TailoredResumeOut> {
  for (let i = 0; i < MAX_POLLS; i++) {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    const job = await http<TailoringJob>(`/tailoring-jobs/${jobId}`);
    if (job.status === "succeeded") {
      return http<TailoredResumeOut>(`/tailored/${job.tailored_resume_id}`);
    }
    if (job.status === "failed") throw new ApiError(job.error ?? "Tailoring failed.", 502);
  }
  throw new ApiError("Still tailoring. Try again in a minute to see the result.", 504);
}

export const api = {
  // Applications
  // Lists are cursor-paginated: pass the previous page's next_cursor.
  listApplications: (status?: ApplicationStatus, cursor?: string) =>
    http<ApplicationPage>(listPath("/applications", { status, cursor })),
  getApplication: (id: number) => http<ApplicationOut>(`/applications/${id}`),
  createApplication: (body: ApplicationCreate, idempotencyKey?: string) =>
    http<ApplicationOut>(`/applications`, {
      method: "POST",
      headers: idempotencyHeader(idempotencyKey),
      body: JSON.stringify(body),
    }),
  updateApplication: (id: number, body: ApplicationUpdate) =>
    http<ApplicationOut>(`/applications/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteApplication: (id: number) =>
    http<void>(`/applications/${id}`, { method: "DELETE" }),
  stats: () => http<PipelineStats>(`/applications/stats`),

  // Resumes
  listResumes: (cursor?: string) =>
    http<ResumePage>(listPath("/resumes", { cursor })),
  // Reads a PDF or image into resume content. Saves nothing: the user reviews
  // the result first.
  parseResume: (file: File) => {
    const body = new FormData();
    body.append("file", file);
    return http<ResumeContent>(`/resumes/parse`, { method: "POST", body });
  },
  createResume: (body: ResumeCreate, idempotencyKey?: string) =>
    http<ResumeOut>(`/resumes`, {
      method: "POST",
      headers: idempotencyHeader(idempotencyKey),
      body: JSON.stringify(body),
    }),

  // Tailoring
  tailor: async (applicationId: number, resumeId?: number, idempotencyKey?: string) => {
    const res = await http<TailoredResumeOut | { job_id: string }>(
      `/applications/${applicationId}/tailor`,
      {
        method: "POST",
        headers: idempotencyHeader(idempotencyKey),
        body: JSON.stringify({ resume_id: resumeId ?? null }),
      },
    );
    return "job_id" in res ? finishedJob(res.job_id) : res;
  },
  // Rule-based ATS readiness of a tailored resume (no LLM call).
  atsCheck: (tailoredId: number) => http<AtsReport>(`/tailored/${tailoredId}/ats`),
  listTailored: (applicationId: number, cursor?: string) =>
    http<TailoredResumePage>(
      listPath(`/applications/${applicationId}/tailored`, { cursor }),
    ),

  // Agent data: the fact sheet (replaced whole) and the agent's memories.
  listFacts: () => http<Fact[]>(`/facts`),
  replaceFacts: (facts: Fact[]) =>
    http<FactsSaved>(`/facts`, { method: "POST", body: JSON.stringify({ facts }) }),
  deleteFact: (id: string) =>
    http<void>(`/facts/${encodeURIComponent(id)}`, { method: "DELETE" }),
  listMemories: () => http<MemoryOut[]>(`/memories`),
  createMemory: (text: string) =>
    http<MemoryOut>(`/memories`, { method: "POST", body: JSON.stringify({ text }) }),
  deleteMemory: (id: number) => http<void>(`/memories/${id}`, { method: "DELETE" }),
};
