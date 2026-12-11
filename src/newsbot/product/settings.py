"""Web ürününün ortam değişkenleri (.env)."""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..config import Settings


class ProductSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Yapay zeka sağlayıcıları (config/llm.yaml). Anahtarı olmayan sağlayıcı kullanılmaz.
    gemini_api_key: SecretStr | None = None
    groq_api_key: SecretStr | None = None
    openrouter_api_key: SecretStr | None = None

    # Google ile giriş. Tanımlı değilse yalnızca yerel geliştirme girişi çalışır.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    # Yönetici e-postaları (virgülle). Bu adreslerle giriş yapan kullanıcı yönetim paneline erişir.
    admin_emails: str = ""

    web_data_dir: Path = Path("data/web")
    config_dir: Path = Path("config")
    environment: str = "local"
    log_level: str = "INFO"

    # Tarayıcının açtığı adres (Next.js). API istekleri bu adresin /api yolundan geçer.
    web_base_url: str = "http://localhost:3000"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    # Google kimlik bilgileri olmadan geliştirme: yalnızca ENVIRONMENT=local iken ve yerel istekte açılır.
    dev_login: bool = True

    @property
    def db_path(self) -> Path:
        return self.web_data_dir / "newsbot.db"

    @property
    def admin_email_set(self) -> set[str]:
        return {part.strip().lower() for part in self.admin_emails.split(",") if part.strip()}

    @property
    def is_local(self) -> bool:
        return self.environment == "local"

    @property
    def dev_login_enabled(self) -> bool:
        return self.dev_login and self.is_local

    @property
    def google_login_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def api_keys(self) -> dict[str, SecretStr | None]:
        return {"gemini": self.gemini_api_key, "groq": self.groq_api_key, "openrouter": self.openrouter_api_key}

    def core_settings(self) -> Settings:
        """Toplama çekirdeğinin beklediği ayarlar. Telegram alanları bilerek boştur: `.env`'de bot
        anahtarı olsa bile ürün süreci gazete grubuna hiçbir şey gönderemez."""
        return Settings(
            _env_file=None,
            telegram_bot_token=None,
            telegram_chat_id=None,
            admin_user_ids="",
            data_dir=self.web_data_dir,
            config_dir=self.config_dir,
            environment=self.environment,
            log_level=self.log_level,
        )
