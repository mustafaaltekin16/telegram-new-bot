"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { StoryList } from "@/components/StoryList";
import { SubscribeButton } from "@/components/SubscribeButton";
import { Empty, ErrorView, Skeleton } from "@/components/states";
import { resolveUserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import { timeAgo } from "@/lib/format";
import type { Channel } from "@/lib/types";

export default function ChannelPage() {
  const { slug } = useParams<{ slug: string }>();
  const [channel, reload] = useApi<Channel>(`/channels/${encodeURIComponent(slug)}`);

  if (channel.status === "loading") return <Skeleton rows={2} />;
  if (channel.status === "error") return <ErrorView error={resolveUserError(channel.error, "channel")} onRetry={reload} />;
  const c = channel.data;

  return (
    <div className="space-y-8">
      <header className="space-y-3">
        <p className="text-sm text-stone-500">{c.kind === "agent" ? "Kişisel ajan" : "Kanal"}</p>
        <h1 className="text-2xl font-bold">{c.title}</h1>
        {c.description && <p className="text-stone-700">{c.description}</p>}
        {c.criteria && (
          <p className="rounded-md bg-stone-100 p-3 text-sm text-stone-700">
            <span className="font-medium">Neleri getirir: </span>
            {c.criteria}
          </p>
        )}
        {c.sources && c.sources.length > 0 && (
          <p className="text-sm text-stone-600">
            <span className="font-medium">Kaynaklar: </span>
            {c.sources.map((source) => source.name).join(", ")}
          </p>
        )}
        <p className="text-xs text-stone-500">
          Son 7 günde {c.stories_week} haber · {c.subscribers} takipçi
          {c.last_matched_at && <> · son değerlendirme {timeAgo(c.last_matched_at)}</>}
          {c.status === "paused" && <> · duraklatıldı</>}
        </p>
        <div className="flex flex-wrap items-start gap-3">
          <SubscribeButton slug={c.slug} subscribed={c.subscribed} />
          {c.owned && (
            <Link href={`/ajanlar/${c.slug}`} className="btn-secondary">
              Ajan ayarları
            </Link>
          )}
        </div>
      </header>

      <section aria-label="Haberler">
        <StoryList
          path={`/channels/${encodeURIComponent(c.slug)}/stories`}
          scope="channel"
          empty={
            <Empty title="Bu kanalda henüz haber yok">
              {c.kind === "agent"
                ? "Ajanınız siteyi düzenli olarak izliyor; tarifinize uyan ilk haber geldiğinde burada görünecek."
                : "Yeni haberler değerlendirildikçe burada görünecek."}
            </Empty>
          }
        />
      </section>
    </div>
  );
}
