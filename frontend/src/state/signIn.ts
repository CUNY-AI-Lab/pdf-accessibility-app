/**
 * A sign-in that has stopped working. A page with nothing to lose goes to
 * sign in; one holding a person's work stays and says so, because chosen
 * files and typed text do not survive leaving it.
 */
export type SignInProblem =
  | { kind: "ended"; launch: string }
  /** Still good for reading, but too near its end for new work to finish. */
  | { kind: "ending" };

let problem: SignInProblem | null = null;
let held = 0;
const listeners = new Set<() => void>();

function set(next: SignInProblem | null): void {
  if (next?.kind === problem?.kind) return;
  problem = next;
  for (const listener of listeners) listener();
}

/** Says that leaving the page would lose something, until the returned function is called. */
export function holdWork(): () => void {
  held += 1;
  let released = false;
  return () => {
    if (released) return;
    released = true;
    held -= 1;
  };
}
export function workHeld(): boolean {
  return held > 0;
}
export function signInEnded(launch: string, leave: (launch: string) => void): void {
  if (held === 0) leave(launch);
  else set({ kind: "ended", launch });
}
export function signInEnding(): void {
  set({ kind: "ending" });
}
/** A request went through. A sign-in too near its end still reads, so that alone doesn't settle `ending`. */
export function signInWorked(): void {
  if (problem?.kind === "ended") set(null);
}
/** The app says the sign-in is good for new work. */
export function signInRenewed(): void {
  set(null);
}
export function currentSignInProblem(): SignInProblem | null {
  return problem;
}
export function subscribeToSignIn(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
