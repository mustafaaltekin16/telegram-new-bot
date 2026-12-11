"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useSession } from "@/lib/session";

const LINKS = [
  { href: "/", label: "Keşfet" },
  { href: "/akis", label: "Akışım" },
  { href: "/ajanlar", label: "Ajanlarım" },
];

export function Header() {
  const { user, logout } = useSession();
  const pathname = usePathname();
  const router = useRouter();
  const links = user?.is_admin ? [...LINKS, { href: "/yonetim", label: "Yönetim" }] : LINKS;

  return (
    <header className="border-b border-stone-200 bg-white">
      <div className="mx-auto flex max-w-4xl flex-wrap items-center gap-x-6 gap-y-2 px-4 py-3">
        <Link href="/" className="text-lg font-bold tracking-tight">
          Haber Ajanları
        </Link>
        <nav aria-label="Ana menü" className="flex gap-4 text-sm">
          {links.map((link) => {
            const active = link.href === "/" ? pathname === "/" : pathname.startsWith(link.href);
            return (
              <Link
                key={link.href}
                href={link.href}
                aria-current={active ? "page" : undefined}
                className={active ? "font-semibold text-accent" : "text-stone-600 hover:text-stone-900"}
              >
                {link.label}
              </Link>
            );
          })}
        </nav>
        <div className="ml-auto text-sm">
          {user === undefined ? null : user ? (
            <span className="flex items-center gap-3">
              <span className="text-stone-600">{user.name || user.email}</span>
              <button
                type="button"
                className="text-stone-600 underline-offset-2 hover:underline"
                onClick={async () => {
                  await logout();
                  router.push("/");
                }}
              >
                Çıkış
              </button>
            </span>
          ) : (
            <Link href={`/giris?next=${encodeURIComponent(pathname)}`} className="btn-primary">
              Giriş yap
            </Link>
          )}
        </div>
      </div>
    </header>
  );
}
