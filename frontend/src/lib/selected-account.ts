/**
  The account the operator selected last. The trading page reads it from local storage, and the
  analytics page, rendered on the server, reads the same key from a cookie as its default account.
*/

export const SELECTED_ACCOUNT_STORAGE_KEY = "copyagent.accounts.selectedAccountKey";
export const SELECTED_ACCOUNT_COOKIE = "copyagent_selected_account";
const COOKIE_MAX_AGE_SECONDS = 60 * 60 * 24 * 365;

export function rememberSelectedAccount(key: string) {
  try {
    window.localStorage.setItem(SELECTED_ACCOUNT_STORAGE_KEY, key);
  } catch {
    // Local storage is optional.
  }
  const secure = window.location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `${SELECTED_ACCOUNT_COOKIE}=${encodeURIComponent(key)}; Path=/; Max-Age=${COOKIE_MAX_AGE_SECONDS}; SameSite=Lax${secure}`;
}

export function readRememberedAccount(): string | null {
  try {
    return window.localStorage.getItem(SELECTED_ACCOUNT_STORAGE_KEY);
  } catch {
    return null;
  }
}

/** The remembered account key in a cookie value that Next has already decoded, or null. */
export function accountFromCookie(value: string | null | undefined): string | null {
  return value?.trim() || null;
}
