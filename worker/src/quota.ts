/** What a person has left of their model budget. The Gateway decides what may run; its figure is for showing, and can lag. */
import { z } from "zod";
import type { Env } from "./env";

const QUOTA_READ_MS = 5_000;
/** What this app uses of the Gateway's GET /v1/quota, in millionths of a dollar. */
const quotaSchema = z.object({
  unit: z.literal("microdollar"),
  limit: z.number().nonnegative(),
  estimated_remaining: z.number().nonnegative(),
});

/** Null when the Gateway has no figure. */
export async function readBudget(env: Env, gatewayJwt: string): Promise<{ limitUsd: number; remainingUsd: number } | null> {
  try {
    const response = await env.GATEWAY.fetch(
      new Request(`${env.CAIL_API_BASE}/v1/quota`, {
        headers: { "x-cail-identity-jwt": gatewayJwt },
        signal: AbortSignal.timeout(QUOTA_READ_MS),
      }),
    );
    if (!response.ok) return null;
    const quota = quotaSchema.parse(await response.json());
    return { limitUsd: quota.limit / 1e6, remainingUsd: quota.estimated_remaining / 1e6 };
  } catch {
    return null;
  }
}
