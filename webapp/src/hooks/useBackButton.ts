import { useEffect } from "react";

// Show/hide the Telegram BackButton off `visible` and wire its tap to `onBack`.
// Register and tear down the same handler ref (offClick) so taps never stack (FOUN-03).
// Pass a stable (memoized) onBack, e.g. the nav `pop` from context.
export function useBackButton(visible: boolean, onBack: () => void): void {
  useEffect(() => {
    const bb = window.Telegram?.WebApp.BackButton;
    if (!bb) return;

    if (visible) {
      bb.onClick(onBack);
      bb.show();
    } else {
      bb.hide();
    }
    return () => {
      bb.offClick(onBack);
      bb.hide();
    };
  }, [visible, onBack]);
}
