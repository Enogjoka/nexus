"use client";

import { ChevronRight } from "lucide-react";
import { Fragment, useState } from "react";

import { useNow } from "@/lib/clock";
import { ago, fmtDay, fmtDayTime, fmtExact, formatPrice, formatR, rTone } from "@/lib/format";
import { POD_WORDS, routerResultWords, routerStateWords, swingPendingWords } from "@/lib/sentences";
import type { RouterRow, SwingRow, TradesResponse } from "@/lib/types";

import { Details, Empty, Notice, Section } from "./ui";

const TONE_CLASS = { profit: "text-profit", loss: "text-loss", flat: "text-parchment", none: "text-ash" } as const;

const STATUS_WORDS: Record<string, string> = {
  PENDING: "Waiting for entry",
  OPEN: "Open",
  STOPPED: "Stopped out",
  BE: "Break-even",
  TP2: "Took profit",
  EXPIRED: "Expired unfilled",
};

function SwingRowView({ row, nowMs }: { row: SwingRow; nowMs: number }) {
  const [open, setOpen] = useState(false);
  return (
    <Fragment>
      <tr className="border-b border-hairline">
        <td className="py-0">
          <button
            type="button"
            onClick={() => setOpen(!open)}
            aria-expanded={open}
            className="flex min-h-11 w-full items-center gap-1.5 py-2.5 text-left text-14 text-parchment"
            title={fmtExact(row.ts)}
          >
            <ChevronRight className={`size-3.5 shrink-0 text-ash ${open ? "rotate-90" : ""}`} aria-hidden />
            {fmtDayTime(row.ts)}
          </button>
        </td>
        <td className="text-14">{row.direction === "LONG" ? "Long" : "Short"}</td>
        <td className="hidden text-14 sm:table-cell">{row.grade ?? "None"}</td>
        <td className="text-right text-14">{formatPrice(row.entry)}</td>
        <td className="hidden text-right text-14 text-ash sm:table-cell">{formatPrice(row.stop)}</td>
        <td className={`text-right text-14 font-medium ${TONE_CLASS[rTone(row.outcome_r)]}`}>
          {row.outcome_r === null ? swingPendingWords(row.status) : formatR(row.outcome_r)}
        </td>
        <td className="hidden pl-4 text-14 text-ash md:table-cell">{STATUS_WORDS[row.status] ?? row.status}</td>
      </tr>
      {open && (
        <tr className="border-b border-hairline">
          <td colSpan={7} className="pt-1 pb-4">
            <div className="grid gap-4 pl-5 md:grid-cols-[2fr_1fr]">
              <div>
                <p className="text-12 text-ash">The analyst&apos;s thesis</p>
                <p className="mt-1 text-14 text-parchment">{row.thesis?.trim() || "No thesis was recorded for this signal."}</p>
              </div>
              <div className="space-y-1 text-14">
                <p className="text-ash sm:hidden">
                  Grade {row.grade ?? "none"}, stop {formatPrice(row.stop)}
                </p>
                <p className="text-ash md:hidden">{STATUS_WORDS[row.status] ?? row.status}</p>
                <p>
                  Targets {formatPrice(row.tp1)} and {formatPrice(row.tp2)}
                </p>
                <p className="text-ash">
                  {row.bar_time
                    ? `Filled on the ${fmtDayTime(row.bar_time)} bar`
                    : row.status === "PENDING"
                      ? "Not filled yet"
                      : "Never filled"}
                  {row.close_bar_time && row.bar_time ? `, closed on the ${fmtDayTime(row.close_bar_time)} bar` : ""}.
                </p>
                <p className="text-ash">
                  Worst {formatR(row.mae_r)}, best {formatR(row.mfe_r)} while open.
                </p>
                <p className="text-ash">Persisted {ago(row.ts, nowMs) ?? "at an unknown time"}.</p>
                <Details>
                  Signal {row.id}, symbol {row.symbol}, confidence {row.confidence ?? "unknown"}, doctrine at the time{" "}
                  {row.doctrine_bias ?? "not recorded"}. Bar times are the H1 bars on which the paper engine saw the
                  fill and the close, not wall-clock times.
                </Details>
              </div>
            </div>
          </td>
        </tr>
      )}
    </Fragment>
  );
}

