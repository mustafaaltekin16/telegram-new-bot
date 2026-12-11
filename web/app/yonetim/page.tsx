"use client";

// Yönetim paneli: kullanıcısı yöneticidir; kaynak hata metni gibi teknik ayrıntılar burada bilerek gösterilir
// (kullanıcı arayüzü standardının "geliştiriciye yönelik yüzey" istisnası).

import Link from "next/link";
import { useState } from "react";
import { RequireLogin } from "@/components/RequireLogin";
import { ErrorView, Skeleton } from "@/components/states";
import { api } from "@/lib/api";
import { resolveUserError, type UserError } from "@/lib/errors";
import { dateTime, timeAgo } from "@/lib/format";
import { useApi } from "@/lib/hooks";

type Overview = {
  last_tick_at: string | null;
  llm_usage: { provider: string; purpose: string; requests: number; rate_limited: number }[];
  decisions_today: Record<string, number>;
  counts: Record<string, number>;
  alerts: { id: number; key: string; message: string; created_at: string }[];
};

type Source = {
  id: string;
  name: string;
  url: string;
  kind: string;
  enabled: boolean;
  origin: "admin" | "user";
  channels: number;
  last_ok_at: string | null;
  last_error: string | null;
  failures: number;
};

type AdminChannel = {
  slug: string;
  title: string;
  template: boolean;
  visibility: "public" | "private";
  status: "active" | "paused";
  subscribers: number;
  matched: number;
  last_matched_at: string | null;
};

type AdminUser = {
  id: number;
  email: string;
  name: string;
  role: string;
  created_at: string;
  subscriptions: number;
  agents: number;
};

const TABS = [
  { key: "genel", label: "Genel" },
  { key: "kaynaklar", label: "Kaynaklar" },
  { key: "kanallar", label: "Kanallar" },
  { key: "kullanicilar", label: "Kullanıcılar" },
] as const;

type Tab = (typeof TABS)[number]["key"];

const COUNT_LABELS: Record<string, string> = {
  users: "Kullanıcı",
  templates: "Şablon",
  agents: "Ajan",
  subscriptions: "Abonelik",
  stories: "Hikâye",
  matched: "Eşleşme",
  queued_jobs: "Bekleyen iş",
};

const DECISION_LABELS: Record<string, string> = {
  llm: "Yapay zeka",
  rule: "Kural (yedek)",
  gate: "Kelime kapısı",
  error: "Hata",
};

