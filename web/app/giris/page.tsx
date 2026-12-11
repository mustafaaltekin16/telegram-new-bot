"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState, type FormEvent } from "react";
import { ErrorView, FieldError, Skeleton } from "@/components/states";
import { api } from "@/lib/api";
import { resolveUserError, staticError, type StaticErrorKey, type UserError } from "@/lib/errors";
import { useApi } from "@/lib/hooks";
import { useSession } from "@/lib/session";

// Google dönüşünde API'nin eklediği ?hata= değerleri.
const RETURN_ERRORS: Record<string, StaticErrorKey> = { oturum: "login_expired", google: "login_google" };

function safeNext(value: string | null): string {
  return value && value.startsWith("/") && !value.startsWith("//") ? value : "/akis";
}

export default function LoginPage() {
  return (
    <Suspense fallback={<Skeleton rows={1} />}>
      <Login />
    </Suspense>
  );
}

function Login() {
  const params = useSearchParams();
  const next = safeNext(params.get("next"));
  const returned = RETURN_ERRORS[params.get("hata") ?? ""];
  const [config, reload] = useApi<{ google: boolean; dev: boolean }>("/auth/config");

  return (
    <div className="mx-auto max-w-md space-y-6">
      <div>
        <h1 className="text-2xl font-bold">Giriş yap</h1>
        <p className="mt-1 text-stone-600">Kanal takip etmek ve ajan kurmak için giriş yapın. Okumak için gerekmez.</p>
      </div>
      {returned && <ErrorView error={staticError(returned)} compact />}
      {config.status === "loading" && <Skeleton rows={1} />}
      {config.status === "error" && <ErrorView error={resolveUserError(config.error, "login")} onRetry={reload} />}
      {config.status === "ready" && (
        <div className="space-y-6">
          {config.data.google && (
            <a href={`/api/v1/auth/google/start?next=${encodeURIComponent(next)}`} className="btn-primary w-full">
              Google ile giriş yap
            </a>
          )}
          {config.data.dev && <DevLogin next={next} />}
          {!config.data.google && !config.data.dev && (
            <ErrorView error={staticError("login_disabled")} />
          )}
        </div>
      )}
    </div>
  );
}

function DevLogin({ next }: { next: string }) {
  const router = useRouter();
  const { refresh } = useSession();
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<UserError | null>(null);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api("/auth/dev-login", { method: "POST", body: { email: email.trim() } });
      await refresh();
      router.push(next);
    } catch (err) {
      setError(resolveUserError(err, "login"));
    } finally {
      setBusy(false);
    }
  }

  const fieldError = error?.fieldErrors.email;
  return (
    <form onSubmit={submit} noValidate className="space-y-3 rounded-lg border border-dashed border-stone-300 bg-white p-4">
      <p className="text-sm text-stone-600">
        <span className="font-medium text-stone-800">Yerel geliştirme girişi.</span> Yalnızca bu bilgisayarda çalışır.
      </p>
      {error && !fieldError && <ErrorView error={error} compact />}
      <div>
        <label htmlFor="email" className="label">
          E-posta
        </label>
        <input
          id="email"
          type="email"
          autoComplete="email"
          className="field"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          aria-invalid={Boolean(fieldError)}
          aria-describedby={fieldError ? "email-error" : undefined}
        />
        <FieldError id="email-error" message={fieldError} />
      </div>
      <button type="submit" disabled={busy || !email.trim()} className="btn-secondary">
        Giriş yap
      </button>
    </form>
  );
}
