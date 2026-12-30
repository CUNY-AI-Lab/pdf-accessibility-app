import { createBrowserRouter, createRoutesFromElements, Link, Route, RouterProvider } from "react-router-dom";
import { ROUTER_BASENAME } from "./api/client";
import ErrorBoundary from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import DashboardPage from "./pages/DashboardPage";
import JobDetailPage from "./pages/JobDetailPage";
import ReviewPage from "./pages/ReviewPage";
import UploadPage from "./pages/UploadPage";

function NotFound() {
  return (
    <div className="text-center py-20">
      <h1 className="mb-2">404</h1>
      <p className="text-ink-muted mb-6">Page not found</p>
      <Link
        to="/"
        className="link"
      >
        Go home
      </Link>
    </div>
  );
}

// The boundary is inside the router, which would otherwise show its own page for a crash.
const router = createBrowserRouter(createRoutesFromElements(
  <Route element={<ErrorBoundary><Layout /></ErrorBoundary>}>
    <Route path="/" element={<UploadPage />} />
    <Route path="/dashboard" element={<DashboardPage />} />
    <Route path="/jobs/:id" element={<JobDetailPage />} />
    <Route path="/jobs/:id/review" element={<ReviewPage />} />
    <Route path="*" element={<NotFound />} />
  </Route>,
), { basename: ROUTER_BASENAME });

export default function App() {
  return <RouterProvider router={router} />;
}
