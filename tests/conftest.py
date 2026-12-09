from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from newsbot.clock import FakeClock
from newsbot.config import AppConfig, ScoringConfig, SectionConfig, Settings, SourceConfig
from newsbot.db import connect, migrate
from newsbot.llm.client import BackendResponse, LLMClient
from newsbot.llm.schemas import LongRead, ShareComment, TriageBatch, WrittenBatch
from newsbot.pipeline import Context
from newsbot.telegram.inbox import ActionError

START = datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc)  # İstanbul 10:00


def make_app() -> AppConfig:
    sources = [
        SourceConfig(id="official", name="Lab Blog", kind="feed", url="https://lab.example/feed", group="lab", tier=1),
        SourceConfig(
            id="releases", name="Lab CLI", kind="feed", url="https://github.com/lab/cli/releases.atom", group="lab",
            tier=1, mode="rollup", max_score=7, rollup_url="https://github.com/lab/cli/releases",
        ),
        SourceConfig(
            id="hn", name="Hacker News", kind="hn_algolia", url="https://hn.example/api", group="hn",
            tier=2, queries=["LLM"], min_points=150,
        ),
        SourceConfig(
            id="blog", name="Some Blog", kind="feed", url="https://blog.example/feed", group="blog",
            tier=2, max_score=7,
        ),
    ]
    sections = [
        SectionConfig(id="ai_models", name="🧠 Modeller", label="Modeller ve Araştırma", description="AI models."),
        SectionConfig(id="ai_dev", name="🤖 AI ile Geliştirme", label="AI ile Geliştirme", description="AI tooling."),
        SectionConfig(id="software", name="💻 Yazılım", label="Yazılım Geliştirme", description="Languages."),
        SectionConfig(id="security", name="🔐 Güvenlik", label="Güvenlik", description="Vulnerabilities.", min_score=7),
        SectionConfig(id="industry", name="🏢 Sektör", label="Sektör", description="Business."),
    ]
    return AppConfig(
        sources=sources, scoring=ScoringConfig(), sections=sections,
        tags=["python", "kubernetes", "claude"], audience="Test audience.",
    )


@pytest.fixture
def app() -> AppConfig:
    return make_app()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def conn():
    connection = connect(":memory:")
    migrate(connection)
    yield connection
    connection.close()


class FakeBackend:
    """Triage ve yazar isteklerini başlığa göre betiklenmiş yanıtlarla karşılar."""

    def __init__(self) -> None:
        self.triage_script: dict[str, dict] = {}  # başlık -> TriageItem alanları (id hariç)
        self.calls: list[tuple[str, dict]] = []
        self.fail_with: Exception | None = None
        self.fail_only: str | None = None  # yalnızca bu şema adındaki isteklerde hata ver (ör. "WrittenBatch")
        self.raw_response: str | None = None
        self.longread: dict | None = None  # LongRead yanıtını değiştirmek için
        self.share: dict | None = None  # ShareComment yanıtını değiştirmek için

    async def generate(self, *, model, system, user, schema):
        payload = json.loads(user)
        self.calls.append((schema.__name__, payload))
        if self.fail_with is not None and self.fail_only in (None, schema.__name__):
            raise self.fail_with
        if self.raw_response is not None:
            return BackendResponse(text=self.raw_response)
        if issubclass(schema, TriageBatch):
            items = []
            for item in payload["ITEMS"]:
                answer = {
                    "relevant": True, "event_type": "other", "section": "industry",
                    "same_story_as": "", "reason": "test", "importance": 4,
                    **self.triage_script.get(item["title"], {}),
                }
                items.append({"id": item["id"], **answer})
            return BackendResponse(text=json.dumps({"items": items}), tokens_in=100, tokens_out=50)
        if schema is WrittenBatch:
            items = [
                {
                    "id": item["id"],
                    "tr_title": f"TR {item['title']}",
                    "tr_summary": f"{item['title']} hakkında özet cümlesi. İkinci cümle.",
                    "tr_details": ["- Birinci ayrıntı", "İkinci ayrıntı"],
                    "tr_why": "Ekip için önemli.",
                    "grounded": True,
                }
                for item in payload["ITEMS"]
            ]
            return BackendResponse(text=json.dumps({"items": items}), tokens_in=200, tokens_out=80)
        if schema is LongRead:
            paragraph = " ".join(["Açıklama cümlesi için örnek kelimeler."] * 12)
            answer = {
                "lead": f"{payload['title']} duyuruldu.",
                "what_happened": [paragraph, paragraph],
                "details": ["- Sürüm 5.0 yayınlandı", "Fiyat değişmedi", "Lisans açık kaynak"],
                "who_is_affected": [paragraph],
                "what_to_do": ["Yeni sürümü deneyin", "Sürüm notlarını okuyun"],
                "grounded": True,
                **(self.longread or {}),
            }
            return BackendResponse(text=json.dumps(answer), tokens_in=900, tokens_out=600)
        if schema is ShareComment:
            answer = {
                "tr_title": "Paylaşılan haberin başlığı",
                "tr_summary": "Paylaşılan içeriğin iki cümlelik özeti. İkinci cümle.",
                "tr_comment": "Ekip için neden önemli olabileceğine dair değerlendirme.",
                "caveat": "",
                "grounded": True,
                **(self.share or {}),
            }
            return BackendResponse(text=json.dumps(answer), tokens_in=400, tokens_out=120)
        raise AssertionError(f"beklenmeyen şema: {schema}")

    def count(self, schema_name: str) -> int:
        return sum(name == schema_name for name, _ in self.calls)


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.errors: list[Exception] = []  # sıradaki gönderimlerde fırlatılacak hatalar

    async def send(
        self, chat_id, text, *, html, preview_url, silent, thread_id=None, reply_to=None, buttons=None,
        large_preview=False, photo=None, rich_html=None, poll=None,
    ):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(
            {
                "chat_id": chat_id, "text": text, "html": html, "preview_url": preview_url, "silent": silent,
                "thread_id": thread_id, "reply_to": reply_to, "buttons": buttons, "large_preview": large_preview,
                "photo": photo, "rich_html": rich_html, "poll": poll,
            }
        )
        return len(self.sent)


