"use client";

import { useState, type ReactNode } from "react";
import { api } from "@/lib/api";
import { resolveUserError, type Scope, type UserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import type { Page, StoryCard as Story } from "@/lib/types";
import { StoryCard } from "./StoryCard";
import { ErrorView, Skeleton, Spinner } from "./states";

/** Sayfalı haber listesi. `path` ilk sayfanın adresidir; sonrakiler imleçle istenir. */
export function StoryList({
  path,
  scope,
  empty,
  showChannels = false,
}: {
  path: string;
  scope: Scope;
  empty: ReactNode;
  showChannels?: boolean;
}) {
  const [first, reload] = useApi<Page<Story>>(path);
  const [more, setMore] = useState<{ path: string; items: Story[]; cursor: string | null } | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<UserError | null>(null);

  if (first.status === "loading") return <Skeleton />;
  if (first.status === "error") return <ErrorView error={resolveUserError(first.error, scope)} onRetry={reload} />;

  // Liste adresi değiştiyse (ör. sekme) eklenen sayfalar geçersizdir.
  const extra = more && more.path === path ? more : null;
  const items = [...first.data.items, ...(extra?.items ?? [])];
  const cursor = extra ? extra.cursor : first.data.next_cursor;
  if (items.length === 0) return <>{empty}</>;

  async function loadMore() {
    if (!cursor) return;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const separator = path.includes("?") ? "&" : "?";
      const page = await api<Page<Story>>(`${path}${separator}cursor=${encodeURIComponent(cursor)}`);
      setMore({ path, items: [...(extra?.items ?? []), ...page.items], cursor: page.next_cursor });
    } catch (err) {
      setMoreError(resolveUserError(err, scope));
    } finally {
      setLoadingMore(false);
    }
  }

  return (
    <div className="space-y-3">
      {items.map((story) => (
        <StoryCard key={story.id} story={story} showChannels={showChannels} />
      ))}
      {moreError && <ErrorView error={moreError} onRetry={loadMore} compact />}
      {cursor && !moreError && (
        <div className="pt-2 text-center">
          {loadingMore ? (
            <Spinner label="Yükleniyor" />
          ) : (
            <button type="button" className="btn-secondary" onClick={loadMore}>
              Daha fazla göster
            </button>
          )}
        </div>
      )}
    </div>
  );
}
