"use client";

import type { ReactNode } from "react";
import { ApiFailure } from "@/lib/api";
import { resolveUserError, type Scope } from "@/lib/errors";
import { useSession } from "@/lib/session";
import type { User } from "@/lib/types";
import { ErrorView, Skeleton } from "./states";

/** Giriş yapılmamışsa sayfanın yerine giriş çağrısı gösterir. */
export function RequireLogin({
  scope,
  adminOnly = false,
  children,
}: {
  scope: Scope;
  adminOnly?: boolean;
  children: (user: User) => ReactNode;
}) {
  const { user } = useSession();
  if (user === undefined) return <Skeleton rows={2} />;
  if (user === null) {
    return <ErrorView error={resolveUserError(new ApiFailure("http", 401, "auth_required"), scope)} />;
  }
  if (adminOnly && !user.is_admin) {
    return <ErrorView error={resolveUserError(new ApiFailure("http", 403, "admin_only"), scope)} />;
  }
  return <>{children(user)}</>;
}
