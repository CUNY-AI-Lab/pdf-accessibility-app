import { expect, it } from "vitest";
import { budgetNotice, type Budget } from "./budget";

const budget = (remaining_usd: number | null, pages_under_way = 0): Budget => ({ limit_usd: 5, remaining_usd, pages_under_way });

it("gives the likely cost, and warns when it could or would go over", () => {
  expect(budgetNotice(budget(4), [10, 20], true)).toEqual({
    level: "info", text: "30 pages: about $1.50. You have about $4.00 of your $5.00 model budget left.",
  });
  expect(budgetNotice(budget(4), [40], true)).toMatchObject({ level: "warning", text: expect.stringContaining("could go over") });
  expect(budgetNotice(budget(4), [100, 200], true)).toMatchObject({ level: "warning", text: expect.stringContaining("about $15. ") });
  expect(budgetNotice(budget(4), [100, 200], true)?.text).toContain("will probably go over");
});

it("counts PDFs that were already sent", () => {
  expect(budgetNotice(budget(4), [10], true)?.level).toBe("info");
  expect(budgetNotice(budget(4, 90), [10], true)).toMatchObject({
    level: "warning", text: expect.stringContaining("10 pages, and 90 more in PDFs you already sent: about $5.00."),
  });
});

it("says when a file could not be counted", () => {
  expect(budgetNotice(budget(4), [10, null], true)?.text).toMatch(/^At least 10 pages:/);
  expect(budgetNotice(budget(4), [null], true)).toBeNull();
});

it("says nothing without figures, and in the standard version only that the budget is used up", () => {
  expect(budgetNotice(undefined, [500], true)).toBeNull();
  expect(budgetNotice(budget(null), [500], true)).toBeNull();
  expect(budgetNotice(budget(1), [500], false)).toBeNull();
  expect(budgetNotice(budget(0), [1], false)).toMatchObject({ level: "warning", text: expect.stringContaining("used up") });
});