class FakeReceiver:
    """Betiklenmiş güncelleme grupları döner; her çağrıda sıradaki grup."""

    def __init__(self) -> None:
        self.batches: list = []  # (mesajlar, sonraki offset) ya da fırlatılacak Exception
        self.offsets: list[int | None] = []  # çağrılarda verilen offset değerleri
        self.registered: list[tuple[list[int], list]] = []
        self.default_commands: list = []
        self.admins: dict[int, str] = {}  # grup yöneticileri: kullanıcı -> creator | administrator
        self.members: set[int] = set()  # grubun (yönetici olmayan) üyeleri
        self.answers: list[tuple[str, str]] = []  # (callback kimliği, bildirim)
        self.edits: list[dict] = []
        self.sent_now: list[dict] = []
        self.pinned: list[tuple[str, int]] = []
        self.documents: list[tuple[str, str]] = []
        self.profile: tuple[str, str] | None = None
        self.fail_edit = False
        self.inline_answers: list[tuple[str, list[dict]]] = []
        self.ephemeral: list[dict] = []
        self.fail_ephemeral = False
        self.poll_votes: list[int] = []  # stop_poll'un döneceği oylar
        self.stopped_polls: list[tuple[str, int]] = []
        self.inline_enabled: str | None = None
        self.photos: dict[str, str] = {}  # "bot" | sohbet -> dosya adı
        self.fail_chat_photo = False
        self.icons: dict[str, str] = {}  # emoji -> kimlik
        self.topic_edits: list[dict] = []
        self.name = ""
        self.identity = 1
        self.service_messages = 0
        self.foreign_messages = 0  # işaret mesajlarının arasına giren başka mesajlar
        self.deleted: list[tuple[str, list[int]]] = []

    async def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        if not self.batches:
            return [], None
        batch = self.batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch

    async def register_commands(self, admin_ids, commands):
        self.registered.append((admin_ids, commands))

    async def register_default_commands(self, commands):
        self.default_commands = commands

    async def answer_callback(self, callback_id, text="", alert=False, url=None):
        self.answers.append((callback_id, text))
        self.answer_urls = getattr(self, "answer_urls", []) + [url]

    async def answer_inline(self, query_id, results):
        self.inline_answers.append((query_id, results))

    async def send_ephemeral(self, callback_id, rich_html, buttons=None):
        if self.fail_ephemeral:
            raise ActionError("ephemeral messages are not supported")
        self.ephemeral.append({"callback_id": callback_id, "rich_html": rich_html, "buttons": buttons})

    async def stop_poll(self, chat_id, message_id):
        self.stopped_polls.append((chat_id, message_id))
        return list(self.poll_votes)

    async def enable_inline(self, placeholder):
        self.inline_enabled = placeholder

    async def set_bot_photo(self, path):
        self.photos["bot"] = path.name

    async def set_chat_photo(self, chat_id, path):
        if self.fail_chat_photo:
            raise ActionError("not enough rights to change chat photo")
        self.photos[chat_id] = path.name

    async def topic_icons(self):
        return dict(self.icons)

    async def edit_topic(self, chat_id, thread_id, name, icon_emoji_id=None):
        self.topic_edits.append({"chat_id": chat_id, "thread_id": thread_id, "name": name, "icon": icon_emoji_id})
        self.service_messages += 1  # Telegram her düzenleme için gruba bir servis mesajı bırakır

    async def delete_messages(self, chat_id, message_ids):
        self.deleted.append((chat_id, list(message_ids)))

    async def edit_message(self, chat_id, message_id, text, buttons=None):
        if self.fail_edit:
            raise ActionError("message can't be edited")
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "buttons": buttons})

    async def chat_admins(self, chat_id):
        return dict(self.admins)

    async def member_status(self, chat_id, user_id):
        if user_id in self.admins:
            return self.admins[user_id]
        return "member" if user_id in self.members else "left"

    async def send_now(self, chat_id, text, *, thread_id=None, buttons=None, silent=False):
        self.sent_now.append({"chat_id": chat_id, "text": text, "thread_id": thread_id, "buttons": buttons})
        return 900 + len(self.sent_now) + self.service_messages + self.foreign_messages

    async def pin(self, chat_id, message_id):
        self.pinned.append((chat_id, message_id))

    async def send_document(self, chat_id, path, caption=""):
        self.documents.append((chat_id, path.name))

    async def set_profile(self, description, short_description):
        self.profile = (description, short_description)

    async def set_name(self, name):
        self.name = name

    async def username(self):
        return "gazete_bot"

    async def bot_id(self):
        return self.identity


async def no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def llm(backend, conn, clock) -> LLMClient:
    return LLMClient(
        backend, conn, clock, model="test-model", daily_budget=50, writer_reserve=5,
        min_interval_seconds=0, sleep=no_sleep,
    )


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def receiver() -> FakeReceiver:
    return FakeReceiver()


@pytest.fixture
def ctx(app, conn, clock, llm, sender, tmp_path) -> Context:
    settings = Settings(
        _env_file=None, telegram_channel_id="-1001234567890", admin_user_ids="42", data_dir=tmp_path,
    )
    return Context(
        settings=settings, app=app, conn=conn, clock=clock, http=None, llm=llm, sender=sender, sleep=no_sleep,
    )
