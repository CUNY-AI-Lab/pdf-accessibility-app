import { useEffect, useRef } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import Announcer from "./Announcer";
import ConnectionNotice from "./ConnectionNotice";
import LeaveGuard from "./LeaveGuard";

const NAV_LINK = "px-3 py-1.5 rounded-lg text-sm font-medium transition-colors no-underline";
const navLinkClass = ({ isActive }: { isActive: boolean }) =>
  `${NAV_LINK} ${isActive ? "bg-accent-light text-accent-deep forced-colors:underline" : "text-ink-muted hover:text-ink hover:bg-tint"}`;

/** A file dropped outside the drop zone would replace the app with the browser's own PDF viewer. A file field takes one by itself. */
function refuseStrayDrop(event: DragEvent) {
  if (!event.dataTransfer?.types.includes("Files")) return;
  if (event.target instanceof HTMLInputElement && event.target.type === "file") return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "none";
}

export default function Layout() {
  const { pathname } = useLocation();
  const main = useRef<HTMLElement>(null);
  const previousPath = useRef(pathname);
  useEffect(() => {
    const title = pathname === "/" ? "Upload" : pathname === "/dashboard" ? "Dashboard" : pathname.endsWith("/review") ? "Review" : pathname.startsWith("/jobs/") ? "PDF" : "Page not found";
    document.title = `${title} · PDF Accessibility`;
    if (previousPath.current !== pathname) main.current?.focus();
    previousPath.current = pathname;
  }, [pathname]);
  useEffect(() => {
    window.addEventListener("dragover", refuseStrayDrop);
    window.addEventListener("drop", refuseStrayDrop);
    return () => {
      window.removeEventListener("dragover", refuseStrayDrop);
      window.removeEventListener("drop", refuseStrayDrop);
    };
  }, []);
  return (
    <div className="min-h-screen flex flex-col">
      <a className="btn btn-primary fixed left-4 top-4 z-60 not-focus:sr-only" href="#main-content">Skip to main content</a>
      <section aria-label="Beta notice" className="bg-accent-deep text-white text-center text-xs py-1.5 px-4">
        This tool is in beta. Check each PDF before you share it.
      </section>

      {/* It wraps, and scrolls with the page, when zoomed in or on a phone. */}
      <header className="border-b border-line bg-surface sm:sticky sm:top-0 z-50">
        <div className="max-w-6xl mx-auto px-6 py-3 flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
          <Link to="/" className="flex flex-wrap items-center gap-x-4 gap-y-1 no-underline">
            <img
              src={`${import.meta.env.BASE_URL}cuny-ai-lab-logo.png`}
              alt="CUNY AI Lab"
              className="h-7 sm:h-9 w-auto forced-color-adjust-none forced-colors:bg-white"
            />
            <span className="sm:border-l border-line sm:pl-4 font-display text-base sm:text-lg leading-tight font-semibold text-heading">
              PDF Accessibility
            </span>
          </Link>

          <nav aria-label="Primary" className="flex items-center gap-1">
            <NavLink to="/" end className={navLinkClass}>
              Upload
            </NavLink>
            <NavLink to="/dashboard" className={navLinkClass}>
              Dashboard
            </NavLink>
            <a href="/" className={`${NAV_LINK} sm:ml-2 border border-line text-ink hover:bg-tint`}>
              All Tools
            </a>
          </nav>
        </div>
        <ConnectionNotice />
      </header>

      {/* Main content */}
      <main ref={main} id="main-content" tabIndex={-1} className="flex-1">
        <div className="max-w-6xl mx-auto px-6 py-10">
          <Outlet />
        </div>
      </main>

      <footer className="border-t border-line bg-surface py-5">
        <p className="max-w-6xl mx-auto px-6 text-sm text-ink-muted">
          Something wrong?{" "}
          <a
            href="https://tools.ailab.gc.cuny.edu/help/projects/support/issues/new?topic=pdf"
            target="_blank"
            rel="noopener noreferrer"
            className="link"
          >
            Report a problem
          </a>
        </p>
      </footer>
      <LeaveGuard />
      <Announcer />
    </div>
  );
}
