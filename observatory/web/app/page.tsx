import type { Metadata } from "next";

import { OpenPositions, Performance, PosturePanel, RightNow } from "@/components/command";
import { ForgetTokenButton } from "@/components/Nav";

export const metadata: Metadata = { title: "Command" };

export default function CommandPage() {
  return (
    <>
      <h1 className="sr-only">Command</h1>
      <div className="grid grid-cols-1 gap-x-8 gap-y-8 lg:grid-cols-12">
        <PosturePanel className="lg:col-span-8" />
        <RightNow className="border-t-0 pt-0 lg:col-span-4" />
        <Performance className="lg:col-span-8" />
        <OpenPositions className="lg:col-span-4" />
      </div>
      <ForgetTokenButton />
    </>
  );
}
