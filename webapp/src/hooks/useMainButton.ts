import { useEffect } from "react";

interface MainButtonOpts {
  text?: string;
  enabled?: boolean;
  visible?: boolean;
  onClick?: () => void;
}

// Drive the Telegram MainButton atomically for the current screen.
// offClick the registered handler before the next registration so handlers never
// stack and double-fire (FOUN-04). Pass a stable (memoized) onClick.
export function useMainButton(opts: MainButtonOpts): void {
  const { text, enabled, visible, onClick } = opts;

  useEffect(() => {
    const mb = window.Telegram?.WebApp.MainButton;
    if (!mb) return;

    // Hide-only path: callers passing { visible: false } supply no text/onClick,
    // so honor the hide intent and skip setText/onClick on undefined values.
    if (visible === false) {
      mb.hide();
      return () => {
        mb.hide();
      };
    }

    if (text !== undefined) mb.setText(text);
    if (enabled === false) mb.disable();
    else mb.enable();
    mb.show();
    if (onClick) mb.onClick(onClick);

    return () => {
      if (onClick) mb.offClick(onClick);
      mb.hide();
    };
  }, [text, enabled, visible, onClick]);
}
