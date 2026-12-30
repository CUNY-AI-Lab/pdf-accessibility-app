export type ResponseOutcome =
  | { status: "success" }
  | { status: "sign_in"; launch: string }
  /** The app's own 401: the sign-in works, but not for long enough. */
  | { status: "sign_in_ending" }
  | { status: "failed"; detail: string };

/** Doorway authentication is a separate outcome from an application failure. */
export function responseOutcome(httpStatus: number, detail: string, launch: unknown): ResponseOutcome {
  if (httpStatus >= 200 && httpStatus < 300) return { status: "success" };
  if (httpStatus === 401 && typeof launch === "string" && launch.startsWith("/launch/")) return { status: "sign_in", launch };
  if (httpStatus === 401 && launch === undefined) return { status: "sign_in_ending" };
  return { status: "failed", detail };
}
