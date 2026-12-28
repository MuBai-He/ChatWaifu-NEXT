"""Validated TOML configuration with environment overrides."""

import ipaddress
import json
import os
import tomllib
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Literal, Self, cast
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from chatwaifu_runtime.config.group_discussion import GroupDiscussionConfig
from chatwaifu_runtime.config.mcp_policy import private_mcp_origin
from chatwaifu_runtime.home_assistant.config import HomeAssistantConfig


def _resource_root() -> Path:
    """Resolve immutable product resources for source and frozen runtimes."""

    configured = os.environ.get("CHATWAIFU_RESOURCE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[5]


PROJECT_ROOT = _resource_root()
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default.toml"


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=0, le=65_535)
    web_origin: str = "http://127.0.0.1:5173"
    event_queue_size: int = Field(default=128, ge=8, le=4096)
    web_client_dir: Path | None = None


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = "sqlite"
    database_path: Path | None = None
    journal_mode: Literal["wal"] = "wal"
    synchronous: Literal["full", "extra"] = "full"
    wal_autocheckpoint_pages: int = Field(default=1000, ge=1, le=100_000)
    foreign_keys: bool = True
    busy_timeout_ms: int = Field(default=5000, ge=100, le=60_000)


class PrivacyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cloud_egress: Literal["allow", "ask", "deny"] = "ask"


class SecurityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    admin_token: SecretStr | None = None
    capability_token: SecretStr | None = Field(default=None, min_length=32)
    windows_appcontainer_launcher: Path | None = None
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)
    mcp_private_origins: tuple[str, ...] = Field(default=(), max_length=32)
    auth_enabled: bool = True

    @model_validator(mode="after")
    def validate_mcp_private_origins(self) -> Self:
        for origin in self.mcp_private_origins:
            private_mcp_origin(origin)
        return self


class LlmConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "demo"
    model: str = "chatwaifu-demo"
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    demo_chunk_delay_ms: int = Field(default=25, ge=0, le=1000)


class TtsWorkerEndpointConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    token: SecretStr | None = None
    display_name: str
    model: str
    languages: list[str] = Field(min_length=1, max_length=32)
    supports_voice_cloning: bool = False
    supports_style: bool = False
    supports_speed: bool = True
    supports_pitch: bool = False
    native_streaming: bool = False


class TtsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    default_provider: str = "qwen3_tts_mlx"
    provider: str | None = None
    voice: str = "Tingting"
    sample_rate: int = Field(default=24_000, ge=8_000, le=48_000)
    rate: int = Field(default=190, ge=80, le=500)
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    worker_url: str = "http://127.0.0.1:8767"
    worker_token: SecretStr | None = None
    workers: dict[str, TtsWorkerEndpointConfig] = Field(
        default_factory=lambda: {
            "qwen3_tts_mlx": TtsWorkerEndpointConfig(
                url="http://127.0.0.1:8767",
                display_name="Qwen3-TTS · MLX",
                model="Qwen3-TTS-12Hz-0.6B-Base-8bit",
                languages=["zh", "ja", "en"],
                supports_voice_cloning=True,
                supports_style=False,
                supports_speed=False,
                native_streaming=True,
            ),
            "gpt_sovits": TtsWorkerEndpointConfig(
                url="http://127.0.0.1:8768",
                display_name="GPT-SoVITS",
                model="local-character-voice",
                languages=["zh", "ja", "en"],
                supports_voice_cloning=True,
                supports_style=False,
                supports_speed=False,
                native_streaming=True,
            ),
        }
    )

    @property
    def selected_provider(self) -> str:
        return self.provider or self.default_provider


class OpenAIRealtimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Explicit opt-in; never borrow a chat-model key or silently select a model.
    model: str | None = Field(default=None, min_length=1, max_length=200)
    api_key: SecretStr | None = None
    voice: str = Field(default="marin", min_length=1, max_length=100)
    transcription_model: str = Field(default="gpt-4o-mini-transcribe", min_length=1, max_length=200)
    connect_timeout_seconds: float = Field(default=15, gt=0, le=60)


class IceServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    urls: list[str] = Field(min_length=1, max_length=8)
    username: str | None = None
    credential: SecretStr | None = None

    @model_validator(mode="after")
    def validate_urls(self) -> Self:
        if any(not url.startswith(("stun:", "stuns:", "turn:", "turns:")) for url in self.urls):
            raise ValueError("ICE URLs must use stun, stuns, turn or turns")
        if any(url.startswith(("turn:", "turns:")) for url in self.urls):
            if not self.username or not self.credential or not self.credential.get_secret_value():
                raise ValueError("TURN requires username and credential")
        return self


class RealtimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    connection_mode: Literal["cascade", "cloud_realtime"] = "cascade"
    cloud_backend: Literal["fake", "openai"] | None = None
    cloud_tools_enabled: bool = False
    openai: OpenAIRealtimeConfig = OpenAIRealtimeConfig()
    input_sample_rate: int = Field(default=16_000, ge=8_000, le=48_000)
    output_sample_rate: int = Field(default=24_000, ge=8_000, le=48_000)
    vad_confidence: float = Field(default=0.7, ge=0, le=1)
    wetype_port: int | None = Field(default=None, ge=1, le=65535)
    wetype_token: SecretStr | None = None
    vad_start_ms: int = Field(default=160, ge=0, le=2_000)
    vad_stop_ms: int = Field(default=650, ge=50, le=5_000)
    pre_roll_ms: int = Field(default=320, ge=0, le=2_000)
    max_utterance_seconds: int = Field(default=30, ge=1, le=120)
    echo_enabled: bool = False
    ice_servers: list[IceServerConfig] = Field(default_factory=lambda: [], max_length=8)
    ice_transport_policy: Literal["all", "relay"] = "all"

    @model_validator(mode="after")
    def validate_cloud_backend(self) -> Self:
        if self.ice_transport_policy == "relay" and not any(
            url.startswith(("turn:", "turns:"))
            for server in self.ice_servers
            for url in server.urls
        ):
            raise ValueError("relay policy requires a TURN server")
        if self.connection_mode == "cloud_realtime":
            if self.cloud_backend is None:
                raise ValueError("cloud_backend must be explicitly set to 'fake' or 'openai'")
            if self.cloud_backend == "openai":
                if not self.openai.model or not self.openai.model.strip():
                    raise ValueError("realtime.openai.model must be explicitly configured")
                if not self.openai.api_key or not self.openai.api_key.get_secret_value().strip():
                    raise ValueError("realtime.openai.api_key must be configured on the server")
        return self


class SttConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "disabled"
    worker_url: str = "http://127.0.0.1:8766"
    worker_token: SecretStr | None = None
    # ``auto`` is normalized to ``None`` at the STT domain boundary so local
    # engines can identify Chinese, Japanese, or English without a hard-coded
    # language hint.
    language: str = Field(default="auto", min_length=2, max_length=32)
    timeout_seconds: float = Field(default=60.0, gt=0, le=300)


