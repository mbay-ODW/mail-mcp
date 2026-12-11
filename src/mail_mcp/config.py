"""Configuration module for IMAP MCP Server."""

import os
from dataclasses import dataclass


@dataclass
class IMAPConfig:
    """IMAP configuration from environment variables."""

    host: str
    port: int
    user: str
    password: str
    ssl: bool = True

    @classmethod
    def from_env(cls) -> "IMAPConfig":
        """Create config from environment variables."""
        return cls(
            host=os.getenv("IMAP_HOST", "imap.example.com"),
            port=int(os.getenv("IMAP_PORT", "993")),
            user=os.getenv("EMAIL_USER", ""),
            password=os.getenv("EMAIL_PASSWORD", ""),
            ssl=os.getenv("IMAP_SSL", "true").lower() == "true",
        )


@dataclass
class DBConfig:
    """SQLite email cache configuration from environment variables.

    Set EMAIL_DB_ENABLED=true to activate the local email database.
    All emails are synced from IMAP into a SQLite store with FTS5
    full-text search.

    Environment variables:
        EMAIL_DB_ENABLED        – Enable DB cache (default: false)
        EMAIL_DB_PATH           – Path to SQLite file (default: /data/mail.db)
        EMAIL_DB_SYNC_INTERVAL  – Sync interval in seconds (default: 300)
        EMAIL_DB_SYNC_DAYS      – Days of history on initial sync (default: 90)
    """

    enabled: bool = False
    path: str = "/data/mail.db"
    sync_interval: int = 300
    sync_days: int = 90

    @classmethod
    def from_env(cls) -> "DBConfig":
        return cls(
            enabled=os.getenv("EMAIL_DB_ENABLED", "false").lower() == "true",
            path=os.getenv("EMAIL_DB_PATH", "/data/mail.db"),
            sync_interval=int(os.getenv("EMAIL_DB_SYNC_INTERVAL", "300")),
            sync_days=int(os.getenv("EMAIL_DB_SYNC_DAYS", "90")),
        )


@dataclass
class TransferConfig:
    """Configuration for direct server-to-server attachment transfers.

    When PAPERLESS_URL + PAPERLESS_API_KEY are set, the tool
    'transfer_to_paperless' becomes available.
    When HERO_API_KEY is set, the tool 'transfer_to_hero' becomes available.

    Environment variables:
        PAPERLESS_URL           – Internal Paperless base URL (e.g. http://webserver:8000)
        PAPERLESS_API_KEY       – Paperless API token
        HERO_API_KEY            – HERO Bearer token
        HERO_GRAPHQL_URL        – HERO GraphQL endpoint (has a default)
        HERO_FILE_UPLOAD_URL    – HERO REST file-upload endpoint (has a default)
        ATTACHMENT_MAX_SIZE_KB  – Max attachment size for get_attachment include_data=true (default: 50)
        NEXTCLOUD_URL           – Nextcloud base URL for attach_from source 'nextcloud'
        NEXTCLOUD_USER          – Nextcloud user (WebDAV files root)
        NEXTCLOUD_PASSWORD      – Nextcloud app password
        ATTACH_FROM_MAX_MB      – Total size limit for attach_from downloads (default: 20)
        RELAY_INTERN_URL        – File-Relay im Docker-Netz (default: http://file-relay:8000)
        RELAY_INTERN_TOKEN      – Token für POST /intern/ablegen (RELAY_INTERN_TOKEN_FILE
                                  lädt der env-secrets-Entrypoint); ohne Token keine Links
        RELAY_PUBLIC_HOST       – Öffentlicher Relay-Host (default: relay.bay-ram.de);
                                  attach_from-URLs auf diesen Host werden intern abgeholt
    """

    paperless_url: str = ""
    paperless_api_key: str = ""
    hero_api_key: str = ""
    hero_graphql_url: str = "https://login.hero-software.de/api/external/v7/graphql"
    hero_file_upload_url: str = "https://login.hero-software.de/app/v8/FileUploads/upload"
    attachment_max_size_kb: int = 50
    nextcloud_url: str = ""
    nextcloud_user: str = ""
    nextcloud_password: str = ""
    attach_from_max_mb: int = 20
    relay_intern_url: str = "http://file-relay:8000"
    relay_intern_token: str = ""
    relay_public_host: str = "relay.bay-ram.de"

    @classmethod
    def from_env(cls) -> "TransferConfig":
        return cls(
            paperless_url=os.getenv("PAPERLESS_URL", "").rstrip("/"),
            paperless_api_key=os.getenv("PAPERLESS_API_KEY", ""),
            hero_api_key=os.getenv("HERO_API_KEY", ""),
            hero_graphql_url=os.getenv(
                "HERO_GRAPHQL_URL",
                "https://login.hero-software.de/api/external/v7/graphql",
            ),
            hero_file_upload_url=os.getenv(
                "HERO_FILE_UPLOAD_URL",
                "https://login.hero-software.de/app/v8/FileUploads/upload",
            ),
            attachment_max_size_kb=int(os.getenv("ATTACHMENT_MAX_SIZE_KB", "50")),
            nextcloud_url=os.getenv("NEXTCLOUD_URL", "").rstrip("/"),
            nextcloud_user=os.getenv("NEXTCLOUD_USER", ""),
            nextcloud_password=os.getenv("NEXTCLOUD_PASSWORD", ""),
            attach_from_max_mb=int(os.getenv("ATTACH_FROM_MAX_MB", "20")),
            relay_intern_url=(
                os.getenv("RELAY_INTERN_URL", "").strip().rstrip("/") or "http://file-relay:8000"
            ),
            relay_intern_token=os.getenv("RELAY_INTERN_TOKEN", "").strip(),
            relay_public_host=os.getenv("RELAY_PUBLIC_HOST", "relay.bay-ram.de").strip().lower(),
        )

    @property
    def relay_enabled(self) -> bool:
        return bool(self.relay_intern_url and self.relay_intern_token)

    @property
    def paperless_enabled(self) -> bool:
        return bool(self.paperless_url and self.paperless_api_key)

    @property
    def nextcloud_enabled(self) -> bool:
        return bool(self.nextcloud_url and self.nextcloud_user and self.nextcloud_password)

    @property
    def hero_enabled(self) -> bool:
        return bool(self.hero_api_key)


__all__ = ["IMAPConfig", "DBConfig", "TransferConfig"]
