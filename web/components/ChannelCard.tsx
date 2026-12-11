import Link from "next/link";
import type { Channel } from "@/lib/types";

export function ChannelCard({ channel }: { channel: Channel }) {
  return (
    <Link
      href={`/kanal/${channel.slug}`}
      className="block rounded-lg border border-stone-200 bg-white p-4 transition hover:border-accent"
    >
      <p className="flex items-center justify-between gap-2 font-semibold">
        {channel.title}
        {channel.subscribed && (
          <span className="rounded-full bg-accent-soft px-2 py-0.5 text-xs font-medium text-accent">Takipte</span>
        )}
      </p>
      {channel.description && <p className="mt-1 line-clamp-2 text-sm text-stone-600">{channel.description}</p>}
      <p className="mt-2 text-xs text-stone-500">
        Son 7 günde {channel.stories_week} haber · {channel.subscribers} takipçi
      </p>
    </Link>
  );
}
