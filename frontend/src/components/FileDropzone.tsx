import { useImperativeHandle, useRef, type ChangeEvent, type DragEvent, type Ref } from "react";

import { useMachine } from "../hooks/useMachine";
import { dropzoneMode, dropzoneTransition, type DropzoneState } from "../state/dropzone";
import { MAX_ACTIVE_UPLOADS, MAX_UPLOAD_LABEL, MAX_UPLOAD_PAGES } from "../state/upload";

export interface FileDropzoneHandle {
  focus: () => void;
}

interface FileDropzoneProps {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
  ref?: Ref<FileDropzoneHandle>;
}

export default function FileDropzone({ onFiles, disabled = false, ref }: FileDropzoneProps) {
  const { state: dragState, send: dragSend } = useMachine<DropzoneState, Parameters<typeof dropzoneTransition>[1]>("idle", dropzoneTransition);
  const isDragging = dropzoneMode(dragState, disabled) === "dragging";
  const zone = useRef<HTMLButtonElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  useImperativeHandle(ref, () => ({ focus: () => zone.current?.focus() }), []);

  // The browser's file picker can come back after the zone was disabled.
  const take = (files: FileList | null) => {
    if (!disabled && files && files.length > 0) onFiles([...files]);
  };
  const handleDragOver = (event: DragEvent) => {
    if (disabled) return;
    event.preventDefault();
    event.stopPropagation();
    dragSend("enter");
  };
  const handleDragLeave = (event: DragEvent) => {
    // Moving over what is inside the zone is not leaving it.
    if (!event.currentTarget.contains(event.relatedTarget as Node | null)) dragSend("leave");
  };
  const handleDrop = (event: DragEvent) => {
    dragSend("drop");
    if (disabled) return;
    event.preventDefault();
    event.stopPropagation();
    take(event.dataTransfer.files);
  };
  const handlePicked = (event: ChangeEvent<HTMLInputElement>) => {
    take(event.target.files);
    // So that choosing the same file again counts as a change.
    event.target.value = "";
  };

  return (
    <>
      <input ref={picker} type="file" accept=".pdf,application/pdf" multiple hidden onChange={handlePicked} />
      <button
        ref={zone}
        type="button"
        onClick={() => picker.current?.click()}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        disabled={disabled}
        className={`
          w-full rounded-2xl border-2 border-dashed border-accent px-6 py-12 text-center transition-colors
          ${isDragging ? "bg-accent-light" : "bg-surface enabled:hover:bg-accent-light/50"}
          ${disabled ? "opacity-50 cursor-not-allowed" : ""}
        `}
      >
        <span className={`mx-auto mb-4 grid size-14 place-items-center rounded-full ${isDragging ? "bg-accent text-white" : "bg-accent-light text-accent"}`}>
          <svg aria-hidden="true"
            width="28"
            height="28"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
            <polyline points="17 8 12 3 7 8" />
            <line x1="12" y1="3" x2="12" y2="15" />
          </svg>
        </span>

        <span className="block font-display text-xl font-semibold leading-tight text-heading mb-2">
          {isDragging ? "Drop your PDFs here" : "Upload PDFs"}
        </span>
        <span className="block text-sm text-ink-muted max-w-md mx-auto text-pretty">
          Choose files, or drag them here.
          <br />
          Up to {MAX_ACTIVE_UPLOADS} at a time, {MAX_UPLOAD_PAGES} pages and {MAX_UPLOAD_LABEL} each.
          <br />
          They wait in line and start on their own.
        </span>
      </button>
    </>
  );
}
