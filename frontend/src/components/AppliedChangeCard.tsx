import { useEffect, useRef, useState } from "react";
import { useUnsavedWork } from "../hooks/useUnsavedWork";
import type { EditorController } from "../state/editor";
import PreviewImage from "./PreviewImage";
import { apiUrl } from "../api/client";
import type { AppliedChange } from "../types";

interface AppliedChangeCardProps {
  jobId: string;
  change: AppliedChange;
  revision: string;
  disabled: boolean;
  editor: EditorController;
  batchMode?: boolean;
  draftText?: string;
  onKeep: (change: AppliedChange) => Promise<void> | void;
  onUndo: (change: AppliedChange) => Promise<void> | void;
  onRevise: (change: AppliedChange, feedback?: string) => Promise<void> | void;
  onEdit: (change: AppliedChange, text: string) => Promise<void> | void;
  keeping: boolean;
  undoing: boolean;
  revising: boolean;
  editing: boolean;
  actionError?: Error | null;
}

function getAltText(change: AppliedChange): string | null {
  const after = change.after ?? {};
  return (after.edited_text as string) || (after.generated_text as string) || null;
}

function isDecorative(change: AppliedChange): boolean {
  const after = change.after ?? {};
  return after.status === "rejected" || (after.edited_text as string) === "decorative";
}

