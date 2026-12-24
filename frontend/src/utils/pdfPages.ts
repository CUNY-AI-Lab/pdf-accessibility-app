/**
 * How many pages a PDF has, read in the browser before it is uploaded, for the
 * budget warning only. Null when it can't be told, as with an encrypted file.
 *
 * Every PDF has a page tree whose nodes (/Type /Pages) carry the /Count of the
 * pages below them, so the largest is the document's. The nodes are either
 * plain objects or packed in compressed object streams.
 */
export async function countPages(file: Blob): Promise<number | null> {
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    const text = latin1(bytes);
    let most = largestCount(text);
    for (const { index } of text.matchAll(/\/Type\s*\/ObjStm\b/g)) {
      const start = /stream\r?\n/g;
      start.lastIndex = index;
      const found = start.exec(text);
      if (found === null) continue;
      const from = found.index + found[0].length;
      const end = text.indexOf("endstream", from);
      if (end !== -1) most = Math.max(most, largestCount(latin1(await inflate(bytes.subarray(from, end)))));
    }
    return most > 0 ? most : null;
  } catch {
    return null;
  }
}

/** One character for each byte, so positions in the text are positions in the file. */
function latin1(bytes: Uint8Array): string {
  return new TextDecoder("latin1").decode(bytes);
}

function largestCount(text: string): number {
  let most = 0;
  for (const { index } of text.matchAll(/\/Type\s*\/Pages\b/g)) {
    const count = /\/Count\s+(\d+)(?!\s+\d+\s+R)/.exec(dictionaryAround(text, index));
    if (count) most = Math.max(most, Number(count[1]));
  }
  return most;
}

/** The innermost << … >> that holds the position. */
function dictionaryAround(text: string, position: number): string {
  let start = position;
  for (let depth = 1; start > 0 && depth > 0; start -= 1) {
    const pair = text.slice(start - 2, start);
    if (pair === ">>" || pair === "<<") {
      depth += pair === ">>" ? 1 : -1;
      start -= 1;
    }
  }
  let end = position;
  for (let depth = 1; end < text.length && depth > 0; end += 1) {
    const pair = text.slice(end, end + 2);
    if (pair === ">>" || pair === "<<") {
      depth += pair === "<<" ? 1 : -1;
      end += 1;
    }
  }
  return text.slice(start, end);
}

/** Inflates what it can: the line break before "endstream" is not part of the data. */
async function inflate(data: Uint8Array): Promise<Uint8Array> {
  const stream = new DecompressionStream("deflate");
  const writer = stream.writable.getWriter();
  writer.write(new Uint8Array(data)).catch(() => undefined);
  writer.close().catch(() => undefined);
  const chunks: Uint8Array[] = [];
  const reader = stream.readable.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
    }
  } catch {
    // Trailing bytes end the stream with an error once the data is out.
  }
  const out = new Uint8Array(chunks.reduce((size, chunk) => size + chunk.length, 0));
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}
