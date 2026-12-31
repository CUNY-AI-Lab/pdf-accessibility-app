import { useEffect, useRef } from "react";
import { apiUrl } from "../api/client";
import type { EditorController } from "../state/editor";
import type { ReviewOperation } from "../state/reviewAction";
import type { AppliedChange } from "../types";
import { changeDetail, changeTitle, description, figureIndex, isDecorative } from "../utils/figures";
import PreviewImage from "./PreviewImage";

interface AppliedChangeCardProps {
  jobId: string;
  change: AppliedChange;
  revision: string;
  disabled: boolean;
  editor: EditorController;
  batchMode?: boolean;
  draftText?: string;
  /** What the person has typed for the AI about this image. */
  feedback: string;
  onFeedback: (text: string) => void;
  onDecide: (decision: "keep" | "undo" | "revise" | "mark-decorative") => void;
  /** Rejects when the description was not saved. */
  onEdit: (text: string) => Promise<void> | void;
  /** What is being done to this image now. */
  pending?: ReviewOperation | null;
  actionError?: Error | null;
}

/** One image, its description, and what a person can do about it. */
export default function AppliedChangeCard({
  jobId,
  change,
  revision,
  disabled,
  editor,
  batchMode = false,
  draftText,
  feedback,
  onFeedback,
  onDecide,
  onEdit,
  pending = null,
  actionError,
}: AppliedChangeCardProps) {
  const isEditing = editor.state.status !== "viewing" && editor.state.target === change.id;
  const editText = isEditing && editor.state.status !== "viewing" ? editor.state.draft : "";
  const staleDraft = isEditing && editor.state.status !== "viewing" && editor.state.revision !== revision;
  const saving = editor.state.status === "saving";
  const index = figureIndex(change);
  const title = changeTitle(change);
  const altText = description(change);
  const decorative = isDecorative(change) && draftText === undefined;
  const editable = change.reviewable || change.review_status === "kept";
  const locked = disabled || !editable || pending !== null || isEditing;
  const waiting = change.review_status === "pending_review" && !batchMode;
  // An image the app could not describe has nothing to keep or undo yet.
  const undescribed = change.after.status === "pending_review";

  // Buttons share the same few words, so each is named with its image.
  const titleId = `change-${change.id}`;
  const named = (action: string) => ({ id: `${action}-${change.id}`, "aria-labelledby": `${action}-${change.id} ${titleId}` });

  // Closing the editor removes the focused control, so focus returns to Edit.
  const editButton = useRef<HTMLButtonElement>(null);
  const wasEditing = useRef(false);
  useEffect(() => {
    if (wasEditing.current && !isEditing && document.activeElement === document.body) editButton.current?.focus();
    wasEditing.current = isEditing;
  }, [isEditing]);

  const handleStartEdit = () => {
    if (locked || editor.read().status !== "viewing") return;
    editor.send({ type: "open", target: change.id, text: draftText ?? altText, revision });
  };
  const handleCancelEdit = () => {
    if (editor.read().status === "saving" || editor.read().status === "viewing") return;
    editor.send({ type: "cancel" });
  };
  const handleSaveEdit = async () => {
    if (editor.read().status === "saving" || disabled || !editText.trim() || staleDraft) return;
    const requestId = crypto.randomUUID();
    editor.send({ type: "save", requestId, revision });
    try {
      await onEdit(editText.trim());
      editor.send({ type: "saved", requestId });
    } catch {
      editor.send({ type: "failed", requestId });
    }
  };

  return (
    <div className="card p-5">
      <div className="wrap-anywhere">
        <h3 id={titleId} tabIndex={-1} className="text-lg">{title}</h3>
        <p className="mt-1 text-sm text-ink">{changeDetail(change)}</p>
      </div>

      {index !== null && (
        <div className="mt-4">
          <PreviewImage
            src={apiUrl(`/jobs/${jobId}/figures/${index}/image`)}
            alt={title}
            title={title}
            imageClassName="max-h-48 rounded-lg border border-line bg-surface object-contain"
          />
        </div>
      )}

      <div className="mt-4 rounded-lg border border-line bg-page px-3 py-3">
        <label htmlFor={isEditing ? `description-${change.id}` : undefined} className="block text-xs font-medium text-ink-muted mb-1.5">
          {draftText !== undefined && !isEditing ? "Your draft" : "Alt text"}
        </label>
        {isEditing ? (
          <div>
            {staleDraft && <p role="alert" className="mb-2 text-warning">The PDF changed while you were writing. Copy your text, cancel, then open the editor again to save it.</p>}
            <textarea
              id={`description-${change.id}`}
              aria-describedby={titleId}
              maxLength={4000}
              value={editText}
              onChange={(e) => editor.send({ type: "type", text: e.target.value })}
              disabled={saving || disabled}
              rows={4}
              className="w-full rounded-lg border border-accent bg-surface px-3 py-2 text-sm text-ink"
              autoFocus
            />
            <div className="mt-2 flex gap-2 justify-end">
              <button
                type="button"
                onClick={handleCancelEdit}
                disabled={saving}
                className="btn btn-secondary"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={handleSaveEdit}
                disabled={!editText.trim() || saving || disabled || staleDraft}
                className="btn btn-primary"
              >
                {pending === "edit" ? "Saving..." : batchMode ? "Save draft" : "Save"}
              </button>
            </div>
          </div>
        ) : (
          <>
            <p className="text-sm text-ink wrap-anywhere">
              {draftText ?? (decorative
                ? "None. Screen readers skip this image."
                : altText || <span className="italic text-ink-muted">No description yet</span>)}
            </p>
            <div className="mt-3 flex flex-wrap gap-2">
              <button
                ref={editButton}
                type="button"
                {...named("edit")}
                onClick={handleStartEdit}
                disabled={locked}
                className="btn btn-secondary btn-small"
              >
                {decorative ? "Add description" : altText || draftText ? "Edit" : "Add"}
              </button>
              {!decorative && !batchMode && (
                <button
                  type="button"
                  {...named("decorative")}
                  onClick={() => onDecide("mark-decorative")}
                  disabled={locked}
                  className="btn btn-secondary btn-small"
                >
                  {pending === "mark-decorative" ? "Marking..." : "Mark as decorative"}
                </button>
              )}
            </div>
          </>
        )}
      </div>

      {waiting && (
        <>
          {!undescribed && <div className="mt-4 flex flex-wrap gap-2">
            <button
              type="button"
              {...named("keep")}
              onClick={() => onDecide("keep")}
              disabled={locked}
              className="btn btn-primary"
            >
              {pending === "keep" ? "Keeping..." : "Keep"}
            </button>
            <button
              type="button"
              {...named("undo")}
              onClick={() => onDecide("undo")}
              disabled={locked}
              className="btn btn-secondary"
            >
              {pending === "undo" ? "Undoing..." : "Undo"}
            </button>
          </div>}

          <details className="mt-4">
            <summary className="cursor-pointer text-xs font-medium text-ink-muted hover:text-ink">
              Ask the AI again
            </summary>
            <div className="mt-2 rounded-lg border border-line bg-page p-3">
              <p id={`feedback-help-${change.id}`} className="mb-2 text-sm text-ink">
                Say what is wrong or missing. The AI writes a new description, and the PDF is made again with it.
              </p>
              <textarea
                aria-label={`What to tell the AI about ${title}`}
                aria-describedby={`feedback-help-${change.id}`}
                value={feedback}
                onChange={(event) => onFeedback(event.target.value)}
                disabled={locked}
                rows={3}
                className="w-full rounded-lg border border-field bg-surface px-3 py-2 text-sm text-ink"
              />
              <div className="mt-3 flex justify-end">
                <button
                  type="button"
                  {...named("ask")}
                  onClick={() => onDecide("revise")}
                  disabled={!feedback.trim() || locked}
                  className="btn btn-secondary"
                >
                  {pending === "revise" ? "Asking..." : "Ask again"}
                </button>
              </div>
            </div>
          </details>
        </>
      )}

      {actionError && (
        <div role="alert" className="mt-3 rounded-lg border border-error/40 bg-error-light px-3 py-2 text-sm text-error">
          {actionError.message || "That didn't work. Try again."}
        </div>
      )}
    </div>
  );
}
