import type { QueryClient } from "@tanstack/react-query";

/** The request never got an answer. */
export class ConnectionError extends Error {
  constructor() {
    super("The app can't be reached. Check your connection, then try again.");
    this.name = "ConnectionError";
  }
}

/** Refusals that say nothing about the thing asked for, only that it can't be answered yet. */
const PASSING = [429, 502, 503, 504, 520, 521, 522, 523, 524];

export function isPassing(error: unknown): boolean {
  if (error instanceof ConnectionError) return true;
  return error instanceof Error && "status" in error && typeof error.status === "number" && PASSING.includes(error.status);
}

/**
 * Reading waits out a lost connection for as long as it lasts: what is already
 * on the page stays, and it catches up by itself. Other failures get one retry.
 */
export const reading = {
  retry: (failures: number, error: Error) => isPassing(error) || failures < 1,
  retryDelay: (failures: number) => Math.min(1000 * 2 ** failures, 10_000),
};

/** Whether something the page shows is waiting for the app to answer again. */
export function waitingToReconnect(client: QueryClient): boolean {
  return client.getQueryCache().getAll().some((query) =>
    query.isActive() && (query.state.fetchStatus === "paused" || (query.state.fetchStatus === "fetching" && isPassing(query.state.fetchFailureReason))));
}
