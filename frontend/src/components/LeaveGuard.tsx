import { useBlocker } from "react-router-dom";
import { workHeld } from "../state/signIn";
import ConfirmDialog from "./ConfirmDialog";

/** Asks before a link, or the browser's Back, leaves a page that holds unsaved work. The router takes one blocker, so it is here for every page. */
export default function LeaveGuard() {
  const blocker = useBlocker(({ currentLocation, nextLocation }) => workHeld() && currentLocation.pathname !== nextLocation.pathname);
  return (
    <ConfirmDialog
      open={blocker.state === "blocked"}
      title="Leave this page?"
      message="What you haven't saved or sent on this page will be lost."
      confirmLabel="Leave"
      cancelLabel="Stay"
      onConfirm={() => blocker.proceed?.()}
      onCancel={() => blocker.reset?.()}
    />
  );
}
