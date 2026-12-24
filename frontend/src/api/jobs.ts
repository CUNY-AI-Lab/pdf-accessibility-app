import {
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import type {
  AppliedChange,
  Job,
  Pipeline,
  ReviewTask,
  ValidationReport,
} from "../types";
import type { Budget } from "../state/budget";
import { jobPollInterval, jobRevision, loadReviewSnapshot, outputReady, projectReviewContext } from "../state/jobView";
import { ApiError, apiFetch } from "./client";

// ── Queries ──

export function useJobs(status?: string) {
  return useQuery({
    queryKey: ["jobs", status],
    queryFn: () =>
      apiFetch<{ jobs: Job[]; total: number }>(
        `/jobs${status ? `?status=${status}` : ""}`,
      ),
    refetchInterval: (query) => {
      const data = query.state.data as { jobs: Job[]; total: number } | undefined;
      return data?.jobs.some((job) => job.status === "queued" || job.status === "processing")
        ? 5000
        : false;
    },
  });
}

export function useJob(id: string) {
  return useQuery({
    queryKey: ["jobs", id],
    queryFn: () => apiFetch<Job>(`/jobs/${id}`),
    refetchInterval: (query) => {
      const job = query.state.data as Job | undefined;
      return jobPollInterval(job);
    },
  });
}


export function useResolveReviewTask(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ taskId }: { taskId: number }) =>
      apiFetch<{ status: string; message: string; job_status: string }>(
        `/jobs/${jobId}/review-tasks/${taskId}/resolve`,
        { method: "POST" },
      ),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}



export function useKeepAppliedChange(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ changeId }: { changeId: number }) =>
      apiFetch<{ status: string; message: string; job_status: string }>(
        `/jobs/${jobId}/applied-changes/${changeId}/keep`,
        { method: "POST" },
      ),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useUndoAppliedChange(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ changeId }: { changeId: number }) =>
      apiFetch<{ status: string; message: string; job_status: string }>(
        `/jobs/${jobId}/applied-changes/${changeId}/undo`,
        { method: "POST" },
      ),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useReviseAppliedChange(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ changeId, feedback }: { changeId: number; feedback?: string }) =>
      apiFetch<{ status: string; message: string; job_status: string }>(
        `/jobs/${jobId}/applied-changes/${changeId}/revise`,
        {
          method: "POST",
          body: JSON.stringify({ feedback }),
        },
      ),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

export function useEditAppliedChange(jobId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ changeId, text }: { changeId: number; text: string }) =>
      apiFetch<{ status: string; message: string; job_status: string }>(
        `/jobs/${jobId}/applied-changes/${changeId}/edit`,
        {
          method: "POST",
          body: JSON.stringify({ text }),
        },
      ),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}


// ── Mutations ──

export function useCreateJobs() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ file, pipeline, pages, email }: { file: File; pipeline: Pipeline; pages?: number | null; email: boolean }) => apiFetch<{ jobs: Job[] }>(
      `/jobs?filename=${encodeURIComponent(file.name)}${pipeline === "standard" ? "" : `&pipeline=${pipeline}`}${pages ? `&pages=${pages}` : ""}${email ? "&email=1" : ""}`,
      { method: "POST", headers: { "Content-Type": "application/pdf" }, body: file },
    ),
    onSettled: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["jobs"] }),
      queryClient.invalidateQueries({ queryKey: ["budget"] }),
    ]),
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

export function useDeleteJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: string) =>
      apiFetch<void>(`/jobs/${jobId}`, { method: "DELETE" }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["jobs"] }),
  });
}

/** One cache entry for the entire review context, scoped to observed output. */
export function useReviewContext(job?: Job) {
  const query = useQuery({
    queryKey: ["jobs", job?.id, "review-context", job ? jobRevision(job) : null],
    enabled: outputReady(job),
    queryFn: async () => {
      if (!job) throw new Error("Review needs a job");
      const read = <T,>(path: string) => apiFetch<T>(`/jobs/${job.id}${path}`, { cache: "no-store" });
      type Data = { repair?: { compliant: boolean; page_count: number } | null; tasks: ReviewTask[]; figures: AppliedChange[]; changes: AppliedChange[]; validation: ValidationReport };
      try {
        const snapshot = await read<{ revision: string; data: Data }>("/review-context");
        if (snapshot.revision !== jobRevision(job)) throw new Error("Output changed while loading review details");
        return snapshot;
      } catch (error) {
        // A cached app can reach an older Worker during a rollout.
        if (!(error instanceof ApiError) || error.status !== 404) throw error;
      }
      return loadReviewSnapshot(job, () => read<Job>(""), async () => {
        const [tasks, changes, figures, validation] = await Promise.all([
          read<ReviewTask[]>("/review-tasks"), read<AppliedChange[]>("/applied-changes"),
          read<AppliedChange[]>("/figure-changes"), read<ValidationReport>("/download/report"),
        ]);
        return { tasks, changes, figures, validation, repair: null };
      });
    },
    refetchInterval: false,
  });
  return projectReviewContext(job, query);
}
