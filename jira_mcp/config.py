"""Configuration loading.

The .env file is resolved relative to this source file (via ``__file__``),
never the working directory: Claude Code spawns MCP servers with an arbitrary
cwd, so a cwd-relative lookup works in manual testing and then fails silently
under Claude.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

logger = logging.getLogger(__name__)

# Path(__file__) is this file; .parent.parent walks up to the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"

REQUIRED_KEYS = ("ATLASSIAN_EMAIL", "ATLASSIAN_SITE_URL")
SHARED_TOKEN_ENV = "ATLASSIAN_API_TOKEN"
JIRA_TOKEN_ENV = "JIRA_API_TOKEN"
CONFLUENCE_TOKEN_ENV = "CONFLUENCE_API_TOKEN"
JIRA_WRITE_TOKEN_ENV = "JIRA_WRITE_API_TOKEN"
TOKEN_KEYS = (SHARED_TOKEN_ENV, JIRA_TOKEN_ENV, CONFLUENCE_TOKEN_ENV)

TEMPO_KEYS = (
    "TEMPO_WORKLOG_ENABLED",
    "TEMPO_API_TOKEN",
    "TEMPO_JIRA_SITE",
    "TEMPO_WORKLOG_PROJECTS",
    "TEMPO_TIMEZONE",
    "TEMPO_DAILY_CAP_HOURS",
    "TEMPO_DAILY_TARGET_HOURS",
    "TEMPO_WORKLOG_MARKER",
    "TEMPO_WORK_ATTRIBUTES",
    "TEMPO_WRITABLE_PAST_WEEKS",
)
# Hard ceiling for TEMPO_DAILY_CAP_HOURS; not configurable.
TEMPO_MAX_DAILY_CAP_HOURS = 10.0
# Hard ceiling for TEMPO_WRITABLE_PAST_WEEKS; not configurable.
TEMPO_MAX_PAST_WEEKS = 4


class ConfigError(Exception):
    """Raised when required configuration is missing or malformed."""


@dataclass(frozen=True)
class Site:
    # Short handle used in tool arguments and output, e.g. "acme".
    name: str
    url: str

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").lower()


class Token(NamedTuple):
    value: str
    # The env var the value came from; safe to show in diagnostics.
    source: str


@dataclass(frozen=True)
class TempoSettings:
    api_token: str
    # The Jira site Tempo is installed on.
    site: Site
    projects: frozenset[str]
    timezone: str = "Europe/Berlin"
    daily_cap_hours: float = 8.0
    daily_target_hours: float = 8.0
    # Appended to the description of every worklog the tools create; empty for
    # none, which disables updates.
    marker: str = "[cc]"
    # Work attributes (e.g. an account) set on every created worklog.
    attributes: tuple[tuple[str, str], ...] = ()
    # Whole weeks before the current one that stay writable; 0 = current week only.
    writable_past_weeks: int = 0


# frozen=True makes instances immutable — settings should never change after load.
@dataclass(frozen=True)
class Settings:
    email: str
    # The first site is the default.
    sites: tuple[Site, ...]
    cloud_id: str | None
    env_file_found: bool
    # Shared by both products unless a product-specific token is set. Scoped
    # tokens are bound to one app, so they need the product-specific variables.
    api_token: str | None = None
    jira_api_token: str | None = None
    confluence_api_token: str | None = None
    # Writes are opt-in: enabled by listing projects. A separate write token is
    # optional; without one the Jira token is used (it needs write scope then).
    jira_write_api_token: str | None = None
    jira_write_projects: frozenset[str] = frozenset()
    # Tempo worklog tools are opt-in: None unless TEMPO_WORKLOG_ENABLED=1.
    tempo: TempoSettings | None = None
    # Why the Tempo tools are off despite TEMPO_WORKLOG_ENABLED=1; a broken
    # Tempo setup must not take the Jira and Confluence tools down with it.
    tempo_error: str | None = None

    @property
    def default_site(self) -> Site:
        return self.sites[0]

    @property
    def jira_token(self) -> Token:
        return self._token(self.jira_api_token, JIRA_TOKEN_ENV, "Jira")

    @property
    def confluence_token(self) -> Token:
        return self._token(
            self.confluence_api_token, CONFLUENCE_TOKEN_ENV, "Confluence"
        )

    def _token(self, specific: str | None, specific_env: str, product: str) -> Token:
        if specific:
            return Token(specific, specific_env)
        if self.api_token:
            return Token(self.api_token, SHARED_TOKEN_ENV)
        raise ConfigError(
            f"No API token configured for {product}. Set {specific_env} (a token "
            f"scoped to {product}) or {SHARED_TOKEN_ENV} (one unscoped token for "
            f"both products) in the environment or in {ENV_FILE}."
        )

    @property
    def write_token(self) -> Token:
        """Falls back to the Jira read token, which then needs write scope."""
        if self.jira_write_api_token:
            return Token(self.jira_write_api_token, JIRA_WRITE_TOKEN_ENV)
        return self.jira_token

    @property
    def writes_enabled(self) -> bool:
        return bool(self.jira_write_projects)


def _parse_projects(raw: str) -> frozenset[str]:
    return frozenset(p.strip().upper() for p in raw.split(",") if p.strip())


def _parse_hours(key: str, raw: str | None, default: float) -> float:
    if raw is None:
        return default
    try:
        hours = float(raw.replace(",", "."))
    except ValueError:
        raise ConfigError(f"{key} must be a number of hours, got '{raw}'.") from None
    if hours <= 0:
        raise ConfigError(f"{key} must be greater than 0.")
    return hours


def _parse_attributes(raw: str) -> tuple[tuple[str, str], ...]:
    pairs: list[tuple[str, str]] = []
    for part in raw.split(","):
        if not part.strip():
            continue
        key, sep, value = part.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise ConfigError(
                f"TEMPO_WORK_ATTRIBUTES entry '{part.strip()}' is not key=value."
            )
        pairs.append((key.strip(), value.strip()))
    return tuple(pairs)


def _match_site(sites: tuple[Site, ...], ref: str) -> Site | None:
    """A site by name, hostname or URL."""
    wanted = ref.strip().lower().rstrip("/")
    host = urlsplit(wanted if "://" in wanted else f"https://{wanted}").hostname
    for site in sites:
        if wanted == site.name or host == site.host:
            return site
    return None


def parse_tempo(
    env: Mapping[str, str], sites: tuple[Site, ...]
) -> TempoSettings | None:
    """The Tempo worklog settings; None unless TEMPO_WORKLOG_ENABLED=1."""

    def optional(key: str) -> str | None:
        return env.get(key, "").strip() or None

    if optional("TEMPO_WORKLOG_ENABLED") != "1":
        return None
    token = optional("TEMPO_API_TOKEN")
    projects = _parse_projects(optional("TEMPO_WORKLOG_PROJECTS") or "")
    if not token or not projects:
        raise ConfigError(
            "TEMPO_WORKLOG_ENABLED=1 needs TEMPO_API_TOKEN (a token created in "
            "Tempo itself; an Atlassian API token does not work there) and "
            "TEMPO_WORKLOG_PROJECTS (the project keys time may be booked on)."
        )
    site_ref = optional("TEMPO_JIRA_SITE")
    site = sites[0]
    if site_ref:
        match = _match_site(sites, site_ref)
        if match is None:
            raise ConfigError(
                f"TEMPO_JIRA_SITE '{site_ref}' is not one of the sites in "
                "ATLASSIAN_SITE_URL."
            )
        site = match
    timezone = optional("TEMPO_TIMEZONE") or "Europe/Berlin"
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(
            f"TEMPO_TIMEZONE '{timezone}' is not a known timezone."
        ) from None
    cap = _parse_hours("TEMPO_DAILY_CAP_HOURS", optional("TEMPO_DAILY_CAP_HOURS"), 8.0)
    if cap > TEMPO_MAX_DAILY_CAP_HOURS:
        raise ConfigError(
            f"TEMPO_DAILY_CAP_HOURS may be at most {TEMPO_MAX_DAILY_CAP_HOURS:g}."
        )
    # Set but empty means no marker; then tool-created worklogs can't be told
    # apart from manual ones and the update tool is not offered.
    marker = env.get("TEMPO_WORKLOG_MARKER", "[cc]").strip()
    raw_weeks = optional("TEMPO_WRITABLE_PAST_WEEKS") or "0"
    if not raw_weeks.isdigit() or int(raw_weeks) > TEMPO_MAX_PAST_WEEKS:
        raise ConfigError(
            "TEMPO_WRITABLE_PAST_WEEKS must be a whole number from 0 to "
            f"{TEMPO_MAX_PAST_WEEKS}, got '{raw_weeks}'."
        )
    past_weeks = int(raw_weeks)
    return TempoSettings(
        api_token=token,
        site=site,
        projects=projects,
        timezone=timezone,
        daily_cap_hours=cap,
        daily_target_hours=_parse_hours(
            "TEMPO_DAILY_TARGET_HOURS", optional("TEMPO_DAILY_TARGET_HOURS"), 8.0
        ),
        marker=marker,
        attributes=_parse_attributes(optional("TEMPO_WORK_ATTRIBUTES") or ""),
        writable_past_weeks=past_weeks,
    )


def _normalize_site_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def parse_sites(raw: str) -> tuple[Site, ...]:
    """Parse ATLASSIAN_SITE_URL: one site URL, or several separated by commas.

    Names are derived from the hostname: "acme" for acme.atlassian.net, the
    full hostname for custom domains.
    """
    sites: list[Site] = []
    for part in raw.split(","):
        if not part.strip():
            continue
        site = Site(name="", url=_normalize_site_url(part))
        name = site.host.removesuffix(".atlassian.net")
        if not name:
            raise ConfigError(
                f"ATLASSIAN_SITE_URL entry '{part.strip()}' is not a URL."
            )
        if any(existing.name == name for existing in sites):
            raise ConfigError(f"ATLASSIAN_SITE_URL lists the site '{name}' twice.")
        sites.append(Site(name=name, url=site.url))
    if not sites:
        raise ConfigError("ATLASSIAN_SITE_URL contains no site URL.")
    return tuple(sites)


def load_settings() -> Settings:
    env_file_found = ENV_FILE.is_file()
    # Read fresh on every load and never copied into os.environ: copied values
    # would shadow later edits of the file. Real environment variables win.
    file_values = dotenv_values(ENV_FILE) if env_file_found else {}
    env = {k: v for k, v in file_values.items() if v is not None} | dict(os.environ)
    where = (
        f"Set them in the environment or in {ENV_FILE} "
        f"(.env file {'found' if env_file_found else 'NOT found'} there; "
        f"see .env.example for the template)."
    )

    def optional(key: str) -> str | None:
        return env.get(key, "").strip() or None

    missing = [key for key in REQUIRED_KEYS if not optional(key)]
    if missing:
        raise ConfigError(
            f"Missing required configuration: {', '.join(missing)}. {where}"
        )
    tokens = {key: optional(key) for key in TOKEN_KEYS}
    if not any(tokens.values()):
        raise ConfigError(
            f"No API token configured: set {SHARED_TOKEN_ENV} (one token for both "
            f"products), or {JIRA_TOKEN_ENV} and/or {CONFLUENCE_TOKEN_ENV} (scoped "
            f"tokens). {where}"
        )
    if all(tokens.values()):
        logger.warning(
            "%s is unused: %s and %s are both set and take precedence.",
            SHARED_TOKEN_ENV,
            JIRA_TOKEN_ENV,
            CONFLUENCE_TOKEN_ENV,
        )

    sites = parse_sites(env["ATLASSIAN_SITE_URL"])
    cloud_id = optional("ATLASSIAN_CLOUD_ID")
    if cloud_id and len(sites) > 1:
        raise ConfigError(
            "ATLASSIAN_CLOUD_ID identifies a single site, so it cannot be combined "
            "with several sites in ATLASSIAN_SITE_URL. Remove it; the cloud ID of "
            "each site is detected automatically."
        )

    tempo_error: str | None = None
    try:
        tempo = parse_tempo(env, sites)
    except ConfigError as exc:
        tempo, tempo_error = None, str(exc)

    return Settings(
        email=env["ATLASSIAN_EMAIL"].strip(),
        sites=sites,
        cloud_id=cloud_id,
        env_file_found=env_file_found,
        api_token=tokens[SHARED_TOKEN_ENV],
        jira_api_token=tokens[JIRA_TOKEN_ENV],
        confluence_api_token=tokens[CONFLUENCE_TOKEN_ENV],
        jira_write_api_token=optional(JIRA_WRITE_TOKEN_ENV),
        jira_write_projects=_parse_projects(optional("JIRA_WRITE_PROJECTS") or ""),
        tempo=tempo,
        tempo_error=tempo_error,
    )


def find_site(settings: Settings, ref: str) -> Site:
    """Match an explicit site reference: a site name, hostname or URL."""
    site = _match_site(settings.sites, ref)
    if site is not None:
        return site
    raise ValueError(
        f"Unknown site '{ref}'. Configured sites: {describe_sites(settings)}."
    )


def site_from_url(settings: Settings, text: str) -> Site | None:
    """The configured site a pasted URL points at; None if `text` is no URL."""
    text = text.strip()
    if not text.lower().startswith(("http://", "https://")):
        return None
    host = (urlsplit(text).hostname or "").lower()
    for site in settings.sites:
        if host == site.host:
            return site
    if len(settings.sites) == 1:
        return None
    raise ValueError(
        f"'{host}' is not a configured site ({describe_sites(settings)}). Add it "
        "to ATLASSIAN_SITE_URL to read from it."
    )


def describe_sites(settings: Settings) -> str:
    return ", ".join(f"{site.name} ({site.url})" for site in settings.sites)
