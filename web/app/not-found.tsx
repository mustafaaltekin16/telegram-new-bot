import Link from "next/link";

export default function NotFound() {
  return (
    <div className="py-16 text-center">
      <h1 className="text-2xl font-bold">Aradığınız sayfayı bulamadık</h1>
      <p className="mt-2 text-stone-600">Adres yanlış yazılmış ya da sayfa kaldırılmış olabilir.</p>
      <Link href="/" className="btn-primary mt-6">
        Ana sayfaya dön
      </Link>
    </div>
  );
}
