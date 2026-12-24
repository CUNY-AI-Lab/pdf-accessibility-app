import { deflateSync } from "node:zlib";
import { expect, it } from "vitest";
import { countPages } from "./pdfPages";

const pdf = (...parts: (string | Uint8Array<ArrayBuffer>)[]) => new Blob(["%PDF-1.7\n", ...parts, "\n%%EOF"]);

it("takes the count of the whole page tree, not of a branch or the bookmarks", async () => {
  expect(await countPages(pdf(
    "1 0 obj << /Type /Outlines /Count 900 >> endobj\n",
    "2 0 obj << /Count 31 /Kids [3 0 R 4 0 R] /Resources << /Font << /F1 9 0 R >> >> /Type /Pages >> endobj\n",
    "3 0 obj <</Type/Pages/Parent 2 0 R/Count 20/Kids[]>> endobj",
  ))).toBe(31);
});

it("reads a page tree packed in a compressed object stream", async () => {
  const packed = new Uint8Array(deflateSync("2 0 5 40 <</Type/Pages/Count 7/Kids[5 0 R]>> <</Type/Page/Parent 2 0 R>>"));
  expect(await countPages(pdf(`8 0 obj <</Type/ObjStm/N 2/First 9/Filter/FlateDecode/Length ${packed.length}>> stream\r\n`, packed, "\r\nendstream endobj"))).toBe(7);
});

it("gives no count for a file it can't read", async () => {
  expect(await countPages(pdf("8 0 obj <</Type/ObjStm/N 2>> stream\nencrypted\nendstream endobj"))).toBeNull();
  expect(await countPages(new Blob([]))).toBeNull();
});
