"use client";

import {
  Activity,
  BarChart3,
  CandlestickChart,
  FlaskConical,
  LayoutDashboard,
  Menu as MenuIcon,
  Monitor,
  Moon,
  Radar,
  Server,
  Sun,
  Wallet,
  X,
  type LucideIcon,
} from "lucide-react";
import Link, { useLinkStatus } from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { ReactNode } from "react";

import { ConfirmProvider } from "@/components/ui/client";
import { Spinner } from "@/components/ui/primitives";
import { cx } from "@/lib/cx";

import { SystemStatusBar } from "./SystemStatusBar";
import {
  applyTextSize,
  applyThemePreference,
  readTextSize,
  readThemePreference,
  type TextSize,
  type ThemePreference,
} from "./theme";

type NavItem = {
  href: string;
  icon: LucideIcon;
  label: string;
  match: (path: string) => boolean;
};

export const NAV_SECTIONS: Array<{ items: NavItem[]; label: string }> = [
  {
    label: "Monitor",
    items: [
      { href: "/", icon: LayoutDashboard, label: "Overview", match: (path) => path === "/" },
      {
        href: "/trading",
        icon: CandlestickChart,
        label: "Trading",
        match: (path) => path.startsWith("/trading"),
      },
      {
        href: "/activity",
        icon: Activity,
        label: "Activity",
        match: (path) => path.startsWith("/activity"),
      },
    ],
  },
  {
    label: "Research",
    items: [
      { href: "/research", icon: FlaskConical, label: "Forskning", match: (path) => path.startsWith("/research") },
      { href: "/wallets", icon: Wallet, label: "Wallets", match: (path) => path.startsWith("/wallets") },
      {
        href: "/discovery",
        icon: Radar,
        label: "Discovery",
        match: (path) => path.startsWith("/discovery"),
      },
      {
        href: "/analytics",
        icon: BarChart3,
        label: "Analytics",
        match: (path) => path.startsWith("/analytics"),
      },
    ],
  },
  {
    label: "Infrastructure",
    items: [
      { href: "/system", icon: Server, label: "System", match: (path) => path.startsWith("/system") },
    ],
  },
];

export function AppShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const [drawerOpen, setDrawerOpen] = useState(false);

  useEffect(() => {
    setDrawerOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!drawerOpen) return;
    const desktop = window.matchMedia("(min-width: 64rem)");
    const dismiss = () => setDrawerOpen(false);
    desktop.addEventListener("change", dismiss);
    return () => desktop.removeEventListener("change", dismiss);
  }, [drawerOpen]);

  return (
    <ConfirmProvider>
      <a
        href="#main-content"
        className="sr-only fixed left-3 top-3 z-[100] rounded-md bg-surface px-3 py-2 text-sm font-medium shadow-pop focus:not-sr-only"
      >
        Skip to content
      </a>
      <div className="min-h-screen lg:grid lg:grid-cols-[14rem_minmax(0,1fr)]">
        <aside className="app-rail hidden border-r border-line lg:block">
          <div className="sticky top-0 flex h-dvh flex-col">
            {!drawerOpen && <Sidebar pathname={pathname} />}
          </div>
        </aside>

        <div className="flex min-w-0 flex-col">
          <div className="sticky top-0 z-20 border-b border-line bg-surface/95 backdrop-blur supports-[backdrop-filter]:bg-surface/85">
            <div className="flex h-12 items-center gap-2 px-3 lg:hidden">
              <button
                type="button"
                onClick={() => setDrawerOpen(true)}
                aria-expanded={drawerOpen}
                aria-haspopup="dialog"
                className="inline-flex size-10 items-center justify-center rounded-md text-fg-2 hover:bg-surface-3"
                aria-label="Open navigation"
              >
                <MenuIcon className="h-4 w-4" aria-hidden="true" />
              </button>
              <Brand />
            </div>
            <SystemStatusBar />
          </div>
          <main
            id="main-content"
            className="mx-auto flex w-full max-w-[1760px] min-w-0 flex-1 flex-col gap-4 px-3 py-4 sm:px-5 lg:px-6 lg:py-6 xl:gap-5"
          >
            {children}
          </main>
        </div>
      </div>

      {drawerOpen && <MobileNavigation pathname={pathname} close={() => setDrawerOpen(false)} />}
    </ConfirmProvider>
  );
}

function MobileNavigation({ pathname, close }: { pathname: string; close: () => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const dialog = ref.current!;
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    dialog.showModal();
    return () => {
      dialog.close();
      document.body.style.overflow = previous;
    };
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label="Navigation"
      onCancel={close}
      onClick={(event) => { if (event.target === event.currentTarget) close(); }}
      className="app-rail fixed inset-y-0 left-0 m-0 h-dvh max-h-none w-72 max-w-[92vw] p-0 shadow-pop backdrop:bg-[var(--overlay)]"
    >
      <div className="flex h-full flex-col">
        <button type="button" onClick={close} aria-label="Close navigation"
          className="absolute right-2 top-2 inline-flex size-10 items-center justify-center rounded-lg text-fg-2 hover:bg-surface-3">
          <X className="size-5" aria-hidden="true" />
        </button>
        <Sidebar pathname={pathname} close={close} />
      </div>
    </dialog>
  );
}

