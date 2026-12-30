import { useCallback, useImperativeHandle, useRef, type Ref } from "react";

import { useMachine } from "../hooks/useMachine";
import { acceptPickedFiles, dropzoneMode, dropzoneTransition, type DropzoneState } from "../state/dropzone";
import { MAX_UPLOAD_LABEL } from "../state/upload";

export interface FileDropzoneHandle {
  focus: () => void;
}

interface FileDropzoneProps {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
  ref?: Ref<FileDropzoneHandle>;
}

export default function FileDropzone({ onFiles, disabled, ref }: FileDropzoneProps) {
  const { state: dragState, send: dragSend } = useMachine<DropzoneState, Parameters<typeof dropzoneTransition>[1]>("idle", dropzoneTransition);
  const mode = dropzoneMode(dragState, disabled === true);
  const isDragging = mode === "dragging";
  const zone = useRef<HTMLButtonElement>(null);
  useImperativeHandle(ref, () => ({ focus: () => zone.current?.focus() }), []);

  const handleDragOver = useCallback((e: React.DragEvent<HTMLButtonElement>) => {
    e.preventDefault();
    e.stopPropagation();
    if (!e.currentTarget.disabled) dragSend("enter");
  }, [dragSend]);

  const handleDragLeave = useCallback((e: React.DragEvent<HTMLButtonElement>) => {
    e.preventDefault();
    e.stopPropagation();
    // Only set isDragging false when actually leaving the dropzone,
    // not when moving over child elements
    if (
      e.currentTarget instanceof Node &&
      !e.currentTarget.contains(e.relatedTarget as Node)
    ) {
      dragSend("leave");
    }
  }, [dragSend]);

  const handleDrop = useCallback(
    (e: React.DragEvent<HTMLButtonElement>) => {
      e.preventDefault();
      e.stopPropagation();
      dragSend("drop");
      if (disabled) return;

      acceptPickedFiles(Array.from(e.dataTransfer.files), false, onFiles);
    },
    [onFiles, disabled, dragSend],
  );

  const handleClick = useCallback(() => {
    if (disabled) return;
    const input = document.createElement("input");
    input.type = "file";
    input.accept = ".pdf,application/pdf";
    input.multiple = true;
    input.onchange = () => {
      // The picker can finish after props changed or the component unmounted.
      acceptPickedFiles(Array.from(input.files || []), zone.current?.disabled !== false, onFiles);
    };
    input.click();
  }, [onFiles, disabled]);

  return (
    <button
      ref={zone}
      type="button"
      onClick={handleClick}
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
        {isDragging ? "Drop your PDFs here" : "Upload PDF documents"}
      </span>
      <span className="block text-sm text-ink-muted max-w-md mx-auto text-pretty">
        Drag and drop PDF files, or click to browse.
        <br />
        Up to {MAX_UPLOAD_LABEL} per PDF.
        <br />
        Add as many as you need. Files wait in line and start on their own.
      </span>
    </button>
  );
}
