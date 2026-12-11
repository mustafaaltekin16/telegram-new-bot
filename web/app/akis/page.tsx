"use client";

import Link from "next/link";
import { useState } from "react";
import { RequireLogin } from "@/components/RequireLogin";
import { StoryList } from "@/components/StoryList";
import { Empty } from "@/components/states";

export default function FeedPage() {
  return <RequireLogin scope="feed">{() => <Feed />}</RequireLogin>;
}

function Feed() {
  const [today, setToday] = useState(true);
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-2xl font-bold">Akışım</h1>
        <div role="tablist" aria-label="Zaman aralığı" className="flex rounded-md border border-stone-300 bg-white p-0.5 text-sm">
          {[
            { value: true, label: "Bugün" },
            { value: false, label: "Tümü" },
          ].map((tab) => (
            <button
              key={tab.label}
              type="button"
              role="tab"
              aria-selected={today === tab.value}
              onClick={() => setToday(tab.value)}
              className={`rounded px-3 py-1 ${today === tab.value ? "bg-stone-900 text-white" : "text-stone-700"}`}
            >
              {tab.label}
            </button>
          ))}
        </div>
      </div>
      <StoryList
        path={today ? "/me/feed?today=true" : "/me/feed"}
        scope="feed"
        showChannels
        empty={
          today ? (
            <Empty
              title="Son 24 saatte yeni haber yok"
              action={
                <button type="button" className="btn-secondary" onClick={() => setToday(false)}>
                  Tüm haberleri göster
                </button>
              }
            >
              Takip ettiğiniz kanallara yeni haber geldiğinde burada görünecek.
            </Empty>
          ) : (
            <Empty
              title="Akışınız boş"
              action={
                <Link href="/" className="btn-primary">
                  Kanallara göz at
                </Link>
              }
            >
              Bir kanalı takip edin ya da kendi ajanınızı kurun; haberleri burada toplarız.
            </Empty>
          )
        }
      />
    </div>
  );
}
