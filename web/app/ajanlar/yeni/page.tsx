"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { RequireLogin } from "@/components/RequireLogin";
import { ErrorView, FieldError, Spinner } from "@/components/states";
import { api } from "@/lib/api";
import { resolveJobFailure, resolveUserError, staticError, type Scope, type UserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import type { AccountInfo, Channel, Discovery, Job, Preview } from "@/lib/types";

const POLL_MS = 1500;
const POLL_LIMIT_MS = 90_000;
const MAX_CRITERIA = 500;

type Pending = { kind: "discover" | "preview"; jobId: number };

class SlowJob extends Error {}

async function waitForJob<R>(jobId: number, signal: AbortSignal): Promise<Job<R>> {
  const started = Date.now();
  for (;;) {
    const job = await api<Job<R>>(`/jobs/${jobId}`, { signal });
    if (job.status === "done" || job.status === "failed") return job;
    if (Date.now() - started > POLL_LIMIT_MS) throw new SlowJob();
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    if (signal.aborted) throw new DOMException("aborted", "AbortError");
  }
}

export default function NewAgentPage() {
  return <RequireLogin scope="agents">{() => <Wizard />}</RequireLogin>;
}

function Wizard() {
  const router = useRouter();
  const [account, reloadAccount] = useApi<AccountInfo>("/me/account");
  const [url, setUrl] = useState("");
  const [criteria, setCriteria] = useState("");
  const [title, setTitle] = useState("");
  const [discovery, setDiscovery] = useState<{ jobId: number; result: Discovery } | null>(null);
  const [preview, setPreview] = useState<{ jobId: number; result: Preview } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<{ step: Scope; value: UserError; pending?: Pending } | null>(null);
  const abort = useRef<AbortController | null>(null);

  useEffect(() => () => abort.current?.abort(), []);

  async function follow(pending: Pending) {
    abort.current?.abort();
    abort.current = new AbortController();
    setBusy(pending.kind === "discover" ? "Site inceleniyor" : "Son haberler tarifinize göre değerlendiriliyor");
    setError(null);
    try {
      if (pending.kind === "discover") {
        const job = await waitForJob<Discovery>(pending.jobId, abort.current.signal);
        if (job.status === "failed" || !job.result) {
          setError({ step: "discover", value: resolveJobFailure("discover", job.error) });
          return;
        }
        setDiscovery({ jobId: pending.jobId, result: job.result });
        setTitle((current) => current || job.result!.feed.title);
      } else {
        const job = await waitForJob<Preview>(pending.jobId, abort.current.signal);
        if (job.status === "failed" || !job.result) {
          setError({ step: "preview", value: resolveJobFailure("preview", job.error) });
          return;
        }
        setPreview({ jobId: pending.jobId, result: job.result });
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      const value = err instanceof SlowJob ? staticError("slow_job") : resolveUserError(err, pending.kind);
      // Yavaşlık ya da bağlantı sorununda aynı işi beklemeye devam etmek yeni hak harcamaz.
      setError({ step: pending.kind, value, pending });
    } finally {
      setBusy(null);
      reloadAccount();
    }
  }

  async function start(step: "discover" | "preview", request: () => Promise<{ job_id: number }>) {
    setError(null);
    setBusy(step === "discover" ? "Site inceleniyor" : "Önizleme hazırlanıyor");
    try {
      const { job_id } = await request();
      await follow({ kind: step, jobId: job_id });
    } catch (err) {
      setBusy(null);
      setError({ step, value: resolveUserError(err, step) });
    }
  }

  function runDiscover() {
    setDiscovery(null);
    setPreview(null);
    void start("discover", () => api("/agents/discover", { method: "POST", body: { url: url.trim() } }));
  }

  function runPreview() {
    if (!discovery) return;
    setPreview(null);
    void start("preview", () =>
      api("/agents/preview", {
        method: "POST",
        body: { discover_job_id: discovery.jobId, criteria: criteria.trim() },
      }),
    );
  }

  function submitUrl(event: FormEvent) {
    event.preventDefault();
    runDiscover();
  }

  function submitCriteria(event: FormEvent) {
    event.preventDefault();
    runPreview();
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!preview) return;
    setBusy("Ajan kaydediliyor");
    setError(null);
    try {
      const channel = await api<Channel>("/agents", {
        method: "POST",
        body: { preview_job_id: preview.jobId, title: title.trim() },
      });
      router.push(`/kanal/${channel.slug}`);
    } catch (err) {
      setError({ step: "create", value: resolveUserError(err, "create") });
      setBusy(null);
    }
  }

  const limits = account.status === "ready" ? account.data.limits : null;
  const errorFor = (step: Scope) => (error && error.step === step ? error : null);
  const retry = (step: Scope) => {
    const current = errorFor(step);
    if (!current?.value.retryable) return undefined;
    const pending = current.pending;
    if (pending) return () => void follow(pending);
    if (step === "discover") return runDiscover;
    if (step === "preview") return runPreview;
    return undefined;
  };

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold">Yeni ajan</h1>
        <p className="mt-1 text-stone-600">
          Ajan, verdiğiniz sitedeki yeni haberleri sürekli izler ve yalnızca tarifinize uyanları akışınıza getirir.
        </p>
      </div>

      <Step number={1} title="Hangi siteyi izleyelim?" done={Boolean(discovery)}>
        <form onSubmit={submitUrl} noValidate className="space-y-3">
          <div>
            <label htmlFor="url" className="label">
              Site adresi
            </label>
            <input
              id="url"
              className="field"
              inputMode="url"
              placeholder="ör. webrazzi.com ya da bir haber sitesinin kategori sayfası"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              aria-invalid={Boolean(errorFor("discover")?.value.fieldErrors.url)}
              aria-describedby={errorFor("discover")?.value.fieldErrors.url ? "url-error" : undefined}
            />
            <FieldError id="url-error" message={errorFor("discover")?.value.fieldErrors.url} />
          </div>
          {errorFor("discover") && !errorFor("discover")?.value.fieldErrors.url && (
            <ErrorView error={errorFor("discover")!.value} onRetry={retry("discover")} compact />
          )}
          <div className="flex items-center gap-3">
            <button type="submit" className="btn-primary" disabled={Boolean(busy) || !url.trim()}>
              Siteyi incele
            </button>
            {busy && !discovery && <Spinner label={busy} />}
            {limits && (
              <span className="text-xs text-stone-500">
                Bugün {limits.discover_per_day.max - limits.discover_per_day.used} deneme hakkınız kaldı
              </span>
            )}
          </div>
        </form>
        {discovery && (
          <div className="mt-4 rounded-md bg-stone-100 p-3 text-sm">
            <p className="font-medium">
              {discovery.result.feed.title} · {discovery.result.entries.length} son haber bulundu
            </p>
            <ul className="mt-2 list-disc space-y-0.5 pl-5 text-stone-700">
              {discovery.result.entries.slice(0, 5).map((entry) => (
                <li key={entry.id}>{entry.title}</li>
              ))}
            </ul>
          </div>
        )}
      </Step>

      {discovery && (
        <Step number={2} title="Hangi haberleri istiyorsunuz?" done={Boolean(preview)}>
          <form onSubmit={submitCriteria} noValidate className="space-y-3">
            <div>
              <label htmlFor="criteria" className="label">
                Kendi cümlenizle tarif edin
              </label>
              <textarea
                id="criteria"
                rows={3}
                maxLength={MAX_CRITERIA}
                className="field"
                placeholder="ör. Türk girişimlerinin aldığı yatırımlar ve satın almalar; etkinlik duyuruları hariç"
                value={criteria}
                onChange={(e) => setCriteria(e.target.value)}
                aria-invalid={Boolean(errorFor("preview")?.value.fieldErrors.criteria)}
                aria-describedby="criteria-help"
              />
              <p id="criteria-help" className="mt-1 text-xs text-stone-500">
                {criteria.length} / {MAX_CRITERIA} karakter. İstemediklerinizi de yazabilirsiniz.
              </p>
              <FieldError id="criteria-error" message={errorFor("preview")?.value.fieldErrors.criteria} />
            </div>
            {errorFor("preview") && !errorFor("preview")?.value.fieldErrors.criteria && (
              <ErrorView error={errorFor("preview")!.value} onRetry={retry("preview")} compact />
            )}
            <div className="flex items-center gap-3">
              <button type="submit" className="btn-primary" disabled={Boolean(busy) || criteria.trim().length < 8}>
                {preview ? "Yeniden önizle" : "Önizle"}
              </button>
              {busy && discovery && !preview && <Spinner label={busy} />}
              {limits && (
                <span className="text-xs text-stone-500">
                  Bugün {limits.preview_per_day.max - limits.preview_per_day.used} önizleme hakkınız kaldı
                </span>
              )}
            </div>
          </form>
        </Step>
      )}

      {preview && (
        <Step number={3} title="Sonucu kontrol edip kaydedin" done={false}>
          <p className="text-sm text-stone-700">
            Son {preview.result.entries.length} haberden <strong>{preview.result.matched}</strong> tanesi tarifinize
            uyuyor. Sonuç beklediğiniz gibi değilse tarifi değiştirip yeniden önizleyin.
          </p>
          <ul className="mt-3 divide-y divide-stone-200 rounded-lg border border-stone-200 bg-white text-sm">
            {preview.result.entries.map((entry) => (
              <li key={entry.id} className="flex gap-3 p-3">
                <span
                  aria-hidden="true"
                  className={`mt-0.5 font-bold ${entry.match ? "text-green-700" : "text-stone-400"}`}
                >
                  {entry.match ? "✓" : "–"}
                </span>
                <span className={entry.match ? "text-stone-900" : "text-stone-500"}>
                  <span className="sr-only">{entry.match ? "Gelirdi: " : "Gelmezdi: "}</span>
                  {entry.title}
                </span>
              </li>
            ))}
          </ul>
          <form onSubmit={save} noValidate className="mt-5 space-y-3">
            <div>
              <label htmlFor="title" className="label">
                Ajanın adı
              </label>
              <input
                id="title"
                className="field"
                maxLength={80}
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                aria-invalid={Boolean(errorFor("create")?.value.fieldErrors.title)}
                aria-describedby={errorFor("create")?.value.fieldErrors.title ? "title-error" : undefined}
              />
              <FieldError id="title-error" message={errorFor("create")?.value.fieldErrors.title} />
            </div>
            {errorFor("create") && !errorFor("create")?.value.fieldErrors.title && (
              <ErrorView error={errorFor("create")!.value} compact />
            )}
            <div className="flex items-center gap-3">
              <button type="submit" className="btn-primary" disabled={Boolean(busy) || !title.trim()}>
                Ajanı kaydet
              </button>
              {busy === "Ajan kaydediliyor" && <Spinner label={busy} />}
            </div>
          </form>
        </Step>
      )}
    </div>
  );
}

function Step({
  number,
  title,
  done,
  children,
}: {
  number: number;
  title: string;
  done: boolean;
  children: ReactNode;
}) {
  return (
    <section aria-labelledby={`step-${number}`} className="rounded-lg border border-stone-200 bg-white p-5">
      <h2 id={`step-${number}`} className="mb-3 flex items-center gap-2 font-semibold">
        <span
          aria-hidden="true"
          className={`flex h-6 w-6 items-center justify-center rounded-full text-xs ${
            done ? "bg-green-600 text-white" : "bg-stone-900 text-white"
          }`}
        >
          {done ? "✓" : number}
        </span>
        {title}
      </h2>
      {children}
    </section>
  );
}
