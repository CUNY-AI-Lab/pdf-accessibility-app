import { useCallback, useEffect, useRef, useSyncExternalStore, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { checkSignIn } from "../api/jobs";
import { announce } from "../state/announcer";
import { waitingToReconnect } from "../state/connection";
import { currentSignInProblem, subscribeToSignIn } from "../state/signIn";

const CHECK_SIGN_IN_MS = 4000;
const WORDS = {
  ended: "Your sign-in has ended. What you have on this page is still here.",
  ending: "Your sign-in ends in less than an hour, too soon to start new work. Sign out, sign in again, then come back here.",
  unreachable: "The app can't be reached. Trying again…",
};
const RECOVERED = { ended: "You are signed in again.", ending: "You are signed in again.", unreachable: "The app is back." };
const CONTROL = "ml-2 font-semibold underline text-ink";

/** Says, on every page, when the app can't be used as it should and what to do about it. */
export default function ConnectionNotice() {
  const client = useQueryClient();
  const problem = useSyncExternalStore(subscribeToSignIn, currentSignInProblem);
  const unreachable = useSyncExternalStore(
    useCallback((listener) => client.getQueryCache().subscribe(listener), [client]),
    () => waitingToReconnect(client),
  );
  // The person signs in or out in another tab; this notices when they have.
  useQuery({ queryKey: ["sign-in"], queryFn: checkSignIn, enabled: problem !== null, refetchInterval: CHECK_SIGN_IN_MS, refetchOnWindowFocus: "always", retry: false, gcTime: 0 });

  const kind = problem?.kind ?? (unreachable ? "unreachable" : null);
  const shown = useRef<typeof kind>(null);
  useEffect(() => {
    const before = shown.current;
    shown.current = kind;
    if (kind !== null) announce(WORDS[kind]);
    else if (before !== null) {
      announce(RECOVERED[before]);
      if (before !== "unreachable") void client.invalidateQueries();
      // The control that had focus went with the notice.
      if (document.activeElement === document.body) document.getElementById("main-content")?.focus();
    }
  }, [kind, client]);

  if (kind === null) return null;
  let control: ReactNode = null;
  if (problem?.kind === "ended") control = <a className={CONTROL} href={problem.launch} target="_blank" rel="noopener">Sign in again (opens a new tab)</a>;
  if (problem?.kind === "ending") {
    control = (
      <form className="inline" method="post" action="/auth/logout" target="_blank">
        <button type="submit" className={CONTROL}>Sign out (opens a new tab)</button>
      </form>
    );
  }
  return (
    <div data-notice={kind} className="border-t border-warning/40 bg-warning-light px-6 py-2 text-center text-sm text-ink">
      {WORDS[kind]}{control}
    </div>
  );
}
