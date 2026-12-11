"use client";

import Link from "next/link";
import { ChannelCard } from "@/components/ChannelCard";
import { StoryCard } from "@/components/StoryCard";
import { Empty, ErrorView, Skeleton } from "@/components/states";
import { resolveUserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import type { Channel, StoryCard as Story } from "@/lib/types";

export default function DiscoverPage() {
  const [channels, reloadChannels] = useApi<{ items: Channel[] }>("/channels");
  const [highlights, reloadHighlights] = useApi<{ items: Story[] }>("/highlights");

  return (
    <div className="space-y-10">
      <section>
        <h1 className="text-3xl font-bold tracking-tight">İşiniz için önemli haberler, tek yerde</h1>
        <p className="mt-2 max-w-2xl text-stone-600">
          Hazır kanallardan birini takip edin ya da izlemek istediğiniz siteyi ve aradığınız haberleri kendi
          cümlenizle tarif edip bir ajan kurun. Ajan yalnızca tarifinize uyan haberleri getirir.
        </p>
        <Link href="/ajanlar/yeni" className="btn-primary mt-4">
          Ajan kur
        </Link>
      </section>

      <section aria-labelledby="kanallar">
        <h2 id="kanallar" className="mb-3 text-xl font-semibold">
          Kanallar
        </h2>
        {channels.status === "loading" && <Skeleton rows={3} />}
        {channels.status === "error" && (
          <ErrorView error={resolveUserError(channels.error)} onRetry={reloadChannels} />
        )}
        {channels.status === "ready" &&
          (channels.data.items.length === 0 ? (
            <Empty title="Henüz kanal yok">Yönetici kanalları hazırladığında burada görünecek.</Empty>
          ) : (
            <div className="grid gap-3 sm:grid-cols-2">
              {channels.data.items.map((channel) => (
                <ChannelCard key={channel.slug} channel={channel} />
              ))}
            </div>
          ))}
      </section>

      <section aria-labelledby="one-cikanlar">
        <h2 id="one-cikanlar" className="mb-3 text-xl font-semibold">
          Son 24 saatte öne çıkanlar
        </h2>
        {highlights.status === "loading" && <Skeleton />}
        {highlights.status === "error" && (
          <ErrorView error={resolveUserError(highlights.error)} onRetry={reloadHighlights} />
        )}
        {highlights.status === "ready" &&
          (highlights.data.items.length === 0 ? (
            <Empty title="Bugün henüz öne çıkan haber yok">
              Kanallar yeni haberleri değerlendirdikçe burası dolacak.
            </Empty>
          ) : (
            <div className="space-y-3">
              {highlights.data.items.map((story) => (
                <StoryCard key={story.id} story={story} />
              ))}
            </div>
          ))}
      </section>
    </div>
  );
}
