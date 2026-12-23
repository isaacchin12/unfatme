import { useEffect } from "react";

// Boot the Telegram SDK and keep the theme in sync.
// Lifts applyTelegramTheme from App.tsx verbatim and adds the .dark class toggle:
// applyTelegramTheme only overrides bg/bg2/text/hint/accent from themeParams, while
// the design's full dark token set is driven by the .dark class off colorScheme (FOUN-02).
export function useTelegram(): TelegramWebApp | undefined {
  const tg = window.Telegram?.WebApp;

  useEffect(() => {
    const tg = window.Telegram?.WebApp;
    if (!tg) return;

    tg.ready();
    tg.expand();

    if (typeof tg.disableVerticalSwipes === "function") {
      tg.disableVerticalSwipes();
    }

    const root = document.documentElement;
    const applyTheme = () => {
      const p = tg.themeParams;
      const r = root.style;
      if (p.bg_color) r.setProperty("--bg", p.bg_color);
      if (p.secondary_bg_color) r.setProperty("--bg2", p.secondary_bg_color);
      if (p.text_color) r.setProperty("--text", p.text_color);
      if (p.hint_color) r.setProperty("--hint", p.hint_color);
      if (p.link_color) r.setProperty("--accent", p.link_color);
      root.classList.toggle("dark", tg.colorScheme === "dark");
    };

    const applyInsets = () => {
      const top = (tg.safeAreaInset?.top ?? 0) + (tg.contentSafeAreaInset?.top ?? 0);
      const bottom = (tg.safeAreaInset?.bottom ?? 0) + (tg.contentSafeAreaInset?.bottom ?? 0);
      const topInset = top || (tg.isFullscreen ? 56 : 0);
      root.style.setProperty("--telegram-inset-top", `${topInset}px`);
      root.style.setProperty("--telegram-inset-bottom", `${bottom}px`);
    };

    const insetEvents = ["safeAreaChanged", "contentSafeAreaChanged", "fullscreenChanged"] as const;
    applyTheme();
    applyInsets();
    tg.onEvent("themeChanged", applyTheme);
    for (const event of insetEvents) tg.onEvent(event, applyInsets);
    return () => {
      tg.offEvent("themeChanged", applyTheme);
      for (const event of insetEvents) tg.offEvent(event, applyInsets);
      root.style.removeProperty("--telegram-inset-top");
      root.style.removeProperty("--telegram-inset-bottom");
    };
  }, []);

  return tg;
}
