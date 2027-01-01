import { ConnectionError } from "../state/connection";
import { responseOutcome } from "../state/request";
import { signInEnded, signInEnding, signInWorked } from "../state/signIn";

/** Where the app is mounted, without the slash at the end: "" or "/pdf-accessibility". */
const APP_BASE_PATH = import.meta.env.BASE_URL.replace(/\/$/, "");

export const ROUTER_BASENAME = APP_BASE_PATH || undefined;

export function apiUrl(path: string): string {
  return `${APP_BASE_PATH}/api${path}`;
}

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

export async function apiFetch<T>(
  path: string,
  options?: RequestInit,
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(apiUrl(path), {
      ...options,
      headers: { "Content-Type": "application/json", ...options?.headers },
    });
  } catch (error) {
    // What fetch throws when no answer came.
    if (error instanceof TypeError) throw new ConnectionError();
    throw error;
  }

  // For an answer that gives no reason of its own.
  let detail = "The app is having trouble. Try again in a minute.";
  let launch: unknown;
  if (!response.ok) {
    try {
      const errorBody = await response.json();
      detail = errorBody.detail || errorBody.error?.message || detail;
      launch = errorBody.error?.launch;
    } catch {
      // ignore parse errors
    }
  }
  const outcome = responseOutcome(response.status, detail, launch);
  if (outcome.status === "success") signInWorked();
  if (outcome.status === "sign_in") signInEnded(outcome.launch, (launch) => window.location.assign(launch));
  if (outcome.status === "sign_in_ending") signInEnding();
  if (outcome.status !== "success") throw new ApiError(response.status, detail);

  if (response.status === 204) {
    return undefined as T;
  }

  return response.json();
}