const FIRST_ROWS = 25;

function SwingTable({ rows, nowMs }: { rows: SwingRow[]; nowMs: number }) {
  const [all, setAll] = useState(false);
  const shown = all ? rows : rows.slice(0, FIRST_ROWS);
  return (
    <>
    <div className="-mx-4 overflow-x-auto px-4 md:mx-0 md:px-0">
      <table className="w-full min-w-[340px] text-left">
        <thead>
          <tr className="border-b border-hairline text-12 text-ash">
            <th scope="col" className="py-2 pl-5 font-normal">Signal time</th>
            <th scope="col" className="font-normal">Direction</th>
            <th scope="col" className="hidden font-normal sm:table-cell">Grade</th>
            <th scope="col" className="text-right font-normal">Entry</th>
            <th scope="col" className="hidden text-right font-normal sm:table-cell">Stop</th>
            <th scope="col" className="text-right font-normal">Result</th>
            <th scope="col" className="hidden pl-4 font-normal md:table-cell">Status</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((r) => (
            <SwingRowView key={r.id} row={r} nowMs={nowMs} />
          ))}
        </tbody>
      </table>
    </div>
    {rows.length > FIRST_ROWS && (
      <button
        type="button"
        onClick={() => setAll(!all)}
        className="mt-3 min-h-11 rounded-md border border-ash px-4 py-2 text-14 text-parchment hover:border-parchment md:min-h-0"
      >
        {all ? `Show the newest ${FIRST_ROWS} only` : `Show all ${rows.length} signals`}
      </button>
    )}
    </>
  );
}

function RouterTable({ rows }: { rows: RouterRow[] }) {
  return (
    <ul className="divide-y divide-hairline">
      {rows.map((r) => (
        <li key={r.id} className="flex flex-wrap gap-x-5 py-2.5 text-14">
          <span>{fmtDayTime(r.opened_at ?? r.created_at)}</span>
          <span>{r.direction === "LONG" ? "Long" : "Short"}</span>
          <span className="text-ash" title={r.pod ?? r.source ?? undefined}>
            {r.pod ? POD_WORDS[r.pod] ?? "An unnamed pod" : "No pod recorded"}
          </span>
          <span>Entry {formatPrice(r.entry_px)}</span>
          <span className="text-ash" title={[r.state, r.close_reason].filter(Boolean).join(", ") || undefined}>
            {routerStateWords(r.state)}
          </span>
          <span className={r.state === "CLOSED" ? TONE_CLASS[rTone(r.realized_pnl_usd)] : "text-ash"}>
            {routerResultWords(r.state, r.realized_pnl_usd)}
          </span>
        </li>
      ))}
    </ul>
  );
}

export function TradeList({
  trades,
  error,
  notice,
}: {
  trades: TradesResponse | null;
  error?: string | null;
  notice?: string | null;
}) {
  const now = useNow();
  if (!trades) {
    return (
      <p className="text-14 text-ash">
        {error ? `Trades could not be loaded: ${error}. Retrying every 10 seconds.` : "Waiting for the first answer about trades."}
      </p>
    );
  }
  const span = `${fmtDay(trades.since)} to ${fmtDay(trades.until)}`;
  return (
    <div className="space-y-8">
      <Section title="Swing book" aside={`The analyst's signals from ${span}, managed by the paper engine`}>
        {notice && <Notice>{notice}</Notice>}
        {trades.swing.rows.length === 0 ? (
          <Empty>
            {trades.newest_data_at === null
              ? "No swing signals in this window, and none older on this database."
              : `No swing signals between ${fmtDay(trades.since)} and ${fmtDay(trades.until)}.`}
          </Empty>
        ) : (
          <SwingTable rows={trades.swing.rows} nowMs={now} />
        )}
        {trades.swing.truncated && <p className="mt-2 text-14 text-ash">Only the newest 1,000 signals are shown.</p>}
      </Section>
      <Section title="Router book" aside={`Pod orders through the kernel, ${span}`}>
        {trades.router.rows.length === 0 ? (
          <Empty>{`No router positions between ${fmtDay(trades.since)} and ${fmtDay(trades.until)}.`}</Empty>
        ) : (
          <RouterTable rows={trades.router.rows} />
        )}
      </Section>
    </div>
  );
}
