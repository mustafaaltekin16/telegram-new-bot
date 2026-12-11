"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { ErrorView, Skeleton } from "@/components/states";
import { ApiFailure } from "@/lib/api";
import { resolveUserError } from "@/lib/errors";
import { dateTime, hostOf, timeAgo } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { StoryDetail } from "@/lib/types";

export default function StoryPage() {
  const { id } = useParams<{ id: string }>();
  const valid = /^\d+$/.test(id);
  const [story, reload] = useApi<StoryDetail>(valid ? `/stories/${id}` : null);

  if (!valid) return <ErrorView error={resolveUserError(new ApiFailure("http", 404), "story")} />;
  if (story.status === "loading") return <Skeleton rows={2} />;
  if (story.status === "error") return <ErrorView error={resolveUserError(story.error, "story")} onRetry={reload} />;
  const s = story.data;

  return (
    <article className="space-y-6">
      <header className="space-y-2">
        <div className="flex flex-wrap gap-2">
          {s.channels.map((channel) => (
            <Link
              key={channel.slug}
              href={`/kanal/${channel.slug}`}
              className="rounded-full bg-stone-200 px-2.5 py-0.5 text-xs text-stone-700 hover:bg-stone-300"
            >
              {channel.title}
            </Link>
          ))}
        </div>
        <h1 className="text-2xl font-bold leading-tight">{s.title}</h1>
        {s.translated && s.original_title !== s.title && (
          <p className="text-sm text-stone-500">Özgün başlık: {s.original_title}</p>
        )}
        <p className="text-sm text-stone-500">{dateTime(s.published_at)}</p>
      </header>

      {s.summary && <p className="text-lg text-stone-800">{s.summary}</p>}
      {s.details.length > 0 && (
        <ul className="list-disc space-y-1 pl-5 text-stone-800">
          {s.details.map((detail) => (
            <li key={detail}>{detail}</li>
          ))}
        </ul>
      )}
      {s.why && (
        <p className="rounded-md border-l-4 border-accent bg-accent-soft/50 p-3 text-stone-800">
          <span className="font-semibold">Neden önemli: </span>
          {s.why}
        </p>
      )}
      {s.translated && (
        <p className="text-xs text-stone-500">
          Bu özet yapay zekayla Türkçeleştirildi. Ayrıntılar ve kesin bilgi için haberin aslını okuyun.
        </p>
      )}

      {s.source.url && (
        <a href={s.source.url} target="_blank" rel="noopener noreferrer" className="btn-primary">
          Haberin aslını oku ({s.source.name})
        </a>
      )}

      <section aria-labelledby="kaynaklar" className="space-y-2">
        <h2 id="kaynaklar" className="text-lg font-semibold">
          Bu haberi verenler
        </h2>
        <ul className="divide-y divide-stone-200 rounded-lg border border-stone-200 bg-white">
          {s.sources.map((source) => (
            <li key={source.url} className="p-3">
              <a href={source.url} target="_blank" rel="noopener noreferrer" className="font-medium hover:underline">
                {source.title}
              </a>
              <p className="mt-0.5 text-xs text-stone-500">
                {source.name} · {hostOf(source.url)}
                {source.published_at && <> · {timeAgo(source.published_at)}</>}
                {!source.trusted && <> · kullanıcı ekledi</>}
              </p>
            </li>
          ))}
        </ul>
      </section>
    </article>
  );
}
