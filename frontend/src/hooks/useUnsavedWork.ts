import { useEffect } from "react";
import { holdWork } from "../state/signIn";

/** While `unsaved`, nothing takes the person off the page without asking. */
export function useUnsavedWork(unsaved: boolean): void {
  useEffect(() => {
    if (!unsaved) return;
    const release = holdWork();
    const ask = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    window.addEventListener("beforeunload", ask);
    return () => {
      window.removeEventListener("beforeunload", ask);
      release();
    };
  }, [unsaved]);
}
