export type ComposerKeyState = {
  key: string;
  shiftKey: boolean;
  isComposing: boolean;
  keyCode?: number;
  draft: string;
  canSubmit: boolean;
};

export function shouldSubmitOnComposerKeyDown(state: ComposerKeyState): boolean {
  if (state.key !== "Enter" || state.shiftKey) {
    return false;
  }
  if (state.isComposing || state.keyCode === 229) {
    return false;
  }
  if (!state.canSubmit || state.draft.trim().length === 0) {
    return false;
  }
  return true;
}
