"use client";

import { ErrorView } from "@/components/states";
import { resolveUserError } from "@/lib/errors";

// Beklenmeyen arayüz hatası: kullanıcı sistem hatası mesajı görür, ayrıntı tarayıcı konsolundadır.
export default function GlobalError({ error, reset }: { error: Error; reset: () => void }) {
  return <ErrorView error={resolveUserError(error)} onRetry={reset} />;
}
