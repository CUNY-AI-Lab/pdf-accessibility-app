import { WorkerEntrypoint } from "cloudflare:workers";
import { z } from "zod";
import type { Env } from "../src/env";
import app from "../src/index";
import type { NoticeAnswer, PdfNotice } from "../src/notices";

export { JobBoard } from "../src/board";
export default app;

const modelRequest = z.object({ model: z.string() });

/**
 * The Gateway as the relay sees it. The request's model picks the answer:
 * "budget-spent" gets the Gateway's quota refusal; anything else succeeds and
 * echoes the credential and the conversation the relay sent.
 */
export class GatewayDouble extends WorkerEntrypoint {
  override async fetch(request: Request): Promise<Response> {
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

/**
 * Admission as the sweep sees it. Every call is kept in the bucket for the test
 * to read. While the bucket holds `refuse-notices`, it asks for an hour's wait.
 */
export class NoticesDouble extends WorkerEntrypoint<Env> {
  async sendPdfNotice(notice: PdfNotice): Promise<NoticeAnswer> {
    await this.env.FILES.put(`notices/${crypto.randomUUID()}`, JSON.stringify(notice));
    if ((await this.env.FILES.head("refuse-notices")) !== null) {
      return { status: "rejected", code: "rate_limited", retryable: true, retryAfter: 3600 };
    }
    return { status: "accepted" };
  }
}