function Sidebar({ pathname, close }: { pathname: string; close?: () => void }) {
  return (
    <>
      <div className="flex h-16 shrink-0 items-center border-b border-line px-5">
        <Brand />
      </div>
      <nav aria-label="Primary navigation" className="flex-1 overflow-y-auto px-3 pb-5">
        {NAV_SECTIONS.map((section) => (
          <div key={section.label} className="mt-7 first:mt-5">
            <p className="px-3 pb-2 text-2xs font-semibold uppercase tracking-[0.1em] text-fg-4">{section.label}</p>
            <ul className="grid gap-1">
              {section.items.map((item) => {
                const Icon = item.icon;
                const active = item.match(pathname);
                return (
                  <li key={item.href}>
                    <Link
                      href={item.href}
                      onClick={close}
                      aria-current={active ? "page" : undefined}
                      className={cx(
                        "flex h-10 items-center gap-3 rounded-lg px-3 text-sm transition-colors",
                        active
                          ? "font-semibold text-fg"
                          : "text-fg-2 hover:bg-surface-2 hover:text-fg",
                      )}
                    >
                      <Icon
                        className={cx("size-[1.125rem] shrink-0", active ? "text-fg" : "text-fg-3")}
                        strokeWidth={1.75}
                        aria-hidden="true"
                      />
                      {item.label}
                      <NavigationProgress />
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>
      <div className="grid gap-3 border-t border-line p-4">
        <TextSizeToggle />
        <ThemeToggle />
        <AppVersion />
      </div>
    </>
  );
}

function NavigationProgress() {
  const { pending } = useLinkStatus();
  return pending ? (
    <span role="status" className="ml-auto text-info">
      <Spinner />
      <span className="sr-only">Loading page</span>
    </span>
  ) : null;
}

// Commit date and hash of the deployed build; "dev" outside a VPS deployment.
const APP_VERSION = process.env.NEXT_PUBLIC_APP_VERSION || "dev";

function AppVersion() {
  return (
    <p className="flex items-center justify-between gap-2 text-xs text-fg-3">
      <span>Version</span>
      <span className="truncate font-mono text-fg-2" title={`Version ${APP_VERSION}`}>
        {APP_VERSION}
      </span>
    </p>
  );
}

export function Brand() {
  return (
    <Link href="/" className="inline-flex items-center gap-2 text-fg">
      <svg viewBox="0 0 32 32" className="size-8" aria-hidden="true">
        <rect width="32" height="32" rx="9" fill="#3264df" />
        <path d="M7 18V8h10M15 24h10V14" fill="none" stroke="#adcdff" strokeWidth="2.5" strokeLinecap="round" />
        <path d="m8 23 6-7 4 2 6-9" fill="none" stroke="white" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
      <span className="text-lg font-semibold tracking-[-0.035em]">Copy Agent</span>
    </Link>
  );
}

const THEME_OPTIONS: Array<{ icon: LucideIcon; label: string; value: ThemePreference }> = [
  { icon: Monitor, label: "System theme", value: "system" },
  { icon: Sun, label: "Light theme", value: "light" },
  { icon: Moon, label: "Dark theme", value: "dark" },
];

function ThemeToggle() {
  const [preference, setPreference] = useState<ThemePreference>("system");

  useEffect(() => {
    setPreference(readThemePreference());
  }, []);

  useEffect(() => {
    if (preference !== "system" || typeof window.matchMedia !== "function") {
      return;
    }
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const handleChange = () => applyThemePreference("system");
    media.addEventListener("change", handleChange);
    return () => media.removeEventListener("change", handleChange);
  }, [preference]);

  return (
    <div className="flex items-center justify-between gap-2">
      <span className="text-xs text-fg-3">Theme</span>
      <div className="inline-flex rounded-md border border-line bg-surface-2 p-0.5" role="group" aria-label="Theme">
        {THEME_OPTIONS.map((option) => {
          const Icon = option.icon;
          const active = preference === option.value;
          return (
            <button
              key={option.value}
              type="button"
              aria-pressed={active}
              aria-label={option.label}
              title={option.label}
              onClick={() => {
                setPreference(option.value);
                applyThemePreference(option.value);
              }}
              className={cx(
                "inline-flex h-7 w-8 items-center justify-center rounded",
                active ? "bg-surface-3 text-white shadow-sm" : "text-fg-3 hover:text-fg",
              )}
            >
              <Icon className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
          );
        })}
      </div>
    </div>
  );
}

const TEXT_SIZE_OPTIONS: Array<{ className: string; label: string; value: TextSize }> = [
  { className: "text-xs", label: "Normal text size", value: "normal" },
  { className: "text-sm", label: "Large text size", value: "large" },
  { className: "text-base", label: "Larger text size", value: "larger" },
];

function TextSizeToggle() {
  const [size, setSize] = useState<TextSize>("normal");

  useEffect(() => {
    setSize(readTextSize());
  }, []);

  return (
    <div className="flex items-center justify-between gap-2">
      <span className="text-xs text-fg-3">Text size</span>
      <div className="inline-flex rounded-md border border-line bg-surface-2 p-0.5" role="group" aria-label="Text size">
        {TEXT_SIZE_OPTIONS.map((option) => {
          const active = size === option.value;
          return (
            <button
              key={option.value}
              type="button"
              aria-pressed={active}
              aria-label={option.label}
              title={option.label}
              onClick={() => {
                setSize(option.value);
                applyTextSize(option.value);
              }}
              className={cx(
                "inline-flex h-7 w-8 items-center justify-center rounded font-semibold leading-none",
                option.className,
                active ? "bg-surface-3 text-white shadow-sm" : "text-fg-3 hover:text-fg",
              )}
            >
              A
            </button>
          );
        })}
      </div>
    </div>
  );
}
