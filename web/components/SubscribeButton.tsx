"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";
import { api } from "@/lib/api";
import { resolveUserError, type UserError } from "@/lib/errors";
import { useSession } from "@/lib/session";
import { ErrorView } from "./states";

export function SubscribeButton({ slug, subscribed }: { slug: string; subscribed: boolean }) {
  const { user } = useSession();
  const pathname = usePathname();
  const [on, setOn] = useState(subscribed);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UserError | null>(null);

  if (user === null) {
    return (
      <Link href={`/giris?next=${encodeURIComponent(pathname)}`} className="btn-primary">
        Takip etmek için giriş yap
      </Link>
    );
  }

  async function toggle() {
    setBusy(true);
    setError(null);
    try {
      const result = await api<{ subscribed: boolean }>(`/channels/${slug}/subscription`, {
        method: on ? "DELETE" : "PUT",
      });
      setOn(result.subscribed);
    } catch (err) {
      setError(resolveUserError(err, "subscribe"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-2">
      <button
        type="button"
        onClick={toggle}
        disabled={busy || user === undefined}
        aria-pressed={on}
        className={on ? "btn-secondary" : "btn-primary"}
      >
        {on ? "Takibi bırak" : "Takip et"}
      </button>
      {error && <ErrorView error={error} onRetry={toggle} compact />}
    </div>
  );
}
