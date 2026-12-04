"""Runtime configuration for Open Source Clipper.

Every setting can be supplied through an environment variable (or a ``.env``
file in the current working directory / project root). See ``.env.example``
for the full list. Paths are resolved relative to the current working
directory unless they are absolute.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Known clip-picker providers (see clipper/llm.py for the registry).
# ``auto`` is accepted by the CLI and resolved before validation: GLM when
# GLM_API_KEY and GLM_BASE_URL are set, otherwise the offline heuristic picker.
# With neither PROVIDER nor CLIPPER_AI_PROVIDER set, the default stays Ollama.
PROVIDER_NAMES = ("ollama", "claude", "gemini", "glm", "nebius", "openai", "heuristic")
PROVIDER_CHOICES = ("auto",) + PROVIDER_NAMES
# Cloud providers that need an API key. Without one, startup falls back to heuristic.
KEYED_PROVIDERS = ("claude", "gemini", "glm", "nebius", "openai")
# Age buckets accepted by Qloo's signal.demographics.age (Insights API reference, Oct 2026).
AUDIENCE_AGES = ("24_and_younger", "25_to_29", "30_to_34", "35_to_44", "45_to_54", "55_and_older",
                 "35_and_younger", "36_to_55")


def load_dotenv(path: str | os.PathLike | None = None) -> None:
    """Minimal ``.env`` loader (KEY=VALUE lines). Existing env vars win."""
    candidates = [Path(path)] if path else [Path.cwd() / ".env", PROJECT_ROOT / ".env"]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if value[:1] in {'"', "'"} and value[-1:] == value[:1] and len(value) >= 2:
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].split("\t#", 1)[0].strip()
            if key and key not in os.environ:
                os.environ[key] = value
        break


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or not value.strip() else value.strip()


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return list(default)
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return items or list(default)


def _env_path(name: str, default: str) -> str:
    value = os.path.expanduser(_env(name, default))
    return os.path.normpath(os.path.abspath(value))


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError as e:
        raise ValueError(f"{name} must be a number") from e


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError as e:
        raise ValueError(f"{name} must be an integer") from e


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, "1" if default else "0").lower() in {"1", "true", "yes", "on"}


def _first_env(*names: str) -> str | None:
    """First non-blank environment variable among ``names`` (leftmost wins)."""
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def _clippay_flag() -> str:
    """``auto`` when unset: on only if sandbox client id and secret are both set."""
    raw = os.environ.get("CLIPPAY_ENABLED")
    if raw is None or not raw.strip():
        return "auto"
    return "on" if raw.strip().lower() in {"1", "true", "yes", "on"} else "off"


def _money_env(name: str, default: str) -> str:
    raw = _env(name, default)
    try:
        amount = Decimal(raw)
    except InvalidOperation as e:
        raise ValueError(f"{name} must be a money amount") from e
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{name} must be zero or positive")
    return format(amount.quantize(Decimal("0.01")), "f")


def choose_ai_provider(glm_ready: bool) -> str:
    """Resolve the picker from ``PROVIDER`` or ``CLIPPER_AI_PROVIDER``.

    ``PROVIDER`` wins when both are set. With neither variable set, the default
    is Ollama. ``auto`` means GLM when ``GLM_API_KEY`` and ``GLM_BASE_URL`` are
    set, otherwise the offline heuristic.
    """
    raw = _first_env("PROVIDER", "CLIPPER_AI_PROVIDER")
    if raw is None:
        return "ollama"
    raw = raw.lower()
    if raw == "auto":
        return "glm" if glm_ready else "heuristic"
    return raw


@dataclass
class Settings:
    # AI provider used for clip selection and caption writing.
    ai_provider: str = "ollama"                 # ollama | glm | claude | gemini | nebius | openai | heuristic
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b"
    claude_api_key: str = ""
    claude_model: str = "claude-sonnet-4-5"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"

    # GLM (OpenAI-compatible). Optional; Ollama remains the default provider.
    # GLM_BASE_URL has no built-in host.
    glm_api_key: str = ""
    glm_base_url: str = ""
    glm_model: str = "GLM-5.3-Flash-EXL3"
    glm_max_tokens: int = 1024                                           # modest cap; the client clamps further

    # Nebius Token Factory (OpenAI-compatible) running NVIDIA Nemotron open models.
    # IDs checked against the public catalog (tokenfactory.nebius.com/model-catalog.md, Oct 2026).
    # Nano is listed in eu-north1 (global base URL). Ultra and Super are listed in us-central1,
    # so the critic defaults to that regional host. Override with NEBIUS_* if the catalog moves.
    nebius_api_key: str = ""
    nebius_base_url: str = "https://api.tokenfactory.nebius.com/v1"
    nebius_model: str = "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B"        # single-pass picks + captions
    nebius_proposer_model: str = ""                                      # "" = nebius_model
    nebius_critic_model: str = "nvidia/Nemotron-3-Ultra-550b-a55b"
    nebius_critic_fallback_models: list[str] = field(
        default_factory=lambda: ["nvidia/nemotron-3-super-120b-a12b"])
    nebius_critic_base_url: str = "https://api.tokenfactory.us-central1.nebius.com/v1"
    nebius_extra_body: str = ""                                          # optional JSON merged into requests
    nebius_max_tokens: int = 4096

    # Generic OpenAI-compatible endpoint (any vendor; keeps the provider layer pluggable).
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = ""

    # Clip picker strategy: "single" (one LLM pass) or "agentic" (propose -> critique/re-rank).
    picker: str = "single"

    # Optional Tavily web search to fact-check / enrich clip titles.
    tavily_api_key: str = ""
    tavily_base_url: str = "https://api.tavily.com"
    tavily_enrich: bool = False

    # Qloo audience-fit re-ranking (needs QLOO_API_KEY; does nothing without it).
    qloo_api_key: str = ""
    qloo_base_url: str = "https://hackathon.api.qloo.com"
    qloo_cache_dir_override: str = ""                                    # "" = <work_dir>/qloo_cache
    audience_fit: bool = False
    audience_age: str = ""                                               # e.g. 35_and_younger
    audience_gender: str = ""                                            # male | female
    audience_ids: list[str] = field(default_factory=list)                # Qloo urn:audience:... IDs
    audience_location: str = ""                                          # e.g. "Los Angeles"
    audience_weight: float = 0.6                                         # 0..1 share of Qloo score in ranking
    entity_extractor: str = "auto"                                       # auto | llm | heuristic

    # Transcription
    transcriber: str = "whisper"                # whisper | sidecar (reuse <video>.srt; tests/CI)
    whisper_model: str = "medium"               # tiny | base | small | medium | large-v3
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"

    # Clip policy
    min_clip_seconds: float = 30.0
    max_clip_seconds: float = 60.0
    max_clips: int = 0                          # 0 = use duration-based target
    burn_captions: bool = True
    video_width: int = 1920
    video_height: int = 1080

    # Chunked selection for long transcripts
    chunk_size: int = 400
    chunk_overlap: int = 20
    dedup_tolerance_secs: float = 5.0

    # Output
    output_dir: str = "./clips"
    work_dir: str = "./work"
    source_tag: str = "clipper"
    description_max_chars: int = 280
    fallback_hashtags: list[str] = field(default_factory=lambda: ["#shorts", "#clips", "#video"])

    # Optional per-platform rotation values written into the sidecar JSON.
    pinterest_boards: list[str] = field(default_factory=lambda: ["Clips"])
    threads_topics: list[str] = field(default_factory=lambda: ["Video"])
    reddit_subreddits: list[str] = field(default_factory=lambda: ["videos"])

    # yt-dlp
    ytdlp_bin: str = "yt-dlp"
    ytdlp_cookies_browser: str = ""             # e.g. "chrome" or "firefox"; empty = no cookies
    ytdlp_extra_args: str = ""

    # Public hosted demo (PUBLIC_DEMO=1). Off by default: local behaviour is unchanged.
    # When on: uploads only (no URL/YouTube download, no browser cookies), small
    # upload/duration caps, CPU-friendly whisper models, hosted AI picker.
    public_demo: bool = False
    demo_max_upload_mb: int = 100
    demo_max_video_seconds: float = 600.0
    demo_max_queued_jobs: int = 3
    demo_retention_minutes: int = 60
    demo_whisper_models: list[str] = field(default_factory=lambda: ["tiny", "base"])

    # ClipPay (PayPal sandbox). Off unless both a client id and a secret are set
    # and PAYPAL_ENV is sandbox. CLIPPAY_ENABLED=0 forces it off even with keys.
    paypal_client_id: str = ""
    paypal_secret: str = field(default="", repr=False)
    paypal_env: str = "sandbox"
    paypal_webhook_id: str = ""
    paypal_currency: str = "USD"
    clippay_flag: str = "auto"                                  # auto | on | off
    clippay_base: str = "1.00"
    clippay_per_minute: str = "0.25"
    clippay_per_clip: str = "0.50"
    clippay_minimum: str = "1.00"
    clippay_maximum: str = "25.00"
    clippay_public_base_url: str = ""
    clippay_watermark_text: str = ""                            # empty = no watermark on the render
    # Creator payouts. Sandbox only, and only to emails on PAYPAL_PAYOUT_ALLOWLIST.
    paypal_payout_allowlist: list[str] = field(default_factory=list)
    paypal_payout_max: str = "1.00"

    @property
    def rotation_state_file(self) -> str:
        return os.environ.get("CLIPPER_ROTATION_STATE_FILE") or os.path.join(self.work_dir, "state.json")

    @property
    def qloo_cache_dir(self) -> str:
        return self.qloo_cache_dir_override or os.path.join(self.work_dir, "qloo_cache")

    @property
    def paypal_enabled(self) -> bool:
        """True only for a sandbox client id + secret, unless CLIPPAY_ENABLED forces it off."""
        if self.clippay_flag == "off":
            return False
        if (self.paypal_env or "").lower() != "sandbox":
            return False
        return bool(self.paypal_client_id and self.paypal_secret)

    def paypal_warning(self) -> str | None:
        """Why ClipPay stayed off, when the env looks like a misconfigured attempt."""
        if self.paypal_enabled or self.clippay_flag == "off":
            return None
        if self.paypal_client_id and self.paypal_secret and (self.paypal_env or "").lower() != "sandbox":
            return "PAYPAL_ENV must be sandbox. ClipPay will not charge and will not call the live API."
        if self.clippay_flag == "on" and not (self.paypal_client_id and self.paypal_secret):
            return ("CLIPPAY_ENABLED is on but PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET "
                    "(or PAYPAL_SECRET) are missing. ClipPay stays off.")
        return None

    @property
    def payouts_enabled(self) -> bool:
        """Sandbox creator payouts: keys set, allowlist non-empty, cap at least 0.01."""
        if (self.paypal_env or "").lower() != "sandbox":
            return False
        if not (self.paypal_client_id and self.paypal_secret and self.paypal_payout_allowlist):
            return False
        try:
            return Decimal(self.paypal_payout_max) >= Decimal("0.01")
        except InvalidOperation:
            return False

    @property
    def pending_dir(self) -> str:
        return os.path.join(self.work_dir, "pending")

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        d = cls()
        glm_api_key = _env("GLM_API_KEY", "")
        glm_base_url = _env("GLM_BASE_URL", d.glm_base_url).rstrip("/")
        settings = cls(
            ai_provider=choose_ai_provider(bool(glm_api_key and glm_base_url)),
            ollama_host=_env("OLLAMA_HOST", d.ollama_host).rstrip("/"),
            ollama_model=_env("CLIPPER_OLLAMA_MODEL", d.ollama_model),
            claude_api_key=_env("ANTHROPIC_API_KEY", ""),
            claude_model=_env("CLIPPER_CLAUDE_MODEL", d.claude_model),
            gemini_api_key=_env("GEMINI_API_KEY", ""),
            gemini_model=_env("CLIPPER_GEMINI_MODEL", d.gemini_model),
            glm_api_key=glm_api_key,
            glm_base_url=glm_base_url,
            glm_model=_env("GLM_MODEL", d.glm_model),
            glm_max_tokens=_env_int("GLM_MAX_TOKENS", d.glm_max_tokens),
            nebius_api_key=_env("NEBIUS_API_KEY", ""),
            nebius_base_url=_env("NEBIUS_BASE_URL", d.nebius_base_url).rstrip("/"),
            nebius_model=_env("NEBIUS_MODEL", d.nebius_model),
            nebius_proposer_model=_env("NEBIUS_PROPOSER_MODEL", ""),
            nebius_critic_model=_env("NEBIUS_CRITIC_MODEL", d.nebius_critic_model),
            nebius_critic_fallback_models=_env_list("NEBIUS_CRITIC_FALLBACK_MODELS",
                                                    d.nebius_critic_fallback_models),
            nebius_critic_base_url=_env("NEBIUS_CRITIC_BASE_URL", d.nebius_critic_base_url).rstrip("/"),
            nebius_extra_body=_env("NEBIUS_EXTRA_BODY", ""),
            nebius_max_tokens=_env_int("NEBIUS_MAX_TOKENS", d.nebius_max_tokens),
            openai_api_key=_env("CLIPPER_OPENAI_API_KEY", _env("OPENAI_API_KEY", "")),
            openai_base_url=_env("CLIPPER_OPENAI_BASE_URL", d.openai_base_url).rstrip("/"),
            openai_model=_env("CLIPPER_OPENAI_MODEL", ""),
            picker=_env("CLIPPER_PICKER", d.picker).lower(),
            tavily_api_key=_env("TAVILY_API_KEY", ""),
            tavily_base_url=_env("TAVILY_BASE_URL", d.tavily_base_url).rstrip("/"),
            tavily_enrich=_env_bool("CLIPPER_TAVILY_ENRICH", d.tavily_enrich),
            qloo_api_key=_env("QLOO_API_KEY", ""),
            qloo_base_url=_env("QLOO_BASE_URL", d.qloo_base_url).rstrip("/"),
            qloo_cache_dir_override=_env("CLIPPER_QLOO_CACHE_DIR", ""),
            audience_fit=_env_bool("CLIPPER_AUDIENCE_FIT", d.audience_fit),
            audience_age=_env("CLIPPER_AUDIENCE_AGE", ""),
            audience_gender=_env("CLIPPER_AUDIENCE_GENDER", "").lower(),
            audience_ids=_env_list("CLIPPER_AUDIENCE_IDS", []),
            audience_location=_env("CLIPPER_AUDIENCE_LOCATION", ""),
            audience_weight=_env_float("CLIPPER_AUDIENCE_WEIGHT", d.audience_weight),
            entity_extractor=_env("CLIPPER_ENTITY_EXTRACTOR", d.entity_extractor).lower(),
            whisper_model=_env("CLIPPER_WHISPER_MODEL", d.whisper_model),
            whisper_device=_env("CLIPPER_WHISPER_DEVICE", d.whisper_device),
            whisper_compute_type=_env("CLIPPER_WHISPER_COMPUTE_TYPE", d.whisper_compute_type),
            min_clip_seconds=_env_float("CLIPPER_MIN_CLIP_SECONDS", d.min_clip_seconds),
            max_clip_seconds=_env_float("CLIPPER_MAX_CLIP_SECONDS", d.max_clip_seconds),
            max_clips=_env_int("CLIPPER_MAX_CLIPS", d.max_clips),
            burn_captions=_env_bool("CLIPPER_BURN_CAPTIONS", d.burn_captions),
            video_width=_env_int("CLIPPER_VIDEO_WIDTH", d.video_width),
            video_height=_env_int("CLIPPER_VIDEO_HEIGHT", d.video_height),
            chunk_size=_env_int("CLIPPER_CHUNK_SIZE", d.chunk_size),
            chunk_overlap=_env_int("CLIPPER_CHUNK_OVERLAP", d.chunk_overlap),
            dedup_tolerance_secs=_env_float("CLIPPER_DEDUP_TOLERANCE_SECS", d.dedup_tolerance_secs),
            output_dir=_env_path("CLIPPER_OUTPUT_DIR", d.output_dir),
            work_dir=_env_path("CLIPPER_WORK_DIR", d.work_dir),
            source_tag=_env("CLIPPER_SOURCE_TAG", d.source_tag),
            description_max_chars=_env_int("CLIPPER_DESCRIPTION_MAX_CHARS", d.description_max_chars),
            fallback_hashtags=_env_list("CLIPPER_FALLBACK_HASHTAGS", d.fallback_hashtags),
            pinterest_boards=_env_list("CLIPPER_PINTEREST_BOARDS", d.pinterest_boards),
            threads_topics=_env_list("CLIPPER_THREADS_TOPICS", d.threads_topics),
            reddit_subreddits=_env_list("CLIPPER_REDDIT_SUBREDDITS", d.reddit_subreddits),
            ytdlp_bin=_env("CLIPPER_YTDLP_BIN", d.ytdlp_bin),
            ytdlp_cookies_browser=_env("CLIPPER_YTDLP_COOKIES_BROWSER", ""),
            ytdlp_extra_args=_env("CLIPPER_YTDLP_EXTRA_ARGS", ""),
            transcriber=_env("CLIPPER_TRANSCRIBER", d.transcriber).lower(),
            public_demo=_env_bool("PUBLIC_DEMO", d.public_demo),
            demo_max_upload_mb=_env_int("CLIPPER_DEMO_MAX_UPLOAD_MB", d.demo_max_upload_mb),
            demo_max_video_seconds=_env_float("CLIPPER_DEMO_MAX_VIDEO_SECONDS", d.demo_max_video_seconds),
            demo_max_queued_jobs=_env_int("CLIPPER_DEMO_MAX_QUEUED_JOBS", d.demo_max_queued_jobs),
            demo_retention_minutes=_env_int("CLIPPER_DEMO_RETENTION_MINUTES", d.demo_retention_minutes),
            demo_whisper_models=_env_list("CLIPPER_DEMO_WHISPER_MODELS", d.demo_whisper_models),
            paypal_client_id=_env("PAYPAL_CLIENT_ID", ""),
            paypal_secret=_first_env("PAYPAL_CLIENT_SECRET", "PAYPAL_SECRET") or "",
            paypal_env=_env("PAYPAL_ENV", d.paypal_env).lower(),
            paypal_webhook_id=_env("PAYPAL_WEBHOOK_ID", ""),
            paypal_currency=_env("PAYPAL_CURRENCY", d.paypal_currency).upper(),
            clippay_flag=_clippay_flag(),
            clippay_base=_money_env("CLIPPAY_BASE", d.clippay_base),
            clippay_per_minute=_money_env("CLIPPAY_PER_MINUTE", d.clippay_per_minute),
            clippay_per_clip=_money_env("CLIPPAY_PER_CLIP", d.clippay_per_clip),
            clippay_minimum=_money_env("CLIPPAY_MIN", d.clippay_minimum),
            clippay_maximum=_money_env("CLIPPAY_MAX", d.clippay_maximum),
            clippay_public_base_url=_env("CLIPPAY_PUBLIC_BASE_URL", "").rstrip("/"),
            paypal_payout_allowlist=[item.lower() for item in _env_list("PAYPAL_PAYOUT_ALLOWLIST", [])],
            paypal_payout_max=_money_env("PAYPAL_PAYOUT_MAX", d.paypal_payout_max),
        )
        if settings.public_demo:
            return settings.apply_public_demo()
        return settings.normalized()

    def hosted_provider(self) -> str:
        """Best picker for a hosted demo: GLM, Nebius, Gemini, Claude, OpenAI-compatible, else heuristic."""
        if self.glm_api_key and self.glm_base_url:
            return "glm"
        if self.nebius_api_key:
            return "nebius"
        if self.gemini_api_key:
            return "gemini"
        if self.claude_api_key:
            return "claude"
        if self.openai_api_key and self.openai_model:
            return "openai"
        return "heuristic"

    def has_key_for(self, provider: str) -> bool:
        return {
            "ollama": True, "heuristic": True,
            "claude": bool(self.claude_api_key), "gemini": bool(self.gemini_api_key),
            "glm": bool(self.glm_api_key and self.glm_base_url),
            "nebius": bool(self.nebius_api_key),
            "openai": bool(self.openai_api_key and self.openai_model),
        }.get(provider, False)

    def normalized(self) -> "Settings":
        """Resolve ``auto`` and drop a keyed provider that has no key down to the heuristic.

        Local Ollama is unchanged. Public-demo hardening is :meth:`apply_public_demo`, which
        may still promote an unset Ollama default to whichever hosted key is present.
        """
        name = self.ai_provider
        if name == "auto":
            name = "glm" if self.has_key_for("glm") else "heuristic"
        elif name in KEYED_PROVIDERS and not self.has_key_for(name):
            name = "heuristic"
        if name == self.ai_provider:
            return self
        return self.update(ai_provider=name)

    def apply_public_demo(self) -> "Settings":
        """Return a copy hardened for a public demo (no downloads/cookies, CPU models, hosted AI)."""
        provider = self.ai_provider
        if provider == "ollama" or not self.has_key_for(provider):
            provider = self.hosted_provider()
        whisper = self.whisper_model if self.whisper_model in self.demo_whisper_models else self.demo_whisper_models[0]
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        data.update(ai_provider=provider, whisper_model=whisper, ytdlp_cookies_browser="", ytdlp_extra_args="")
        # Public demo never talks to the live PayPal API. A non-sandbox env drops the
        # keys so live credentials are not sent to sandbox or anywhere else.
        if (self.paypal_env or "").lower() != "sandbox":
            data.update(paypal_env="sandbox", paypal_client_id="", paypal_secret="", clippay_flag="off")
        else:
            data["paypal_env"] = "sandbox"
        try:
            cap = min(Decimal(str(self.paypal_payout_max)), Decimal("1.00"))
        except InvalidOperation:
            cap = Decimal("1.00")
        if cap < 0:
            cap = Decimal("0.00")
        data["paypal_payout_max"] = format(cap.quantize(Decimal("0.01")), "f")
        data["paypal_payout_allowlist"] = [item.lower() for item in self.paypal_payout_allowlist]
        return Settings(**data)

    def update(self, **overrides) -> "Settings":
        """Return a copy with the given (non-None) overrides applied."""
        known = {f.name for f in fields(self)}
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        for key, value in overrides.items():
            if key not in known:
                raise KeyError(f"unknown setting: {key}")
            if value is not None:
                data[key] = value
        return Settings(**data)

    def validate(self) -> None:
        if self.ai_provider not in (*PROVIDER_NAMES, "auto"):
            raise ValueError(f"unsupported AI provider: {self.ai_provider!r}")
        if self.picker not in {"single", "agentic"}:
            raise ValueError(f"unsupported picker: {self.picker!r} (use single or agentic)")
        if self.entity_extractor not in {"auto", "llm", "heuristic"}:
            raise ValueError(f"unsupported entity extractor: {self.entity_extractor!r}")
        if not 0.0 <= self.audience_weight <= 1.0:
            raise ValueError("audience_weight must be between 0 and 1")
        if self.audience_fit:
            if not self.qloo_api_key:
                raise ValueError("Audience fit needs a Qloo API key (QLOO_API_KEY); it has no offline fallback")
            if self.audience_age and self.audience_age not in AUDIENCE_AGES:
                raise ValueError(f"audience age must be one of: {', '.join(AUDIENCE_AGES)}")
            if self.audience_gender and self.audience_gender not in {"male", "female"}:
                raise ValueError("audience gender must be male or female")
            if not (self.audience_age or self.audience_gender or self.audience_ids or self.audience_location):
                raise ValueError("Pick at least one audience signal (age, gender, audience or location)")
        if self.transcriber not in {"whisper", "sidecar"}:
            raise ValueError(f"unsupported transcriber: {self.transcriber!r}")
        if self.public_demo:
            if self.ai_provider == "ollama":
                raise ValueError("Ollama is not available in the public demo")
            if self.whisper_model not in self.demo_whisper_models:
                raise ValueError(f"the public demo only offers whisper models: {', '.join(self.demo_whisper_models)}")
            if self.ytdlp_cookies_browser:
                raise ValueError("browser cookies are disabled in the public demo")
        if not (0 < self.min_clip_seconds < self.max_clip_seconds):
            raise ValueError("min_clip_seconds must be > 0 and < max_clip_seconds")
        if self.max_clips < 0:
            raise ValueError("max_clips must be >= 0")
        if self.clippay_flag not in {"auto", "on", "off"}:
            raise ValueError("clippay_flag must be auto, on, or off")
        if not self.paypal_currency.isalpha() or len(self.paypal_currency) != 3:
            raise ValueError("paypal currency must be a 3-letter code")
        for name in ("clippay_base", "clippay_per_minute", "clippay_per_clip", "clippay_minimum",
                     "clippay_maximum", "paypal_payout_max"):
            try:
                amount = Decimal(getattr(self, name))
            except InvalidOperation as e:
                raise ValueError(f"{name} must be a money amount") from e
            if not amount.is_finite() or amount < 0:
                raise ValueError(f"{name} must be zero or positive")
        if Decimal(self.clippay_minimum) > Decimal(self.clippay_maximum):
            raise ValueError("clippay minimum cannot exceed maximum")


# Active settings used by the pipeline. Replace via ``clipper.pipeline.configure``.
settings = Settings.from_env()
