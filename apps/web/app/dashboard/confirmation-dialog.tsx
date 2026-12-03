"use client";

import { useId, useLayoutEffect, useRef, type FormEventHandler, type ReactNode } from "react";

export function ConfirmationDialog({ title, children, confirmLabel, disabled, onCancel, onSubmit }: {
  title: string;
  children: ReactNode;
  confirmLabel: string;
  disabled: boolean;
  onCancel: () => void;
  onSubmit: FormEventHandler<HTMLFormElement>;
}) {
  const titleId = useId();
  const descriptionId = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    const modal = dialog.current!;
    modal.showModal();
    cancel.current?.focus();
    return () => { modal.close(); };
  }, []);

  return (
    <dialog ref={dialog} aria-labelledby={titleId} aria-describedby={descriptionId}
      className="m-auto max-h-[85dvh] w-[min(90vw,32rem)] overflow-auto rounded-xl bg-white p-5 backdrop:bg-black/50"
      onCancel={(event) => { event.preventDefault(); onCancel(); }}>
      <form className="space-y-3" onSubmit={onSubmit}>
        <h3 id={titleId} className="text-xl font-semibold">{title}</h3>
        <div id={descriptionId} className="space-y-2">{children}</div>
        <div className="flex flex-wrap gap-2">
          <button ref={cancel} className="rounded border px-3 py-1" type="button" onClick={onCancel}>Cancel</button>
          <button className="rounded border px-3 py-1 disabled:opacity-50" type="submit" disabled={disabled}>
            {confirmLabel}
          </button>
        </div>
      </form>
    </dialog>
  );
}
