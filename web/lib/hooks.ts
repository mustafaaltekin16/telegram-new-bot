"use client";

import { useCallback, useEffect, useState } from "react";
import { api, isAbort } from "./api";

export type Loadable<T> =
  | { status: "loading" }
  | { status: "ready"; data: T }
  | { status: "error"; error: unknown };

/** GET isteği: yükleniyor / hazır / hata durumlarından biri. `path` null ise istek atılmaz. */
export function useApi<T>(path: string | null): [Loadable<T>, () => void, (data: T) => void] {
  const [state, setState] = useState<Loadable<T>>({ status: "loading" });
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    if (path === null) return;
    const controller = new AbortController();
    setState({ status: "loading" });
    api<T>(path, { signal: controller.signal })
      .then((data) => setState({ status: "ready", data }))
      .catch((error) => {
        if (!isAbort(error)) setState({ status: "error", error });
      });
    return () => controller.abort();
  }, [path, nonce]);

  const reload = useCallback(() => setNonce((n) => n + 1), []);
  const replace = useCallback((data: T) => setState({ status: "ready", data }), []);
  return [state, reload, replace];
}
