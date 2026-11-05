"use client";

import { ChevronRight, Info } from "lucide-react";
import type { ReactNode } from "react";

/** A titled section with a hairline above it. No box: boxes are reserved for the hero and agent cards. */
export function Section({
  title,
  aside,
  children,
  className = "",
}: {
  title: string;
  aside?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`min-w-0 border-t border-hairline pt-4 ${className}`}>
      <div className="mb-3 flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h2 className="text-20 font-semibold text-parchment">{title}</h2>
        {aside && <div className="text-14 text-ash">{aside}</div>}
      </div>
      {children}
    </section>
  );
}

/** The one place internal names (PARSE_FALLBACK, RULE0, order ids) may appear. */
export function Details({ children, label = "Details" }: { children: ReactNode; label?: string }) {
  return (
    <details className="group mt-2 text-12 text-ash">
      <summary className="inline-flex items-center gap-1 rounded-sm py-1 hover:text-parchment">
        <ChevronRight className="size-3.5 group-open:rotate-90" aria-hidden />
        {label}
      </summary>
      <div className="mt-1 pl-[18px] leading-5 [overflow-wrap:anywhere]">{children}</div>
    </details>
  );
}

/**
 * One sentence saying why the panel shows older data. Ash with an icon, not
 * caution: caution is kept for what is actually wrong (expiry, a stale
 * sensor, the kernel bypass).
 */
export function Notice({ children }: { children: ReactNode }) {
  return (
    <p className="mb-3 flex gap-2 text-14 text-ash">
      <Info className="mt-0.5 size-4 shrink-0" aria-hidden />
      <span className="min-w-0">{children}</span>
    </p>
  );
}

/** The explicit empty state: what is empty, and why. Never a blank panel. */
export function Empty({ children }: { children: ReactNode }) {
  return <p className="py-2 text-14 text-ash">{children}</p>;
}

export function Waiting({ what }: { what: string }) {
  return <p className="py-2 text-14 text-ash">Waiting for the first answer about {what}.</p>;
}

/** A solid status dot. No pulse, no blink: the dot is a state, not a motion. */
export function Dot({ color, label }: { color: string; label?: string }) {
  return (
    <span
      className="inline-block size-2.5 shrink-0 rounded-full"
      style={{ background: color }}
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
    />
  );
}
