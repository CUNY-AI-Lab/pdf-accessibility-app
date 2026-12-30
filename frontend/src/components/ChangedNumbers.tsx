import type { ChangedNumber } from "../utils/changedNumbers";

function Change({ item }: { item: ChangedNumber }) {
  const around = item.before || item.after ? [item.before, item.now, item.after].filter(Boolean).join(" ") : "";
  return (
    <li className="break-words">
      {item.was && item.now ? (
        <>“{item.was}” is now <strong>“{item.now}”</strong></>
      ) : item.now ? (
        <><strong>“{item.now}”</strong> was added</>
      ) : (
        <><strong>“{item.was}”</strong> is no longer read</>
      )}
      {item.row && item.column ? `, in row ${item.row}, column ${item.column} of a table` : ""}
      {around && <span className="text-ink-muted">, in “{around}”</span>}
      {item.times > 1 && ` (${item.times} times)`}
    </li>
  );
}

export default function ChangedNumbers({ items }: { items: ChangedNumber[] }) {
  const pages = [...new Set(items.map((item) => item.page))].sort((a, b) => a - b);
  return (
    <details className="mt-4 pt-3 border-t border-ink/8">
      <summary className="text-xs font-semibold text-ink cursor-pointer select-none">
        Numbers to check ({items.length})
      </summary>
      <div className="mt-3 space-y-3 text-xs text-ink">
        <p>
          The AI changed how a screen reader says these. Your pages look the same as before. Check that each new number
          matches what the page shows.
        </p>
        {pages.map((page) => (
          <div key={page}>
            <h4 className="font-semibold text-ink-muted mb-1.5">Page {page}</h4>
            <ul className="space-y-1 list-disc pl-4">
              {items.filter((item) => item.page === page).map((item, index) => <Change key={index} item={item} />)}
            </ul>
          </div>
        ))}
      </div>
    </details>
  );
}
