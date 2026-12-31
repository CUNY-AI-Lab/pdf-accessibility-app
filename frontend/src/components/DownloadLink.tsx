import { useRef, useState, type MouseEvent, type ReactNode } from "react";
import { apiUrl } from "../api/client";

interface DownloadLinkProps {
  /** Where the file is, under /api. */
  path: string;
  /** What to save it as. */
  name: string;
  /** Asks the app whether the file is there. It throws when the app won't say, as after a sign-in ends. */
  ready: () => Promise<boolean>;
  className?: string;
  describedBy?: string;
  children: ReactNode;
}

/**
 * A link to a file that asks for it first. A browser saves whatever a download
 * link answers, so once a sign-in had ended or a file was deleted it saved the
 * error under the PDF's name. Asking takes the person to sign in, or shows what
 * happened; then the browser downloads the file itself, however large.
 */
export default function DownloadLink({ path, name, ready, className = "link", describedBy, children }: DownloadLinkProps) {
  const [error, setError] = useState<string | null>(null);
  const step = useRef<"idle" | "asking" | "downloading">("idle");
  const handleClick = async (event: MouseEvent<HTMLAnchorElement>) => {
    // A click with a key held asks the browser for something else, such as a new tab.
    if (step.current === "downloading" || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (step.current === "asking") return;
    const link = event.currentTarget;
    step.current = "asking";
    setError(null);
    try {
      // When it isn't there any more, the page itself changes to say so.
      if (await ready() && link.isConnected) {
        step.current = "downloading";
        link.click();
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The download didn't start. Try again.");
    } finally {
      step.current = "idle";
    }
  };
  return (
    <>
      <a href={apiUrl(path)} download={name} onClick={handleClick} aria-describedby={describedBy} className={className}>
        {children}
      </a>
      {error && <span role="alert" className="block basis-full text-sm text-error">{error}</span>}
    </>
  );
}
