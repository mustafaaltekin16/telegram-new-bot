// Hata -> kullanıcı mesajı dönüşümünün tek yeri. Bileşenler metin yazmaz; buradan gelen nesneyi gösterir.
// Sıra: API'nin kararlı hata kodu (ekranın bağlamına göre özelleşmiş hali önce) > taşıma durumu > HTTP sınıfı.

import { ApiFailure } from "./api";

export type Scope =
  | "generic"
  | "channel"
  | "story"
  | "feed"
  | "agent"
  | "agents"
  | "admin"
  | "login"
  | "discover"
  | "preview"
  | "create"
  | "subscribe"
  | "update";

export type ActionKind = "retry" | "login" | "home" | "agents" | "reload";

export type UserAction = { kind: ActionKind; label: string; href?: string };

export type Placement = "page" | "form" | "inline";

export type UserError = {
  title: string;
  message: string;
  action: UserAction | null;
  severity: "warning" | "error";
  placement: Placement;
  fieldErrors: Record<string, string>;
  reference: string | null;
  retryable: boolean;
};

type Text = {
  title: string;
  message: string;
  action?: ActionKind;
  retryable?: boolean;
  severity?: "warning" | "error";
};

const BY_CODE: Record<string, Text> = {
  auth_required: {
    title: "Giriş yapmanız gerekiyor",
    message: "Bu işlem için Google hesabınızla giriş yapın. Haberleri okumak için giriş gerekmez.",
    action: "login",
    severity: "warning",
  },
  admin_only: {
    title: "Bu sayfa yöneticilere açık",
    message: "Hesabınızın bu sayfaya erişimi yok. Ana sayfadan devam edebilirsiniz.",
    action: "home",
  },
  forbidden: {
    title: "Bu işlem için yetkiniz yok",
    message: "Bu içerik hesabınıza açık değil. Ana sayfadan devam edebilirsiniz.",
    action: "home",
  },
  not_found: {
    title: "Aradığınızı bulamadık",
    message: "İçerik kaldırılmış ya da adres yanlış olabilir.",
    action: "home",
  },
  quota_exceeded: {
    title: "Bugünkü hakkınız doldu",
    message: "Ücretsiz pakette günlük deneme sayısı sınırlı. Yarın yeniden deneyebilirsiniz.",
    severity: "warning",
  },
  agent_limit: {
    title: "Ajan sınırına ulaştınız",
    message: "Ücretsiz pakette kurabileceğiniz ajan sayısı sınırlı. Kullanmadığınız bir ajanı silip yeniden deneyin.",
    action: "agents",
    severity: "warning",
  },
  step_not_ready: {
    title: "Önceki adım henüz bitmedi",
    message: "Bir önceki adımın sonucu hazır değil. Birkaç saniye bekleyip yeniden deneyin.",
    retryable: true,
    severity: "warning",
  },
  invalid_input: {
    title: "Bilgileri kontrol edin",
    message: "İşaretli alanları düzeltip yeniden gönderin.",
    severity: "warning",
  },
  cross_site: {
    title: "İstek kabul edilmedi",
    message: "Güvenlik nedeniyle bu istek reddedildi. Sayfayı yenileyip yeniden deneyin.",
    action: "reload",
  },
  rate_limited: {
    title: "Çok fazla istek",
    message: "Kısa sürede çok fazla istek gönderildi. Biraz bekleyip yeniden deneyin.",
    retryable: true,
    severity: "warning",
  },
  agent_not_public: {
    title: "Kişisel ajan herkese açılamaz",
    message: "Ajanın kalıbı ve kaynakları sahibine aittir. Herkese açık bir kanal için şablon oluşturun.",
  },
  server_error: {
    title: "Bir aksaklık yaşadık",
    message: "Sorun bizde. Birkaç dakika içinde yeniden deneyin.",
    retryable: true,
  },
  unavailable: {
    title: "Hizmete şu an ulaşılamıyor",
    message: "Sunucu yanıt vermiyor. Birkaç dakika sonra yeniden deneyin.",
    retryable: true,
  },
  network: {
    title: "İnternet bağlantısı yok",
    message: "Bağlantınızı kontrol edin; bağlandığınızda yeniden deneyin.",
    retryable: true,
    severity: "warning",
  },
  timeout: {
    title: "Yanıt gecikti",
    message: "Sunucu zamanında yanıt vermedi. Birkaç saniye sonra yeniden deneyin.",
    retryable: true,
    severity: "warning",
  },
};

