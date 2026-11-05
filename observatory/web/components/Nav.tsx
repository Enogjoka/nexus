"use client";

import { Activity, CandlestickChart, GitBranch, HeartPulse, LayoutDashboard, LineChart, LogOut, Workflow, type LucideIcon } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";

import { forgetToken } from "@/lib/token";

interface Item {
  href: string;
  label: string;
  icon: LucideIcon;
}

export const SCREENS: Item[] = [
  { href: "/", label: "Command", icon: LayoutDashboard },
  { href: "/agents", label: "Agents", icon: Workflow },
  { href: "/activity", label: "Activity", icon: Activity },
  { href: "/trades", label: "Trades", icon: CandlestickChart },
];

const SOON: Item[] = [
  { href: "#", label: "Trace", icon: GitBranch },
  { href: "#", label: "Performance", icon: LineChart },
  { href: "#", label: "Health", icon: HeartPulse },
];

// Links do not prefetch: with a static export, Next first probes each page
// with a HEAD request, which this read-only server does not answer (it serves
// GET only), so prefetching would fail and retry every 10 seconds.

function isActive(pathname: string, href: string): boolean {
  if (href === "/") return pathname === "/";
  return pathname === href || pathname.startsWith(`${href}/`);
}

export function confirmForget() {
  if (window.confirm("Forget the observatory token on this device?")) forgetToken();
}

/** Desktop: a slim 72px rail, icon above label. The active screen is fine-gold. */
export function Rail() {
  const pathname = usePathname() ?? "/";
  return (
    <nav aria-label="Screens" className="fixed inset-y-0 left-0 z-30 hidden w-[72px] flex-col items-stretch border-r border-hairline bg-vault md:flex">
      <div className="py-4 text-center text-14 font-semibold text-parchment">Nexus</div>
      <ul className="flex flex-col gap-1 px-1.5">
        {SCREENS.map((item) => {
          const active = isActive(pathname, item.href);
          return (
            <li key={item.label}>
              <Link prefetch={false}
                href={item.href}
                aria-current={active ? "page" : undefined}
                className={`flex flex-col items-center gap-1 rounded-md py-2.5 text-12 ${
                  active ? "bg-ledger text-gold" : "text-ash hover:text-parchment"
                }`}
              >
                <item.icon className="size-5" aria-hidden />
                {item.label}
              </Link>
            </li>
          );
        })}
      </ul>
      <p className="mt-6 px-1 text-center text-12 text-ash">Soon</p>
      <ul className="mt-1 flex flex-col gap-1 px-1.5" aria-label="Coming soon">
        {SOON.map((item) => (
          <li key={item.label}>
            <span aria-disabled="true" title={`${item.label}: coming soon`} className="flex cursor-not-allowed flex-col items-center gap-1 py-2 text-12 text-ash/50">
              <item.icon className="size-4" aria-hidden />
              {item.label}
            </span>
          </li>
        ))}
      </ul>
      <button
        type="button"
        onClick={confirmForget}
        className="mt-auto mb-3 flex flex-col items-center gap-1 rounded-md px-1 py-2 text-12 text-ash hover:text-parchment"
        title="Remove the access token from this device"
      >
        <LogOut className="size-4" aria-hidden />
        Forget token
      </button>
    </nav>
  );
}

/** Phones only: the rail is hidden there, so Command carries the forget button. */
export function ForgetTokenButton() {
  return (
    <button
      type="button"
      onClick={confirmForget}
      className="mt-10 min-h-11 rounded-md border border-ash px-4 text-14 text-parchment md:hidden"
    >
      Forget the token on this device
    </button>
  );
}

/** Phones: four tabs at the bottom, within thumb reach. */
export function TabBar() {
  const pathname = usePathname() ?? "/";
  return (
    <nav
      aria-label="Screens"
      className="fixed inset-x-0 bottom-0 z-30 grid grid-cols-4 border-t border-hairline bg-vault pb-[env(safe-area-inset-bottom)] md:hidden"
    >
      {SCREENS.map((item) => {
        const active = isActive(pathname, item.href);
        return (
          <Link prefetch={false}
            key={item.label}
            href={item.href}
            aria-current={active ? "page" : undefined}
            className={`flex min-h-14 flex-col items-center justify-center gap-1 text-12 ${active ? "text-gold" : "text-ash"}`}
          >
            <item.icon className="size-5" aria-hidden />
            {item.label}
          </Link>
        );
      })}
    </nav>
  );
}
