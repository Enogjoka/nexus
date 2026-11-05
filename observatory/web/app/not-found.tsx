import type { Metadata } from "next";
import Link from "next/link";

export const metadata: Metadata = { title: "Not found" };

export default function NotFound() {
  return (
    <div className="py-16">
      <h1 className="text-28 font-semibold text-parchment">This page does not exist.</h1>
      <p className="mt-2 text-16 text-ash">
        The observatory has four screens: Command, Agents, Activity and Trades.{" "}
        <Link prefetch={false} href="/" className="text-parchment underline">
          Go to Command
        </Link>
        .
      </p>
    </div>
  );
}
