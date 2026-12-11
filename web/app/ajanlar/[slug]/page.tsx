"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";
import { RequireLogin } from "@/components/RequireLogin";
import { ErrorView, FieldError, Skeleton } from "@/components/states";
import { api, ApiFailure } from "@/lib/api";
import { resolveUserError, type UserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import type { Channel } from "@/lib/types";

export default function AgentSettingsPage() {
  return <RequireLogin scope="agent">{() => <Settings />}</RequireLogin>;
}

function Settings() {
  const { slug } = useParams<{ slug: string }>();
  const router = useRouter();
  const [agent, reload, replace] = useApi<Channel>(`/channels/${encodeURIComponent(slug)}`);
  const [title, setTitle] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UserError | null>(null);
  const [confirming, setConfirming] = useState(false);

  if (agent.status === "loading") return <Skeleton rows={2} />;
  if (agent.status === "error") return <ErrorView error={resolveUserError(agent.error, "agent")} onRetry={reload} />;
  const a = agent.data;
  if (!a.owned) return <ErrorView error={resolveUserError(new ApiFailure("http", 404), "agent")} />;

  async function update(body: { title?: string; status?: "active" | "paused" }) {
    setBusy(true);
    setError(null);
    try {
      const updated = await api<Channel>(`/agents/${encodeURIComponent(a.slug)}`, { method: "PATCH", body });
      replace({ ...a, ...updated });
      setTitle(null);
    } catch (err) {
      setError(resolveUserError(err, "update"));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setBusy(true);
    setError(null);
    try {
      await api(`/agents/${encodeURIComponent(a.slug)}`, { method: "DELETE" });
      router.push("/ajanlar");
    } catch (err) {
      setError(resolveUserError(err, "update"));
      setBusy(false);
    }
  }

  function rename(event: FormEvent) {
    event.preventDefault();
    if (title !== null && title.trim()) void update({ title: title.trim() });
  }

  const titleError = error?.fieldErrors.title;
  return (
    <div className="space-y-8">
      <div>
        <Link href={`/kanal/${a.slug}`} className="text-sm text-accent hover:underline">
          ← Ajanın haberleri
        </Link>
        <h1 className="mt-2 text-2xl font-bold">Ajan ayarları</h1>
      </div>

      {error && !titleError && <ErrorView error={error} compact />}

      <section className="space-y-3 rounded-lg border border-stone-200 bg-white p-5">
        <form onSubmit={rename} noValidate className="space-y-3">
          <div>
            <label htmlFor="title" className="label">
              Ad
            </label>
            <input
              id="title"
              className="field"
              maxLength={80}
              value={title ?? a.title}
              onChange={(e) => setTitle(e.target.value)}
              aria-invalid={Boolean(titleError)}
              aria-describedby={titleError ? "title-error" : undefined}
            />
            <FieldError id="title-error" message={titleError} />
          </div>
          <button type="submit" className="btn-secondary" disabled={busy || title === null || !title.trim()}>
            Adı kaydet
          </button>
        </form>
        {a.criteria && (
          <p className="text-sm text-stone-700">
            <span className="font-medium">Tarif: </span>
            {a.criteria}
          </p>
        )}
        <p className="text-xs text-stone-500">
          Tarifi değiştirmek için yeni bir ajan kurup bunu silebilirsiniz; ayrı bir önizleme gerektirir.
        </p>
      </section>

      <section className="space-y-3 rounded-lg border border-stone-200 bg-white p-5">
        <h2 className="font-semibold">Durum</h2>
        <p className="text-sm text-stone-700">
          {a.status === "active"
            ? "Ajan çalışıyor; site düzenli olarak izleniyor."
            : "Ajan duraklatıldı; yeni haberler değerlendirilmiyor."}
        </p>
        <button
          type="button"
          className="btn-secondary"
          disabled={busy}
          onClick={() => update({ status: a.status === "active" ? "paused" : "active" })}
        >
          {a.status === "active" ? "Duraklat" : "Yeniden başlat"}
        </button>
      </section>

      <section className="space-y-3 rounded-lg border border-red-200 bg-white p-5">
        <h2 className="font-semibold">Ajanı sil</h2>
        <p className="text-sm text-stone-700">Ajan ve getirdiği haberlerin listesi silinir. Bu geri alınamaz.</p>
        {confirming ? (
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn-danger" disabled={busy} onClick={remove}>
              Evet, sil
            </button>
            <button type="button" className="btn-secondary" onClick={() => setConfirming(false)}>
              Vazgeç
            </button>
          </div>
        ) : (
          <button type="button" className="btn-danger" onClick={() => setConfirming(true)}>
            Ajanı sil
          </button>
        )}
      </section>
    </div>
  );
}
