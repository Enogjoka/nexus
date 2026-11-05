"use client";

import { useState, type FormEvent } from "react";

import { ApiError, AuthError, apiGet } from "@/lib/api";
import { saveToken } from "@/lib/token";

export default function TokenScreen({ rejected, onAccepted }: { rejected: boolean; onAccepted: () => void }) {
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(rejected ? "The stored token was rejected. Enter the current one." : null);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    const token = value.trim();
    if (!token) return;
    setBusy(true);
    setError(null);
    try {
      await apiGet("/api/v1/state", token); // proves the token, not just the server
      saveToken(token);
      onAccepted();
    } catch (err) {
      if (err instanceof AuthError) setError("The observatory rejected that token.");
      else if (err instanceof ApiError && err.status === null) setError("The observatory cannot be reached from here.");
      else setError("The token could not be checked. Try again.");
    } finally {
      setBusy(false);
      setValue("");
    }
  };

  return (
    <main className="flex min-h-dvh items-center justify-center px-4">
      <form onSubmit={submit} className="w-full max-w-sm">
        <h1 className="text-28 font-semibold text-parchment">Nexus Observatory</h1>
        <p className="mt-2 text-16 text-ash">A read-only view of the gold desk. Enter the access token to continue.</p>

        <label htmlFor="token" className="mt-8 block text-14 text-parchment">
          Access token
        </label>
        <input
          id="token"
          type="password"
          autoComplete="off"
          autoCapitalize="off"
          autoCorrect="off"
          spellCheck={false}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          className="mt-2 w-full rounded-md border border-ash bg-vault px-3 py-3 text-16 text-parchment focus-visible:border-parchment"
        />
        {error && <p className="mt-2 text-14 text-loss">{error}</p>}

        <button
          type="submit"
          disabled={busy || !value.trim()}
          className="mt-5 w-full rounded-md bg-parchment px-3 py-3 text-16 font-semibold text-vault disabled:opacity-40"
        >
          {busy ? "Checking the token" : "Connect"}
        </button>

        <p className="mt-6 text-14 text-ash">
          The token stays in this browser only, and is sent to this server alone. You can remove it from the
          device at any time with Forget token.
        </p>
      </form>
    </main>
  );
}
