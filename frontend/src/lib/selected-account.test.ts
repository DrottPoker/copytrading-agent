import { afterEach, describe, expect, it } from "vitest";

import {
  accountFromCookie,
  readRememberedAccount,
  rememberSelectedAccount,
  SELECTED_ACCOUNT_COOKIE,
  SELECTED_ACCOUNT_STORAGE_KEY,
} from "./selected-account";

function cookieValue(name: string) {
  const entry = document.cookie.split("; ").find((item) => item.startsWith(`${name}=`));
  return entry === undefined ? null : entry.slice(name.length + 1);
}

describe("selected account", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.cookie = `${SELECTED_ACCOUNT_COOKIE}=; Path=/; Max-Age=0`;
  });

  it("remembers the account for the trading page and the analytics page", () => {
    rememberSelectedAccount("paper:main account");

    expect(window.localStorage.getItem(SELECTED_ACCOUNT_STORAGE_KEY)).toBe("paper:main account");
    expect(readRememberedAccount()).toBe("paper:main account");
    expect(cookieValue(SELECTED_ACCOUNT_COOKIE)).toBe(encodeURIComponent("paper:main account"));
  });

  it("has no remembered account before one is selected", () => {
    expect(readRememberedAccount()).toBeNull();
  });

  it("reads the account from a decoded cookie value", () => {
    expect(accountFromCookie(" paper:main ")).toBe("paper:main");
    expect(accountFromCookie("100%")).toBe("100%");
    expect(accountFromCookie("  ")).toBeNull();
    expect(accountFromCookie(undefined)).toBeNull();
  });
});
