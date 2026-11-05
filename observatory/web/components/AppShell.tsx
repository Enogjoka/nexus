"use client";

import { useCallback, useState, useSyncExternalStore, type ReactNode } from "react";

import { DataProvider } from "@/lib/data";
import { forgetToken, getToken, subscribeToken } from "@/lib/token";

import DeskStrip from "./DeskStrip";
import { Rail, TabBar } from "./Nav";
import TokenScreen from "./TokenScreen";

// The static shell renders with no data at all. Only after mount, on this
// device, is a stored token read; without one the token screen is shown.

export default function AppShell({ children }: { children: ReactNode }) {
  const token = useSyncExternalStore(subscribeToken, getToken, () => undefined);
  const [rejected, setRejected] = useState(false);

  const onAuthFail = useCallback(() => {
    setRejected(true);
    forgetToken();
  }, []);

  if (token === undefined) {
    // Pre-render and the first client frame: no storage has been read yet.
    return <div className="min-h-dvh bg-vault" aria-busy="true" />;
  }
  if (token === null) {
    return <TokenScreen rejected={rejected} onAccepted={() => setRejected(false)} />;
  }

  return (
    <DataProvider token={token} onAuthFail={onAuthFail}>
      <Rail />
      <div className="min-h-dvh md:pl-[72px]">
        <DeskStrip />
        <main className="mx-auto max-w-[1600px] px-4 pt-5 pb-[calc(5rem+env(safe-area-inset-bottom))] md:px-6 md:pb-10">
          {children}
        </main>
      </div>
      <TabBar />
    </DataProvider>
  );
}
