/**
 * The email that says how a person's PDFs stand, for those who asked for one. This Worker knows nobody's
 * address: it sends Admission the person's subject with counts and times, and
 * Admission looks up the address and writes the message. The method and its
 * rules are Admission's `AdmissionPdfNotices`.
 */
import { z } from "zod";

export const pdfNoticeSchema = z.object({
  subject: z.string(),
  requestId: z.string(),
  ready: z.number(),
  review: z.number(),
  failed: z.number(),
  working: z.number(),
  paused: z.number(),
  downloadBy: z.string().nullable(),
  returnBy: z.string().nullable(),
});
export type PdfNotice = z.infer<typeof pdfNoticeSchema>;

const answerSchema = z.discriminatedUnion("status", [
  z.object({ status: z.literal("accepted") }),
  z.object({ status: z.literal("delivery_unknown") }),
  z.object({ status: z.literal("rejected"), code: z.string(), retryable: z.boolean(), retryAfter: z.number().optional() }),
]);
export type NoticeAnswer = z.infer<typeof answerSchema>;

export interface PdfNoticesService {
  sendPdfNotice(notice: PdfNotice): Promise<NoticeAnswer>;
}

export type NoticeOutcome = { done: true; outcome: string } | { done: false; outcome: string; retryAfterMs: number };

/** Only one alarm runs at a time, so a call that hangs would hold up the next sweep. */
const ANSWER_MS = 30_000;

/**
 * Sends one notice. Admission sends one email for a request ID however often
 * it is asked, so a call that broke off can be made again.
 */
export async function sendNotice(service: PdfNoticesService, notice: PdfNotice): Promise<NoticeOutcome> {
  try {
    const answer = answerSchema.parse(await Promise.race([service.sendPdfNotice(notice), scheduler.wait(ANSWER_MS)]));
    if (answer.status === "rejected" && answer.retryable) {
      return { done: false, outcome: answer.code, retryAfterMs: (answer.retryAfter ?? 0) * 1000 };
    }
    return { done: true, outcome: answer.status === "rejected" ? answer.code : answer.status };
  } catch {
    return { done: false, outcome: "unreachable", retryAfterMs: 0 };
  }
}
