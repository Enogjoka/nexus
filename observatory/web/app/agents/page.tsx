import type { Metadata } from "next";

import AgentFlow from "@/components/agents";

export const metadata: Metadata = { title: "Agents" };

export default function AgentsPage() {
  return <AgentFlow />;
}
