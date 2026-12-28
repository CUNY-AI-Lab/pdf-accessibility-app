import { useSyncExternalStore } from "react";
import { currentAnnouncement, subscribeToAnnouncements } from "../state/announcer";

export default function Announcer() {
  const { id, text } = useSyncExternalStore(subscribeToAnnouncements, currentAnnouncement);
  // The key replaces the text node, so the same message twice is read twice.
  return <p role="status" className="sr-only"><span key={id}>{text}</span></p>;
}
