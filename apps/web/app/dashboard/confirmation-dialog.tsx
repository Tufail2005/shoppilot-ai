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
    const trigger = document.activeElement;
    modal.showModal();
    cancel.current?.focus();
    return () => {
      modal.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus();
    };
  }, []);

  return (
    <dialog ref={dialog} aria-labelledby={titleId} aria-describedby={descriptionId}
      className="sp-card m-auto max-h-[85dvh] w-[min(90vw,32rem)] overflow-auto backdrop:bg-[#081426aa]"
      onCancel={(event) => { event.preventDefault(); onCancel(); }}>
      <form className="space-y-3" onSubmit={onSubmit}>
        <h3 id={titleId} className="text-xl font-semibold">{title}</h3>
        <div id={descriptionId} className="space-y-2">{children}</div>
        <div className="flex flex-wrap gap-2">
          <button ref={cancel} className="sp-button" type="button" onClick={onCancel}>Cancel</button>
          <button className="sp-primary" type="submit" disabled={disabled}>
            {confirmLabel}
          </button>
        </div>
      </form>
    </dialog>
  );
}
