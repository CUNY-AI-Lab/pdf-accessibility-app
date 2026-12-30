// One polite live region (see components/Announcer) tells screen reader users
// about changes that are otherwise only visible on the page.
export type Announcement = { id: number; text: string };

let current: Announcement = { id: 0, text: "" };
let justSaid = false;
const listeners = new Set<() => void>();

/** What one action has to say is said together: a second message would replace the first before it is read. */
export function announce(text: string): void {
  current = { id: current.id + 1, text: justSaid ? `${current.text} ${text}` : text };
  if (!justSaid) {
    justSaid = true;
    setTimeout(() => { justSaid = false; });
  }
  for (const listener of listeners) listener();
}
export function currentAnnouncement(): Announcement {
  return current;
}
export function subscribeToAnnouncements(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
