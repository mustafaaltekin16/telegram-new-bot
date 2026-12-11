// API yanıt tipleri (src/newsbot/api/views.py ile aynı alanlar).

export type ChannelRef = { slug: string; title: string };

export type StoryCard = {
  id: number;
  title: string;
  original_title: string;
  summary: string | null;
  why: string | null;
  details: string[];
  translated: boolean;
  written: boolean;
  source: { name: string; url: string | null };
  source_count: number;
  published_at: string;
  score: number | null;
  channels?: ChannelRef[];
};

export type StorySource = {
  name: string;
  url: string;
  title: string;
  published_at: string | null;
  trusted: boolean;
};

export type StoryDetail = StoryCard & { sources: StorySource[]; channels: ChannelRef[] };

export type Page<T> = { items: T[]; next_cursor: string | null };

export type Channel = {
  slug: string;
  title: string;
  description: string;
  category: string | null;
  kind: "template" | "agent";
  visibility: "public" | "private";
  status: "active" | "paused";
  subscribers: number;
  stories_week: number;
  last_matched_at: string | null;
  subscribed: boolean;
  criteria?: string;
  sources?: { id: string; name: string }[];
  owned?: boolean;
};

export type User = {
  id: number;
  email: string;
  name: string;
  avatar_url: string | null;
  is_admin: boolean;
};

export type JobStatus = "queued" | "running" | "done" | "failed";

export type Job<R> = {
  id: number;
  kind: string;
  status: JobStatus;
  result: R | null;
  error: string | null;
};

export type Entry = { id: string; title: string; url: string; snippet: string };

export type Discovery = {
  feed: { url: string; title: string; kind: string };
  site: string;
  lang: string;
  entries: Entry[];
};

export type Preview = {
  criteria_text: string;
  criteria_norm: string;
  keywords: string[];
  gate_mode: "keywords" | "none";
  entries: (Entry & { match: boolean })[];
  matched: number;
};

export type Usage = { used: number; max: number };

export type AccountInfo = {
  plan: string;
  limits: { agents: Usage; preview_per_day: Usage; discover_per_day: Usage };
};
