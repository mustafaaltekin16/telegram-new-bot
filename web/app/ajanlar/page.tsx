"use client";

import Link from "next/link";
import { RequireLogin } from "@/components/RequireLogin";
import { Empty, ErrorView, Skeleton } from "@/components/states";
import { resolveUserError } from "@/lib/errors";
import { timeAgo } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { AccountInfo, Channel } from "@/lib/types";

export default function AgentsPage() {
  return <RequireLogin scope="agents">{() => <Agents />}</RequireLogin>;
}

function Agents() {
  const [agents, reload] = useApi<{ items: Channel[] }>("/agents");
  const [account] = useApi<AccountInfo>("/me/account");
  const limit = account.status === "ready" ? account.data.limits.agents : null;
  const full = limit !== null && limit.used >= limit.max;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Ajanlarım</h1>
          {limit && (
            <p className="text-sm text-stone-600">
              {limit.used} / {limit.max} ajan kullanılıyor
            </p>
          )}
        </div>
        {full ? (
          <p className="max-w-xs text-sm text-stone-600">
            Ajan sınırına ulaştınız. Yeni ajan için kullanmadığınız birini silin.
          </p>
        ) : (
          <Link href="/ajanlar/yeni" className="btn-primary">
            Yeni ajan
          </Link>
        )}
      </div>

      {agents.status === "loading" && <Skeleton rows={2} />}
      {agents.status === "error" && <ErrorView error={resolveUserError(agents.error, "agents")} onRetry={reload} />}
      {agents.status === "ready" &&
        (agents.data.items.length === 0 ? (
          <Empty
            title="Henüz ajanınız yok"
            action={
              <Link href="/ajanlar/yeni" className="btn-primary">
                İlk ajanını kur
              </Link>
            }
          >
            Bir sitenin adresini verin ve hangi haberleri istediğinizi yazın; ajan o sitede yalnızca bunları izler.
          </Empty>
        ) : (
          <ul className="space-y-3">
            {agents.data.items.map((agent) => (
              <li key={agent.slug} className="rounded-lg border border-stone-200 bg-white p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <Link href={`/kanal/${agent.slug}`} className="font-semibold hover:underline">
                      {agent.title}
                    </Link>
                    <p className="text-xs text-stone-500">{agent.description}</p>
                  </div>
                  <span
                    className={`rounded-full px-2 py-0.5 text-xs ${
                      agent.status === "active" ? "bg-green-100 text-green-800" : "bg-stone-200 text-stone-700"
                    }`}
                  >
                    {agent.status === "active" ? "Çalışıyor" : "Duraklatıldı"}
                  </span>
                </div>
                {agent.criteria && <p className="mt-2 text-sm text-stone-700">{agent.criteria}</p>}
                <p className="mt-2 flex flex-wrap gap-x-3 text-xs text-stone-500">
                  <span>Son 7 günde {agent.stories_week} haber</span>
                  {agent.last_matched_at && <span>Son değerlendirme {timeAgo(agent.last_matched_at)}</span>}
                  <Link href={`/ajanlar/${agent.slug}`} className="text-accent hover:underline">
                    Ayarlar
                  </Link>
                </p>
              </li>
            ))}
          </ul>
        ))}
    </div>
  );
}
