const KEY = "pdf-accessibility:version";

/**
 * Whether to offer the new version here. Opening the app once with
 * ?version=new offers it in this browser from then on; any other value of
 * `version` stops that.
 */
export function newVersionOffered(params: URLSearchParams): boolean {
  const asked = params.get("version");
  try {
    if (asked === "new") localStorage.setItem(KEY, asked);
    else if (asked !== null) localStorage.removeItem(KEY);
    return localStorage.getItem(KEY) === "new";
  } catch {
    // Storage can be blocked. The link itself still works.
    return asked === "new";
  }
}
