import type { Metadata } from "next";

import TradesScreen from "@/components/TradesScreen";

export const metadata: Metadata = { title: "Trades" };

export default function TradesPage() {
  return <TradesScreen />;
}
