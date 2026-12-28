import { TEST_SUBJECTS } from "@cuny-ai-lab/cail-identity/testing";
import { WorkerEntrypoint } from "cloudflare:workers";
import { z } from "zod";
import app from "../src/index";

export { JobBoard } from "../src/board";
export default app;

const modelRequest = z.object({ model: z.string() });

/** Only alice's budget can be read, as when Cloudflare's figures are late for someone. */
function quota(request: Request): Response {
  const claims = z.object({ sub: z.string() }).parse(JSON.parse(atob((request.headers.get("x-cail-identity-jwt") ?? "").split(".")[1] ?? "")));
  if (claims.sub !== TEST_SUBJECTS.alice) return Response.json({ error: { code: "quota_unavailable" } }, { status: 503 });
  return Response.json({ object: "quota", unit: "microdollar", currency: "USD", limit: 5_000_000, estimated_used: 1_250_000, estimated_remaining: 3_750_000 });
}

/**
 * The Gateway as the relay sees it. The request's model picks the answer:
 * "budget-spent" gets the Gateway's quota refusal; anything else succeeds and
 * echoes the credential and the conversation the relay sent.
 */
export class GatewayDouble extends WorkerEntrypoint {
  override async fetch(request: Request): Promise<Response> {
    if (new URL(request.url).pathname === "/v1/quota") return quota(request);
    const body = modelRequest.parse(await request.json());
    const credential = request.headers.get("x-cail-identity-jwt");
    if (body.model === "budget-spent") {
      return Response.json(
        { error: { code: "quota_exceeded", message: "Budget used up" } },
        { status: 429, headers: { "x-should-retry": "false" } },
      );
    }
    return Response.json({
      choices: [{ message: { content: "{}" } }],
      seen: {
        url: request.url,
        credential,
        authorization: request.headers.get("authorization"),
        conversation: request.headers.get("x-cail-session-id"),
      },
    });
  }
}