export default function AppliedChangeCard({
  jobId,
  change,
  revision,
  disabled,
  editor,
  batchMode = false,
  draftText,
  onKeep,
  onUndo,
  onRevise,
  onEdit,
  keeping,
  undoing,
  revising,
  editing,
  actionError,
}: AppliedChangeCardProps) {
  const [feedback, setFeedback] = useState("");
  useUnsavedWork(feedback.trim() !== "");
  const isEditing = editor.state.status !== "viewing" && editor.state.target === change.id;
  const editText = isEditing && editor.state.status !== "viewing" ? editor.state.draft : "";
  const staleDraft = isEditing && editor.state.status !== "viewing" && editor.state.revision !== revision;
  const saving = editor.state.status === "saving";
  const isFigureDecision = change.change_type === "figure_semantics";
  const figureIndex = typeof change.metadata.figure_index === "number" ? change.metadata.figure_index : null;
  const altText = getAltText(change);
  const decorative = isDecorative(change);
  const editableKeptFigure = isFigureDecision && change.review_status === "kept";
  const anyBusy = disabled || (!change.reviewable && !editableKeptFigure) || keeping || undoing || revising || editing;
  const isPending = change.review_status === "pending_review";

  const severityClasses = {
    high: "bg-error-light text-error",
    medium: "bg-warning-light text-warning",
    low: "bg-info-light text-info",
  } as const;

  const keepLabel = keeping ? "Keeping..." : "Keep";
  const undoLabel = undoing ? "Undoing..." : "Undo";
  const retryLabel = revising ? "Retrying..." : "Retry";
  const editSaveLabel = editing ? "Saving..." : batchMode ? "Save draft" : "Save";

  // Buttons share the same few words, so each is named with its figure.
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
    if (anyBusy || editor.read().status !== "viewing") return;
    editor.send({ type: "open", target: change.id, text: draftText ?? (decorative ? "" : altText ?? ""), revision });
  };
  const handleCancelEdit = () => {
    if (editor.read().status === "saving" || editor.read().status === "viewing") return;
    editor.send({ type: "cancel" });
  };
  const handleSaveEdit = async () => {
    if (editor.read().status === "saving" || anyBusy || !editText.trim() || staleDraft) return;
    const requestId = crypto.randomUUID();
    editor.send({ type: "save", requestId, revision });
    try {
      await onEdit(change, editText.trim());
      editor.send({ type: "saved", requestId });
    } catch {
      editor.send({ type: "failed", requestId });
    }
  };

  return (
    <div className="rounded-xl border border-ink/6 bg-cream p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 basis-48 wrap-anywhere">
          <h3 id={titleId} tabIndex={-1} className="font-display text-lg text-ink">{change.title}</h3>
          <p className="mt-1 text-sm text-ink-light">{change.detail}</p>
        </div>
        <span className={`rounded-full px-2 py-1 text-[11px] font-medium ${severityClasses[change.importance]}`}>
          {isFigureDecision ? "Image QA" : "Review"}
        </span>
      </div>

      {/* Figure image thumbnail */}
      {isFigureDecision && figureIndex !== null && (
        <div className="mt-4">
          <PreviewImage
            src={apiUrl(`/jobs/${jobId}/figures/${figureIndex}/image`)}
            alt={`Figure ${figureIndex + 1}`}
            title={`Figure ${figureIndex + 1}`}
            imageClassName="max-h-48 rounded-lg border border-ink/8 bg-white object-contain"
          />
        </div>
      )}

      {/* Current alt text */}
      {isFigureDecision && (
        <div className="mt-4 rounded-lg border border-ink/8 bg-white/70 px-3 py-3">
          <label htmlFor={isEditing ? `description-${change.id}` : undefined} className="block text-xs font-medium uppercase tracking-wide text-ink-muted mb-1.5">
            {decorative ? "Marked decorative" : "Alt text"}
          </label>
          {isEditing ? (
            <div>
              {staleDraft && <p role="alert" className="mb-2 text-warning">The output changed while this draft was open. Copy your text, then cancel and reopen the editor before saving.</p>}
              <textarea
                id={`description-${change.id}`}
                aria-describedby={titleId}
                maxLength={4000}
                value={editText}
                onChange={(e) => editor.send({ type: "type", text: e.target.value })}
                disabled={saving || anyBusy}
                rows={4}
                className="w-full rounded-lg border border-accent bg-white px-3 py-2 text-sm text-ink"
                autoFocus
              />
              <div className="mt-2 flex gap-2 justify-end">
                <button
                  type="button"
                  onClick={handleCancelEdit}
                  disabled={saving}
                  className="rounded-lg border border-ink/10 bg-white px-3 py-1.5 text-sm font-medium text-ink disabled:opacity-50"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSaveEdit}
                  disabled={!editText.trim() || saving || anyBusy || staleDraft}
                  className="rounded-lg bg-accent px-3 py-1.5 text-sm font-medium text-white disabled:opacity-50"
                >
                  {editSaveLabel}
                </button>
              </div>
            </div>
          ) : (
            <div className="flex items-start gap-2">
              <p className="text-sm text-ink flex-1">
                {decorative
                  ? "This image is decorative and will not receive alt text."
                  : altText || <span className="italic text-ink-muted">No description generated</span>}
              </p>
              {(!decorative || change.reviewable || editableKeptFigure) && (
                <button
                  ref={editButton}
                  type="button"
                  {...named("edit")}
                  onClick={handleStartEdit}
                  disabled={anyBusy || isEditing}
                  className="shrink-0 rounded-lg border border-ink/10 bg-white px-2.5 py-1 text-xs font-medium text-ink-muted hover:text-ink disabled:opacity-50"
                >
                  {decorative ? "Add description" : altText ? "Edit" : "Add"}
                </button>
              )}
            </div>
          )}
        </div>
      )}

      {/* Model reasoning */}
      {typeof change.metadata.summary === "string" && change.metadata.summary.trim() && (
        <details className="mt-3 text-sm">
          <summary className="cursor-pointer text-xs font-medium text-ink-muted hover:text-ink">
            Model reasoning
          </summary>
          <p className="mt-1.5 text-sm text-ink-light pl-1">{change.metadata.summary as string}</p>
        </details>
      )}

      {isPending && !batchMode && (
        <div className="mt-4 flex flex-wrap gap-2">
          <button
            type="button"
            {...named("keep")}
            onClick={() => onKeep(change)}
            disabled={anyBusy || isEditing}
            className="rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          >
            {keepLabel}
          </button>
          <button
            type="button"
            {...named("undo")}
            onClick={() => onUndo(change)}
            disabled={anyBusy || isEditing}
            className="rounded-lg border border-ink/10 bg-white px-4 py-2 text-sm font-medium text-ink disabled:opacity-50"
          >
            {undoLabel}
          </button>
        </div>
      )}

      {isPending && !batchMode && (
        <details className="mt-4">
          <summary className="cursor-pointer text-xs font-medium text-ink-muted hover:text-ink">
            Retry with AI feedback
          </summary>
          <div className="mt-2 rounded-lg border border-ink/8 bg-white/70 p-3">
            <textarea
              aria-label={`Feedback for the revised description of ${change.title}`}
              value={feedback}
              onChange={(event) => setFeedback(event.target.value)}
              disabled={anyBusy || isEditing}
              rows={3}
              className="w-full rounded-lg border border-ink-muted/75 bg-white px-3 py-2 text-sm text-ink placeholder:text-ink-muted"
              placeholder={
                isFigureDecision
                  ? "Describe how this image should be handled. The app will regenerate the description and rerun tagging and validation."
                  : "Explain what should change and the app will retry this edit."
              }
            />
            <div className="mt-3 flex justify-end">
              <button
                type="button"
                {...named("retry")}
                onClick={() => onRevise(change, feedback)}
                disabled={!feedback.trim() || anyBusy || isEditing}
                className="rounded-lg border border-accent/20 bg-accent/10 px-4 py-2 text-sm font-medium text-accent disabled:opacity-50"
              >
                {retryLabel}
              </button>
            </div>
          </div>
        </details>
      )}

      {actionError && (
        <div role="alert" className="mt-3 rounded-lg border border-error/25 bg-error-light/40 px-3 py-2 text-sm text-error">
          {actionError.message || "Action failed"}
        </div>
      )}
    </div>
  );
}
