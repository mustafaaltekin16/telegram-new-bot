import Link from "next/link";
import { timeAgo } from "@/lib/format";
import type { StoryCard as Story } from "@/lib/types";

export function StoryCard({ story, showChannels = false }: { story: Story; showChannels?: boolean }) {
  return (
    <article className="rounded-lg border border-stone-200 bg-white p-4 transition hover:border-stone-300">
      <h3 className="font-semibold leading-snug">
        <Link href={`/haber/${story.id}`} className="hover:underline">
          {story.title}
        </Link>
      </h3>
      {story.summary && <p className="mt-1.5 line-clamp-3 text-sm text-stone-700">{story.summary}</p>}
      <p className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-stone-500">
        <span>{story.source.name}</span>
        {story.source_count > 1 && <span>· {story.source_count} kaynak</span>}
        <span>· {timeAgo(story.published_at)}</span>
        {story.translated && <span>· Türkçeleştirildi</span>}
        {showChannels &&
          story.channels?.map((channel) => (
            <Link
              key={channel.slug}
              href={`/kanal/${channel.slug}`}
              className="rounded-full bg-stone-100 px-2 py-0.5 text-stone-700 hover:bg-stone-200"
            >
              {channel.title}
            </Link>
          ))}
      </p>
    </article>
  );
}