// Aynı kodun ekrana göre özelleşmiş hali: "<scope>.<code>".
const BY_SCOPE: Record<string, Partial<Text>> = {
  "channel.not_found": {
    title: "Bu kanal bulunamadı",
    message: "Kanal kaldırılmış ya da yalnızca sahibine açık olabilir. Diğer kanallara göz atabilirsiniz.",
  },
  "story.not_found": {
    title: "Bu haber bulunamadı",
    message: "Haber kaldırılmış ya da yalnızca bir ajanın sahibine açık olabilir.",
  },
  "agent.not_found": {
    title: "Bu ajan bulunamadı",
    message: "Ajan silinmiş olabilir. Ajanlarınızın listesine dönebilirsiniz.",
    action: "agents",
  },
  "feed.auth_required": {
    title: "Akışınızı görmek için giriş yapın",
    message: "Takip ettiğiniz kanalların haberleri burada toplanır.",
  },
  "agents.auth_required": {
    title: "Ajan kurmak için giriş yapın",
    message: "Ajanlar, seçtiğiniz sitelerde yalnızca istediğiniz haberleri sizin için izler.",
  },
  "subscribe.auth_required": {
    title: "Takip etmek için giriş yapın",
    message: "Bir kanalı takip ettiğinizde haberleri akışınızda görürsünüz.",
  },
  // Kayıt isteği zaman aşımına uğradıysa ajan kaydedilmiş olabilir: yeniden göndermek çift ajan üretir.
  "create.timeout": {
    title: "Yanıt gelmedi",
    message: "Ajanınız kaydedilmiş olabilir. Tekrar kaydetmeden önce Ajanlarım sayfasını kontrol edin.",
    action: "agents",
    retryable: false,
  },
};

const FIELD_MESSAGES: Record<string, string> = {
  url: "Bir site adresi yazın (ör. webrazzi.com).",
  criteria: "Ne tür haberler istediğinizi 500 karakteri geçmeden yazın.",
  title: "Ajan adı 1 ile 80 karakter arasında olmalı.",
  email: "Geçerli bir e-posta adresi yazın.",
  name: "Ad en fazla 80 karakter olabilir.",
};

const ACTION_LABELS: Record<ActionKind, string> = {
  retry: "Yeniden dene",
  login: "Giriş yap",
  home: "Ana sayfaya dön",
  agents: "Ajanlarıma git",
  reload: "Sayfayı yenile",
};

function codeOf(err: unknown): string {
  if (!(err instanceof ApiFailure)) return "server_error"; // arayüz hatası: kullanıcıya sistem hatası olarak görünür
  if (err.kind === "network") return "network";
  if (err.kind === "timeout") return "timeout";
  if (err.kind === "parse") return "server_error";
  if (err.code && BY_CODE[err.code]) return err.code;
  if (err.status === 401) return "auth_required";
  if (err.status === 403) return "forbidden";
  if (err.status === 404) return "not_found";
  if (err.status === 409) return "step_not_ready";
  if (err.status === 422 || err.status === 400) return "invalid_input";
  if (err.status === 429) return "rate_limited";
  // API kapalıyken Next'in yönlendirmesi JSON'suz 5xx döner.
  if (err.status >= 500 && !err.code) return "unavailable";
  return "server_error";
}