export default function AdminPage() {
  const [tab, setTab] = useState<Tab>("genel");
  return (
    <RequireLogin scope="admin" adminOnly>
      {() => (
        <div className="space-y-6">
          <h1 className="text-2xl font-bold">Yönetim</h1>
          <div role="tablist" className="flex gap-1 border-b border-stone-200 text-sm">
            {TABS.map((t) => (
              <button
                key={t.key}
                type="button"
                role="tab"
                aria-selected={tab === t.key}
                onClick={() => setTab(t.key)}
                className={`-mb-px border-b-2 px-3 py-2 ${
                  tab === t.key ? "border-accent font-semibold text-accent" : "border-transparent text-stone-600"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>
          {tab === "genel" && <OverviewTab />}
          {tab === "kaynaklar" && <SourcesTab />}
          {tab === "kanallar" && <ChannelsTab />}
          {tab === "kullanicilar" && <UsersTab />}
        </div>
      )}
    </RequireLogin>
  );
}

function OverviewTab() {
  const [data, reload] = useApi<Overview>("/admin/overview");
  if (data.status === "loading") return <Skeleton rows={3} />;
  if (data.status === "error") return <ErrorView error={resolveUserError(data.error, "admin")} onRetry={reload} />;
  const o = data.data;
  const stale = !o.last_tick_at || Date.now() - new Date(o.last_tick_at).getTime() > 10 * 60_000;
  return (
    <div className="space-y-6">
      <p className={`text-sm ${stale ? "font-medium text-red-700" : "text-stone-600"}`}>
        {stale && <span aria-hidden="true">⚠ </span>}
        Worker son döngü: {o.last_tick_at ? `${timeAgo(o.last_tick_at)} (${dateTime(o.last_tick_at)})` : "hiç çalışmadı"}
        {stale && " — `haber work` çalışıyor mu?"}
      </p>
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        {Object.entries(o.counts).map(([key, value]) => (
          <div key={key} className="rounded-lg border border-stone-200 bg-white p-3">
            <dt className="text-xs text-stone-500">{COUNT_LABELS[key] ?? key}</dt>
            <dd className="text-xl font-semibold tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      <section>
        <h2 className="mb-2 font-semibold">Bugünkü yapay zeka kullanımı</h2>
        {o.llm_usage.length === 0 ? (
          <p className="text-sm text-stone-600">Bugün henüz istek yapılmadı.</p>
        ) : (
          <table className="w-full rounded-lg border border-stone-200 bg-white text-sm">
            <thead className="bg-stone-100 text-left text-xs text-stone-600">
              <tr>
                <th className="p-2">Sağlayıcı</th>
                <th className="p-2">Amaç</th>
                <th className="p-2 text-right">İstek</th>
                <th className="p-2 text-right">Sınır aşımı</th>
              </tr>
            </thead>
            <tbody>
              {o.llm_usage.map((row) => (
                <tr key={`${row.provider}-${row.purpose}`} className="border-t border-stone-200">
                  <td className="p-2">{row.provider}</td>
                  <td className="p-2">{row.purpose}</td>
                  <td className="p-2 text-right tabular-nums">{row.requests}</td>
                  <td className="p-2 text-right tabular-nums">{row.rate_limited}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <section>
        <h2 className="mb-2 font-semibold">Bugünkü eşleştirme kararları</h2>
        <p className="text-sm text-stone-700">
          {Object.keys(o.decisions_today).length === 0
            ? "Bugün henüz karar verilmedi."
            : Object.entries(o.decisions_today)
                .map(([key, value]) => `${DECISION_LABELS[key] ?? key}: ${value}`)
                .join(" · ")}
        </p>
      </section>
      {o.alerts.length > 0 && (
        <section>
          <h2 className="mb-2 font-semibold">Açık uyarılar</h2>
          <ul className="space-y-2 text-sm">
            {o.alerts.map((alert) => (
              <li key={alert.id} className="rounded-md border border-amber-300 bg-amber-50 p-2">
                {alert.message} <span className="text-xs text-stone-500">({timeAgo(alert.created_at)})</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

function SourcesTab() {
  const [data, reload, replace] = useApi<{ items: Source[] }>("/admin/sources");
  const [error, setError] = useState<UserError | null>(null);
  if (data.status === "loading") return <Skeleton rows={4} />;
  if (data.status === "error") return <ErrorView error={resolveUserError(data.error, "admin")} onRetry={reload} />;
  const items = data.data.items;

  async function toggle(source: Source) {
    setError(null);
    try {
      const result = await api<{ enabled: boolean }>(`/admin/sources/${encodeURIComponent(source.id)}`, {
        method: "PATCH",
        body: { enabled: !source.enabled },
      });
      replace({ items: items.map((s) => (s.id === source.id ? { ...s, enabled: result.enabled } : s)) });
    } catch (err) {
      setError(resolveUserError(err, "admin"));
    }
  }

  return (
    <div className="space-y-3">
      {error && <ErrorView error={error} compact />}
      <ul className="divide-y divide-stone-200 rounded-lg border border-stone-200 bg-white text-sm">
        {items.map((source) => (
          <li key={source.id} className="flex flex-wrap items-start gap-3 p-3">
            <div className="min-w-0 flex-1">
              <p className="font-medium">
                {source.name}
                {source.origin === "user" && <span className="ml-2 text-xs text-stone-500">kullanıcı ekledi</span>}
              </p>
              <p className="truncate text-xs text-stone-500">{source.url}</p>
              <p className="text-xs text-stone-500">
                {source.channels} kanal · son başarılı çekim {source.last_ok_at ? timeAgo(source.last_ok_at) : "yok"}
              </p>
              {source.failures > 0 && (
                <p className="mt-1 text-xs text-red-700">
                  <span aria-hidden="true">⚠ </span>
                  Art arda {source.failures} başarısız çekim{source.last_error ? `: ${source.last_error}` : ""}
                </p>
              )}
            </div>
            <button type="button" className="btn-secondary" onClick={() => toggle(source)}>
              {source.enabled ? "Kapat" : "Aç"}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function ChannelsTab() {
  const [data, reload, replace] = useApi<{ items: AdminChannel[] }>("/admin/channels");
  const [error, setError] = useState<UserError | null>(null);
  if (data.status === "loading") return <Skeleton rows={4} />;
  if (data.status === "error") return <ErrorView error={resolveUserError(data.error, "admin")} onRetry={reload} />;
  const items = data.data.items;

  async function patch(channel: AdminChannel, body: Partial<Pick<AdminChannel, "status" | "visibility">>) {
    setError(null);
    try {
      await api(`/admin/channels/${encodeURIComponent(channel.slug)}`, { method: "PATCH", body });
      replace({ items: items.map((c) => (c.slug === channel.slug ? { ...c, ...body } : c)) });
    } catch (err) {
      setError(resolveUserError(err, "admin"));
    }
  }

  return (
    <div className="space-y-3">
      {error && <ErrorView error={error} compact />}
      <p className="text-xs text-stone-500">
        Şablonlar <code>config/web/channels.yaml</code> dosyasından <code>haber seed</code> ile yüklenir.
      </p>
      <ul className="divide-y divide-stone-200 rounded-lg border border-stone-200 bg-white text-sm">
        {items.map((channel) => (
          <li key={channel.slug} className="flex flex-wrap items-center gap-3 p-3">
            <div className="min-w-0 flex-1">
              <Link href={`/kanal/${channel.slug}`} className="font-medium hover:underline">
                {channel.title}
              </Link>
              <p className="text-xs text-stone-500">
                {channel.template ? "Şablon" : "Kişisel ajan"} · {channel.subscribers} takipçi · {channel.matched}{" "}
                eşleşme
                {channel.last_matched_at && <> · son değerlendirme {timeAgo(channel.last_matched_at)}</>}
              </p>
            </div>
            <button
              type="button"
              className="btn-secondary"
              onClick={() => patch(channel, { status: channel.status === "active" ? "paused" : "active" })}
            >
              {channel.status === "active" ? "Duraklat" : "Başlat"}
            </button>
            {channel.template && (
              <button
                type="button"
                className="btn-secondary"
                onClick={() => patch(channel, { visibility: channel.visibility === "public" ? "private" : "public" })}
              >
                {channel.visibility === "public" ? "Gizle" : "Yayınla"}
              </button>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function UsersTab() {
  const [data, reload] = useApi<{ items: AdminUser[] }>("/admin/users");
  if (data.status === "loading") return <Skeleton rows={4} />;
  if (data.status === "error") return <ErrorView error={resolveUserError(data.error, "admin")} onRetry={reload} />;
  if (data.data.items.length === 0) return <p className="text-sm text-stone-600">Henüz kullanıcı yok.</p>;
  return (
    <table className="w-full rounded-lg border border-stone-200 bg-white text-sm">
      <thead className="bg-stone-100 text-left text-xs text-stone-600">
        <tr>
          <th className="p-2">Kullanıcı</th>
          <th className="p-2 text-right">Abonelik</th>
          <th className="p-2 text-right">Ajan</th>
          <th className="p-2">Katılım</th>
        </tr>
      </thead>
      <tbody>
        {data.data.items.map((user) => (
          <tr key={user.id} className="border-t border-stone-200">
            <td className="p-2">
              {user.name || user.email}
              <span className="block text-xs text-stone-500">
                {user.email}
                {user.role === "admin" && " · yönetici"}
              </span>
            </td>
            <td className="p-2 text-right tabular-nums">{user.subscriptions}</td>
            <td className="p-2 text-right tabular-nums">{user.agents}</td>
            <td className="p-2">{dateTime(user.created_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
