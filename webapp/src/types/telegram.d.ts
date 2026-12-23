/**
 * Minimal type declarations for the Telegram WebApp JS SDK.
 * Loaded via <script> in index.html; available as window.Telegram.WebApp.
 */

interface TelegramWebAppUser {
  id: number;
  first_name: string;
  last_name?: string;
  username?: string;
  language_code?: string;
}

interface TelegramThemeParams {
  bg_color?: string;
  text_color?: string;
  hint_color?: string;
  link_color?: string;
  button_color?: string;
  button_text_color?: string;
  secondary_bg_color?: string;
}

interface TelegramMainButton {
  text: string;
  color: string;
  textColor: string;
  isVisible: boolean;
  isActive: boolean;
  isProgressVisible: boolean;
  setText(text: string): this;
  onClick(fn: () => void): this;
  offClick(fn: () => void): this;
  show(): this;
  hide(): this;
  enable(): this;
  disable(): this;
  showProgress(leaveActive?: boolean): this;
  hideProgress(): this;
}

interface TelegramBackButton {
  isVisible: boolean;
  onClick(fn: () => void): this;
  offClick(fn: () => void): this;
  show(): this;
  hide(): this;
}

interface TelegramHapticFeedback {
  impactOccurred(style: "light" | "medium" | "heavy" | "rigid" | "soft"): this;
  notificationOccurred(type: "error" | "success" | "warning"): this;
  selectionChanged(): this;
}

// Telegram WebApp events the app listens to (theme, viewport, Bot API 8.0 safe-area).
type TelegramEvent =
  | "themeChanged"
  | "viewportChanged"
  | "safeAreaChanged"
  | "contentSafeAreaChanged"
  | "fullscreenChanged";

interface TelegramWebApp {
  ready(): void;
  expand(): void;
  close(): void;
  colorScheme: "light" | "dark";
  themeParams: TelegramThemeParams;
  initData: string;
  initDataUnsafe: {
    user?: TelegramWebAppUser;
    auth_date: number;
    hash: string;
  };
  MainButton: TelegramMainButton;
  BackButton: TelegramBackButton;
  HapticFeedback: TelegramHapticFeedback;
  viewportHeight: number;
  viewportStableHeight: number;
  isExpanded: boolean;
  safeAreaInset: { top: number; bottom: number; left: number; right: number };
  contentSafeAreaInset: { top: number; bottom: number; left: number; right: number };
  isFullscreen: boolean;
  requestFullscreen(): void;
  exitFullscreen(): void;
  disableVerticalSwipes(): void;
  enableVerticalSwipes(): void;
  isVersionAtLeast(version: string): boolean;
  version: string;
  platform: string;
  onEvent(eventType: TelegramEvent, callback: () => void): void;
  offEvent(eventType: TelegramEvent, callback: () => void): void;
}

interface Window {
  Telegram?: {
    WebApp: TelegramWebApp;
  };
}

declare const Telegram: { WebApp: TelegramWebApp } | undefined;
