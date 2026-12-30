import { useEffect, useRef } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import Announcer from "./Announcer";
import ConnectionNotice from "./ConnectionNotice";

const navLinkClass = ({ isActive }: { isActive: boolean }) =>
  `px-3 py-1.5 rounded-lg text-sm font-medium transition-all duration-200 no-underline ${
    isActive
      ? "bg-accent-light text-accent"
      : "text-ink-muted hover:text-ink hover:bg-paper-warm"
  }`;

export default function Layout() {
  const { pathname } = useLocation();
  const main = useRef<HTMLElement>(null);
  const previousPath = useRef(pathname);
  useEffect(() => {
    const title = pathname === "/" ? "Upload" : pathname === "/dashboard" ? "Dashboard" : pathname.endsWith("/review") ? "Review" : pathname.startsWith("/jobs/") ? "Job details" : "Page not found";
    document.title = `${title} · PDF Accessibility`;
    if (previousPath.current !== pathname) main.current?.focus();
    previousPath.current = pathname;
  }, [pathname]);
  return (
    <div className="min-h-screen flex flex-col">
      <a className="sr-only focus:not-sr-only" href="#main-content">Skip to main content</a>
      {/* Beta banner */}
      <section aria-label="Beta notice" className="bg-amber-100 text-amber-900 text-center text-sm py-1.5 px-4 font-medium">
        This tool is currently in beta. Results may vary — please review output carefully.
      </section>

      {/* Header. It wraps, and scrolls with the page, when zoomed in or on a phone. */}
      <header className="border-b border-ink/8 bg-cream/80 backdrop-blur-sm sm:sticky sm:top-0 z-50">
        <div className="max-w-6xl mx-auto px-6 py-2 min-h-16 flex flex-wrap items-center justify-between gap-y-1">
          <Link to="/" className="flex items-center gap-3 no-underline group shrink-0">
            <img
              src={`${import.meta.env.BASE_URL}cuny-ai-lab-logo.png`}
              alt="CUNY AI Lab"
              className="h-7 w-auto transition-opacity duration-200 group-hover:opacity-80"
            />
            <div className="hidden sm:block w-px h-6 bg-ink/10" />
            <span className="hidden sm:inline font-display text-base font-semibold tracking-tight text-ink">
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
            <a href="/" className={navLinkClass({ isActive: false })}>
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

      {/* Footer */}
      <footer className="border-t border-ink/5 py-6">
        <div className="max-w-6xl mx-auto px-6 flex items-center justify-between text-xs text-ink-muted">
          <span>
            PDF Accessibility Tool ·{" "}
            <a
              href="https://tools.ailab.gc.cuny.edu/help/projects/support/issues/new?topic=pdf"
              target="_blank"
              rel="noopener noreferrer"
              className="underline hover:text-ink"
            >
              Report a problem
            </a>
          </span>
          <span className="font-mono">v0.1.0</span>
        </div>
      </footer>
      <Announcer />
    </div>
  );
}