function loginHref(): string {
  if (typeof window === "undefined") return "/giris";
  const next = window.location.pathname + window.location.search;
  return `/giris?next=${encodeURIComponent(next)}`;
}

function buildAction(kind: ActionKind | undefined): UserAction | null {
  if (!kind) return null;
  const href = { login: loginHref(), home: "/", agents: "/ajanlar" } as Partial<Record<ActionKind, string>>;
  return { kind, label: ACTION_LABELS[kind], href: href[kind] };
}

export function resolveUserError(err: unknown, scope: Scope = "generic"): UserError {
  if (!(err instanceof ApiFailure) && typeof console !== "undefined") {
    console.error(err); // geliştirici için; ekrana yansımaz
  }
  const code = codeOf(err);
  const text: Text = { ...BY_CODE[code], ...BY_SCOPE[`${scope}.${code}`] };
  const failure = err instanceof ApiFailure ? err : null;
  const fieldErrors: Record<string, string> = {};
  for (const field of failure?.fields ?? []) {
    const key = field.split(".").pop() ?? field;
    fieldErrors[key] = FIELD_MESSAGES[key] ?? "Bu alanı kontrol edin.";
  }
  const systemSide = code === "server_error" || code === "unavailable";
  return {
    title: text.title,
    message: text.message,
    action: buildAction(text.action),
    severity: text.severity ?? "error",
    placement: Object.keys(fieldErrors).length ? "inline" : scope === "generic" ? "page" : "form",
    fieldErrors,
    reference: systemSide ? (failure?.reference ?? null) : null,
    retryable: text.retryable ?? false,
  };
}

// Arka plan işinin (site keşfi, önizleme) başarısızlığı. Worker'ın yazdığı açıklama kullanıcıya
// yönelik, elle yazılmış Türkçe metindir (teknik ayrıntı içermez); yoksa adıma göre varsayılan.
export function resolveJobFailure(kind: "discover" | "preview", detail: string | null): UserError {
  const defaults = {
    discover: { title: "Site okunamadı", message: "Bu adresten haber alınamadı. Adresi kontrol edip yeniden deneyin." },
    preview: { title: "Önizleme hazırlanamadı", message: "Tarifinizi biraz değiştirip yeniden deneyin." },
  }[kind];
  return {
    title: defaults.title,
    message: detail?.trim() || defaults.message,
    action: null,
    severity: "warning",
    placement: "form",
    fieldErrors: {},
    reference: null,
    retryable: true,
  };
}

// API yanıtından gelmeyen, arayüzün kendi tespit ettiği durumlar.
const STATIC: Record<string, Text & { placement?: Placement }> = {
  slow_job: {
    title: "Bu işlem beklenenden uzun sürüyor",
    message: "Yapay zeka şu an yoğun olabilir. Biraz bekleyip yeniden deneyin.",
    retryable: true,
    severity: "warning",
  },
  login_expired: {
    title: "Giriş tamamlanamadı",
    message: "Giriş penceresinin süresi dolmuş olabilir. Yeniden deneyin.",
    severity: "warning",
  },
  login_google: {
    title: "Google ile giriş yapılamadı",
    message: "Google hesabınız doğrulanamadı. Doğrulanmış e-posta adresi olan bir hesapla yeniden deneyin.",
    severity: "warning",
  },
  login_disabled: {
    title: "Giriş şu an kapalı",
    message: "Giriş yöntemi henüz yapılandırılmadı. Haberleri girişsiz okumaya devam edebilirsiniz.",
    action: "home",
    severity: "warning",
    placement: "page",
  },
};

export type StaticErrorKey = keyof typeof STATIC;

export function staticError(key: StaticErrorKey): UserError {
  const text = STATIC[key];
  return {
    title: text.title,
    message: text.message,
    action: buildAction(text.action),
    severity: text.severity ?? "error",
    placement: text.placement ?? "form",
    fieldErrors: {},
    reference: null,
    retryable: text.retryable ?? false,
  };
}
