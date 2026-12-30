import { afterEach, expect, it, vi } from "vitest";
import { isPassing } from "../state/connection";
import { currentSignInProblem, holdWork } from "../state/signIn";
import { apiFetch, ApiError } from "./client";
import { checkSignIn } from "./jobs";

afterEach(() => vi.unstubAllGlobals());
function browser() {
  const assign = vi.fn();
  vi.stubGlobal("window", { location: { assign } });
  return { assign };
}
it("returns unknown stored status values without narrowing or rejecting a read", async () => {
  browser();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "legacy-future" })));
  expect(await apiFetch("/jobs/example")).toEqual({ status: "legacy-future" });
});
it("handles a no-content deletion reply without parsing JSON", async () => {
  browser();
  vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
  expect(await apiFetch("/jobs/example", { method: "DELETE" })).toBeUndefined();
});
it("redirects only a Doorway authentication reply and reports an API error", async () => {
  const { assign } = browser();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ error: { message: "session ended", launch: "/launch/pdf" } }, { status: 401 })));
  await expect(apiFetch("/jobs")).rejects.toMatchObject({ status: 401, detail: "session ended" });
  expect(assign).toHaveBeenCalledWith("/launch/pdf");
});
it("stays on a page with unsaved work, says why, and settles it once signed in again", async () => {
  const { assign } = browser();
  const answer = vi.fn(async (): Promise<Response> => Response.json({ error: { message: "session ended", launch: "/launch/pdf" } }, { status: 401 }));
  vi.stubGlobal("fetch", answer);
  const release = holdWork();
  await expect(apiFetch("/jobs")).rejects.toMatchObject({ status: 401 });
  expect(assign).not.toHaveBeenCalled();
  expect(currentSignInProblem()).toEqual({ kind: "ended", launch: "/launch/pdf" });
  answer.mockImplementation(async () => Response.json({}));
  await apiFetch("/jobs");
  expect(currentSignInProblem()).toBeNull();
  release();
});
it("keeps saying a sign-in is too near its end until the app says otherwise", async () => {
  browser();
  const answer = vi.fn(async (): Promise<Response> => Response.json({ detail: "too soon" }, { status: 401 }));
  vi.stubGlobal("fetch", answer);
  await expect(apiFetch("/jobs")).rejects.toMatchObject({ status: 401 });
  answer.mockImplementation(async () => Response.json({ sign_in_ending: true }));
  await checkSignIn();
  expect(currentSignInProblem()).toEqual({ kind: "ending" });
  answer.mockImplementation(async () => Response.json({ sign_in_ending: false }));
  await checkSignIn();
  expect(currentSignInProblem()).toBeNull();
});
it("tells a request nobody answered from one that was refused", async () => {
  browser();
  vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("Failed to fetch"); }));
  const lost = await apiFetch("/jobs").catch((error: unknown) => error);
  expect([lost, new ApiError(503, ""), new ApiError(404, ""), new ApiError(500, ""), new Error("bad data")].map(isPassing)).toEqual([true, true, false, false, false]);
});
it("does not retry an ordinary refusal and preserves the upload body", async () => {
  const { assign } = browser();
  const body = new File(["PDF"], "a.pdf");
  const fetch = vi.fn(async (_url: string, options?: RequestInit) => {
    expect(options?.body).toBe(body);
    return Response.json({ detail: "refused" }, { status: 403 });
  });
  vi.stubGlobal("fetch", fetch);
  await expect(apiFetch("/jobs", { method: "POST", body })).rejects.toBeInstanceOf(ApiError);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(assign).not.toHaveBeenCalled();
});
