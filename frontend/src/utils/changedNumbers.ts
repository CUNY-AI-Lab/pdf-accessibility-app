/** A place where what is read aloud has other numbers than the file's text (backend services/changed_numbers.py). */
export interface ChangedNumber {
  page: number;
  was: string;
  now: string;
  before: string;
  after: string;
  times: number;
  /** Where it is in a table. */
  row?: number;
  column?: number;
}

function isChangedNumber(item: unknown): item is ChangedNumber {
  if (typeof item !== "object" || item === null) return false;
  const { page, was, now, before, after, times } = item as Record<string, unknown>;
  return typeof page === "number" && typeof times === "number" && [was, now, before, after].every((text) => typeof text === "string");
}

export function changedNumbers(value: unknown): ChangedNumber[] {
  return Array.isArray(value) ? value.filter(isChangedNumber) : [];
}
