import { pluralize } from "../utils/format";

/** The Worker's GET /budget. Null amounts mean the Gateway had no figure. */
export interface Budget {
  limit_usd: number | null;
  remaining_usd: number | null;
  pages_under_way: number;
}

/**
 * What a page usually costs, in dollars. Measured in December 2026:
 * about 5 cents over a mixed batch of 355 PDFs, and up to about 12 cents a page
 * for all but the costliest tenth of files. Dense scans have cost 25 cents.
 */
export const PAGE_COST = { usual: 0.05, high: 0.12 };

export interface BudgetNotice {
  level: "info" | "warning";
  text: string;
}

function dollars(amount: number): string {
  return amount >= 10 ? `$${Math.round(amount)}` : `$${amount.toFixed(2)}`;
}

/**
 * What to say about the budget before these PDFs are sent, or null when there
 * is nothing sure enough to say. `pages` has null for a file that could not be
 * counted. It never stops an upload: the figures are estimates.
 */
export function budgetNotice(budget: Budget | undefined, pages: (number | null)[], quick: boolean): BudgetNotice | null {
  const { limit_usd: limit, remaining_usd: left, pages_under_way: underWay } = budget ?? {};
  if (typeof limit !== "number" || typeof left !== "number" || pages.length === 0) return null;
  if (left <= 0) {
    return { level: "warning", text: `Your ${dollars(limit)} model budget is used up, so these PDFs will probably not finish until it renews.` };
  }
  // The quick version costs too little for an estimate to be worth making.
  if (quick) return null;
  const counted = pages.reduce<number>((sum, count) => sum + (count ?? 0), 0);
  if (counted === 0) return null;
  const waiting = underWay ?? 0;
  const all = counted + waiting;
  const size = `${pages.includes(null) ? "At least " : ""}${counted} ${pluralize(counted, "page")}`
    + (waiting > 0 ? `, and ${waiting} more in PDFs you already sent` : "");
  const cost = `${size}: about ${dollars(all * PAGE_COST.usual)}. You have about ${dollars(left)} of your ${dollars(limit)} model budget left.`;
  if (all * PAGE_COST.usual > left) {
    return { level: "warning", text: `${cost} This will probably go over. When the budget runs out, the PDFs that are left come back unfinished, so send the most important ones first, or use the quick version.` };
  }
  if (all * PAGE_COST.high > left) {
    return { level: "warning", text: `${cost} This could go over if the pages are scans or have many tables.` };
  }
  return { level: "info", text: cost };
}
