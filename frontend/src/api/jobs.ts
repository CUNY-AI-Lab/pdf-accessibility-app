import {
  keepPreviousData,
  queryOptions,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import type {
  AppliedChange,
  Job,
  RepairCheck,
  ReviewTask,
  ValidationReport,
} from "../types";
import type { Budget } from "../state/budget";
import { jobPollInterval, jobRevision, outputReady, projectReviewContext } from "../state/jobView";
import { signInRenewed } from "../state/signIn";
import { apiFetch } from "./client";

type JobList = { jobs: Job[]; total: number; sign_in_ending?: boolean };
type ActionReply = { job_status: string };
type Decision = "keep" | "undo" | "revise" | "edit" | "mark-decorative";

/**
 * Read the jobs again after an action. One that worked is over once the page
 * shows it; one that failed says so at once, even while nothing can be read.
 */
async function refreshJobs(client: QueryClient, error: Error | null): Promise<void> {
  const read = client.invalidateQueries({ queryKey: ["jobs"] });
  if (error === null) await read;
}

/** Send a file as the body of a request. */
async function sendPdf<T>(path: string, file: File): Promise<T> {
  // A file saved again since it was chosen can no longer be read, which the
  // request itself would report as a lost connection.
  await file.slice(0, 1).arrayBuffer().catch(() => {
    throw new Error("This file changed after you chose it. Choose it again.");
  });
  return apiFetch<T>(path, { method: "POST", headers: { "Content-Type": "application/pdf" }, body: file });
}

// ── Queries ──

/** Whether the person has signed in again. The read also carries a new sign-in to their files waiting in line. */
export async function checkSignIn(): Promise<null> {
  const { sign_in_ending } = await apiFetch<JobList>("/jobs");
  if (sign_in_ending === false) signInRenewed();
  return null;
}

export const jobListQuery = queryOptions({
  queryKey: ["jobs", "list"],
  queryFn: () => apiFetch<JobList>("/jobs"),
});

export const jobQuery = (id: string) => queryOptions({
  queryKey: ["jobs", id],
  queryFn: () => apiFetch<Job>(`/jobs/${id}`),
});

export function useJobs() {
  return useQuery({
    ...jobListQuery,
    refetchInterval: (query) =>
      query.state.data?.jobs.some((job) => job.status === "queued" || job.status === "processing") ? 5000 : false,
  });
}

export function useJob(id: string) {
  return useQuery({
    ...jobQuery(id),
    refetchInterval: (query) => jobPollInterval(query.state.data),
  });
}

/** Read once files are chosen. Without an answer the page just doesn't mention the budget. */
export function useBudget(enabled: boolean) {
  return useQuery({ queryKey: ["budget"], queryFn: () => apiFetch<Budget>("/budget"), enabled, retry: false, staleTime: 60_000 }).data;
}

/** What this installation of the app offers. */
export function useOptions() {
  return useQuery({ queryKey: ["options"], queryFn: () => apiFetch<{ email_when_done: boolean }>("/options"), retry: false, staleTime: Infinity }).data;
}

export type ReviewData = {
  repair?: RepairCheck | null;
  tasks: ReviewTask[];
  figures: AppliedChange[];
  changes: AppliedChange[];
  validation: ValidationReport;
};

/** One cache entry for the entire review context, scoped to observed output. */
export function useReviewContext(job?: Job) {
  const query = useQuery({
    queryKey: ["jobs", job?.id, "review-context", job ? jobRevision(job) : null],
    enabled: outputReady(job),
    queryFn: async () => {
      if (!job) throw new Error("Review needs a job");
      const snapshot = await apiFetch<{ revision: string; data: ReviewData }>(`/jobs/${job.id}/review-context`, { cache: "no-store" });
      if (snapshot.revision !== jobRevision(job)) throw new Error("Output changed while loading review details");
      return snapshot;
    },
    refetchInterval: false,
    placeholderData: keepPreviousData,
  });
  return projectReviewContext(job, query);
}

// ── Mutations ──

/** Decide about one image. Everything but "keep" has the PDF made again. */
export function useDecide(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ changeId, decision, body }: { changeId: number; decision: Decision; body?: { text: string } | { feedback: string } }) =>
      apiFetch<ActionReply>(`/jobs/${jobId}/applied-changes/${changeId}/${decision}`, { method: "POST", body: body && JSON.stringify(body) }),
    onSettled: (_data, error) => refreshJobs(queryClient, error),
  });
}

/** Set several descriptions together, so the PDF is made again once. */
export function useDescribeSeveral(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ updated, edits }: { updated: string; edits: Record<number, string> }) =>
      apiFetch<ActionReply>(`/jobs/${jobId}/figure-edits`, {
        method: "POST",
        body: JSON.stringify({ type: "batch_edit", updated_at: updated, edits: Object.entries(edits).map(([id, text]) => ({ change_id: Number(id), text })) }),
      }),
    onSettled: (_data, error) => refreshJobs(queryClient, error),
  });
}

/** Mark an issue as resolved, or put it back. */
export function useMarkReviewTask(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ taskId, verb }: { taskId: number; verb: "resolve" | "reopen" }) =>
      apiFetch<ActionReply>(`/jobs/${jobId}/review-tasks/${taskId}/${verb}`, { method: "POST" }),
    onSettled: (_data, error) => refreshJobs(queryClient, error),
  });
}

/** Have a copy the person fixed themselves checked. */
export function useCheckRepair(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ file, updated }: { file: File; updated: string }) =>
      sendPdf<ActionReply>(`/jobs/${jobId}/check-repair?filename=${encodeURIComponent(file.name)}&updated_at=${encodeURIComponent(updated)}`, file),
    onSettled: (_data, error) => refreshJobs(queryClient, error),
  });
}

export function useCreateJobs() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ file, pages, email }: { file: File; pages?: number | null; email: boolean }) =>
      sendPdf<{ jobs: Job[] }>(`/jobs?filename=${encodeURIComponent(file.name)}${pages ? `&pages=${pages}` : ""}${email ? "&email=1" : ""}`, file),
    onSettled: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["jobs"] }),
      queryClient.invalidateQueries({ queryKey: ["budget"] }),
    ]),
  });
}

export function useDeleteJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: string) =>
      apiFetch<void>(`/jobs/${jobId}`, { method: "DELETE" }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}
