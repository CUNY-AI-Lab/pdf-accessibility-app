import type { JobBoard } from "./board";

export interface Env {
  ASSETS: Fetcher;
  GATEWAY: Fetcher;
  FILES: R2Bucket;
  JOB_BOARD: DurableObjectNamespace<JobBoard>;
  PDF_RELAY_MODELS?: string;
  /** "on" lets an upload ask for the model-led pipeline (see PIPELINES in contract.ts). */
  MODEL_LED_JOBS?: string;
  CAIL_API_BASE: string;
  CAIL_IDENTITY_ISSUER: string;
  CAIL_IDENTITY_JWKS: string;
  /** A second key set for key rotation only; unset otherwise, never "". */
  CAIL_IDENTITY_JWKS_NEXT?: string;
  CAIL_CANONICAL_ORIGIN: string;
  BASE_PATH: string;
  RUNNER_TOKEN: string;
}

/** The one JobBoard: every job, the queue, and the limits across them. */
export function jobBoard(env: Env): DurableObjectStub<JobBoard> {
  return env.JOB_BOARD.get(env.JOB_BOARD.idFromName("jobs"));
}
