"use client";

import Link from "next/link";
import { useEffect, useRef, type ReactNode } from "react";
import type { UserError } from "@/lib/errors";

/** Hata görünümü: ne oldu, ne yapılabilir; sunucu hatasında destek kodu. */
export function ErrorView({
  error,
  onRetry,
  compact = false,
}: {
  error: UserError;
  onRetry?: () => void;
  compact?: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, [error]);
  const tone =
    error.severity === "warning" ? "border-amber-300 bg-amber-50 text-amber-950" : "border-red-300 bg-red-50 text-red-950";
  return (
    <div
      ref={ref}
      tabIndex={-1}
      role="alert"
      className={`rounded-lg border ${tone} ${compact ? "p-3" : "p-5"} outline-none`}
    >
      <p className="flex items-center gap-2 font-semibold">
        <span aria-hidden="true">{error.severity === "warning" ? "⚠" : "✕"}</span>
        {error.title}
      </p>
      <p className="mt-1 text-sm">{error.message}</p>
      {(error.action || (error.retryable && onRetry)) && (
        <div className="mt-3 flex flex-wrap gap-2">
          {error.retryable && onRetry && (
            <button type="button" onClick={onRetry} className="btn-secondary">
              Yeniden dene
            </button>
          )}
          {error.action && error.action.kind === "reload" && (
            <button type="button" onClick={() => window.location.reload()} className="btn-secondary">
              {error.action.label}
            </button>
          )}
          {error.action && error.action.href && (
            <Link href={error.action.href} className="btn-secondary">
              {error.action.label}
            </Link>
          )}
        </div>
      )}
      {error.reference && (
        <p className="mt-3 text-xs">
          Destek kodu: <code className="select-all rounded bg-white/70 px-1 py-0.5">{error.reference}</code>
        </p>
      )}
    </div>
  );
}

export function FieldError({ id, message }: { id: string; message?: string }) {
  if (!message) return null;
  return (
    <p id={id} className="mt-1 text-sm text-red-700">
      <span aria-hidden="true">✕ </span>
      {message}
    </p>
  );
}

export function Empty({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="rounded-lg border border-dashed border-stone-300 bg-white p-8 text-center">
      <p className="font-semibold">{title}</p>
      {children && <div className="mx-auto mt-1 max-w-md text-sm text-stone-600">{children}</div>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function Skeleton({ rows = 4 }: { rows?: number }) {
  return (
    <div aria-busy="true" aria-live="polite" className="space-y-3">
      <span className="sr-only">Yükleniyor</span>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="animate-pulse rounded-lg border border-stone-200 bg-white p-4">
          <div className="h-4 w-3/4 rounded bg-stone-200" />
          <div className="mt-3 h-3 w-full rounded bg-stone-100" />
          <div className="mt-2 h-3 w-2/3 rounded bg-stone-100" />
        </div>
      ))}
    </div>
  );
}

export function Spinner({ label }: { label: string }) {
  return (
    <span role="status" className="inline-flex items-center gap-2 text-sm text-stone-600">
      <span aria-hidden="true" className="h-4 w-4 animate-spin rounded-full border-2 border-stone-300 border-t-stone-700" />
      {label}
    </span>
  );
}
