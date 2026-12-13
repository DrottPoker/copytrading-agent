import type { AccountType } from "@/lib/trading/types";

// Only the paper selection is shared with server-rendered analytics.
const LIVE_STORAGE_KEY = "copyagent.live.selectedAccountKey";
export const SELECTED_ACCOUNT_STORAGE_KEY = "copyagent.accounts.selectedAccountKey";
export const SELECTED_ACCOUNT_COOKIE = "copyagent_selected_account";
const COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 365;

export function rememberSelectedAccount(key: string, type: AccountType = "paper") {
  try {
    window.localStorage.setItem(type === "live" ? LIVE_STORAGE_KEY : SELECTED_ACCOUNT_STORAGE_KEY, key);
  } catch {
    // Local storage is optional.
  }
  if (type === "live") return;
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${SELECTED_ACCOUNT_COOKIE}=${encodeURIComponent(key)}; Path=/; Max-Age=${COOKIE_MAX_AGE_SECONDS}; SameSite=Lax${secure}`;
}

export function readRememberedAccount(type: AccountType = "paper"): string | null {
  try {
    return window.localStorage.getItem(type === "live" ? LIVE_STORAGE_KEY : SELECTED_ACCOUNT_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** The remembered account key in a cookie value that Next has already decoded, or null. */
export function accountFromCookie(value: string | null | undefined): string | null {
  return value?.trim() || null;
}