class PublicWebConfig(BaseModel):
    """Optional external discovery/read adapters for public web skills."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Trusted host opt-in for current QQ owner requests; never grants group tools.
    qq_owner_reads_enabled: bool = False

    search_provider: Literal["duckduckgo_lite", "firecrawl", "searxng", "so360", "jina_sogou"] = (
        "duckduckgo_lite"
    )
    reader_provider: Literal["builtin", "jina", "firecrawl", "crawl4ai"] = "builtin"
    firecrawl_endpoint: str = "https://api.firecrawl.dev"
    firecrawl_api_key: SecretStr | None = None
    # Firecrawl currently exposes a bounded anonymous trial path. Keep it
    # opt-in because it has no tenant quota or billing guarantees.
    firecrawl_allow_anonymous: bool = False
    jina_endpoint: str = "https://r.jina.ai"
    jina_api_key: SecretStr | None = None
    so360_endpoint: str = "https://www.so.com"
    # Local companion services stay on loopback and are reached through their
    # narrow HTTP adapters; their SDKs and browser dependencies stay outside Runtime.
    searxng_endpoint: str = "http://127.0.0.1:8080"
    crawl4ai_endpoint: str = "http://127.0.0.1:11235"
    crawl4ai_api_token: SecretStr | None = None
    # Explicitly recover service/network failures with one pinned HTML/text read.
    # PDF, auth, rate-limit and source validation failures never use this path.
    crawl4ai_builtin_fallback: bool = False
    timeout_seconds: float = Field(default=25.0, gt=0, le=120)

    @model_validator(mode="after")
    def validate_provider_origins(self) -> Self:
        for name, endpoint in (
            ("firecrawl_endpoint", self.firecrawl_endpoint),
            ("jina_endpoint", self.jina_endpoint),
            ("so360_endpoint", self.so360_endpoint),
        ):
            parsed = urlsplit(endpoint)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port not in {None, 443}
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"{name} must be an HTTPS origin without path or credentials")
        for name, endpoint in (
            ("searxng_endpoint", self.searxng_endpoint),
            ("crawl4ai_endpoint", self.crawl4ai_endpoint),
        ):
            parsed = urlsplit(endpoint)
            try:
                port = parsed.port
            except ValueError as error:
                raise ValueError(f"{name} must use a valid loopback service port") from error
            hostname = parsed.hostname or ""
            try:
                loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = hostname.lower().rstrip(".") == "localhost"
            if (
                parsed.scheme not in {"http", "https"}
                or not hostname
                or not loopback
                or parsed.username is not None
                or parsed.password is not None
                or (port is not None and not 1 <= port <= 65_535)
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"{name} must be a loopback HTTP origin without credentials")
        return self


class PersonalAssistantConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    google_client_id: str = ""
    google_client_secret: SecretStr | None = None
    google_oauth_https_origin: str | None = None
    google_proxy_url: str | None = None
    device_allow_direct_loopback: bool = False

    @model_validator(mode="after")
    def validate_oauth_origin(self) -> Self:
        value = self.google_oauth_https_origin
        if value is not None:
            parsed = urlsplit(value)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.port == 0
            ):
                raise ValueError("Google OAuth origin must be an exact HTTPS origin without path")
        if self.google_proxy_url is not None:
            try:
                proxy = urlsplit(self.google_proxy_url)
                hostname = proxy.hostname or ""
                try:
                    loopback = ipaddress.ip_address(hostname).is_loopback
                except ValueError:
                    loopback = hostname.lower().rstrip(".") == "localhost"
                valid = (
                    proxy.scheme in {"http", "https"}
                    and loopback
                    and proxy.username is None
                    and proxy.password is None
                    and (proxy.port is None or 1 <= proxy.port <= 65535)
                    and proxy.path in {"", "/"}
                    and not proxy.query
                    and not proxy.fragment
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("Google proxy must be a loopback HTTP origin without credentials")
        return self


class KnowledgeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = False
    local_only: bool = False
    # Returning personal excerpts over a messenger is distinct from viewing them locally.
    allow_owner_channel_lookup: bool = False
    neo4j_uri: str = "bolt://127.0.0.1:17688"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr | None = None
    history_daily_limit: int = Field(default=100, ge=0, le=10000)
    history_enabled: bool = True
    viewer_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    web_dir: Path | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CHATWAIFU_",
        env_nested_delimiter="__",
        extra="ignore",
        frozen=True,
    )

    environment: str = "development"
    log_level: str = "INFO"
    config_dir: Path = Path(".local/config")
    data_dir: Path = Path(".local/data")
    characters_dir: Path = PROJECT_ROOT / "characters"
    skills_dir: Path = PROJECT_ROOT / "skills"
    runtime: RuntimeConfig = RuntimeConfig()
    storage: StorageConfig = StorageConfig()
    channel_credential_backend: Literal["keyring", "encrypted_file"] = "keyring"
    privacy: PrivacyConfig = PrivacyConfig()
    security: SecurityConfig = SecurityConfig()
    personal_assistant: PersonalAssistantConfig = PersonalAssistantConfig()
    knowledge: KnowledgeConfig = KnowledgeConfig()
    home_assistant: HomeAssistantConfig = HomeAssistantConfig()
    llm: LlmConfig = LlmConfig()
    tts: TtsConfig = TtsConfig()
    realtime: RealtimeConfig = RealtimeConfig()
    stt: SttConfig = SttConfig()
    public_web: PublicWebConfig = PublicWebConfig()
    group_discussion: GroupDiscussionConfig = GroupDiscussionConfig()

    @model_validator(mode="after")
    def validate_local_bind(self) -> Self:
        if self.runtime.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("basic demo Runtime must bind to a loopback address")
        if self.storage.kind != "sqlite":
            raise ValueError("basic demo supports only SQLite persistence")
        return self

    @property
    def database_path(self) -> Path:
        return self.storage.database_path or self.data_dir / "chatwaifu.db"

    def public_dict(self) -> dict[str, object]:
        public = self.model_dump(
            mode="json",
            exclude={"security", "llm", "stt", "tts", "realtime", "public_web", "home_assistant"},
        )
        public["runtime"] = self.runtime.model_dump(mode="json", exclude={"web_client_dir"})
        public["knowledge"] = self.knowledge.model_dump(
            mode="json", exclude={"neo4j_password", "web_dir"}
        )
        public["llm"] = self.llm.model_dump(mode="json", exclude={"api_key"})
        public["stt"] = self.stt.model_dump(mode="json", exclude={"worker_token"})
        public["tts"] = self.tts.model_dump(mode="json", exclude={"worker_token"})
        public["realtime"] = self.realtime.model_dump(
            mode="json",
            exclude={
                "openai": {"api_key"},
                "ice_servers": {"__all__": {"credential"}},
                "wetype_token": True,
            },
        )
        public["public_web"] = self.public_web.model_dump(
            mode="json", exclude={"firecrawl_api_key", "jina_api_key", "crawl4ai_api_token"}
        )
        return public


def load_settings(config_path: Path | None = None, env_path: Path | None = None) -> Settings:
    path = config_path or DEFAULT_CONFIG_PATH
    data: dict[str, object] = {}
    if path.exists():
        with path.open("rb") as config_file:
            loaded = tomllib.load(config_file)
        data = deepcopy(loaded)
    dotenv = dotenv_values(env_path or PROJECT_ROOT / ".env")
    _merge_environment(data, {key: value for key, value in dotenv.items() if value is not None})
    _merge_environment(data, os.environ)
    return Settings.model_validate(data)


def _merge_environment(data: dict[str, object], environment: Mapping[str, str]) -> None:
    prefix = "CHATWAIFU_"
    aliases = {
        "CONFIG_DIR": ["config_dir"],
        "DATA_DIR": ["data_dir"],
        "ENVIRONMENT": ["environment"],
        "LOG_LEVEL": ["log_level"],
    }
    for name, raw_value in environment.items():
        if not name.startswith(prefix):
            continue
        suffix = name[len(prefix) :]
        path = aliases.get(suffix, [part.lower() for part in suffix.split("__")])
        _set_nested(data, path, _parse_env_value(raw_value))


def _set_nested(target: dict[str, object], path: list[str], value: object) -> None:
    cursor = target
    for part in path[:-1]:
        child_object = cursor.get(part)
        if isinstance(child_object, dict):
            child = cast(dict[str, object], child_object)
        else:
            child = {}
            cursor[part] = child
        cursor = child
    cursor[path[-1]] = value


def _parse_env_value(value: str) -> object:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value
