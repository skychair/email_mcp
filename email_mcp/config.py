"""Configuration loaded from the ``exports`` file and the process environment.

The ``exports`` file is a plain shell file (``export KEY=value`` lines) so it can
either be ``source``d by a shell or read directly by the app. Values already set
in the process environment take precedence over the file.
"""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXPORTS = PROJECT_ROOT / "exports"


# Values shipped in exports.example; treat them as "not configured".
PLACEHOLDER_VALUES = {
    "00000000-0000-0000-0000-000000000000",
    "1234567890-abcdefg.apps.googleusercontent.com",
    "GOCSPX-xxxxxxxxxxxxxxxxxxxxxxxx",
}

# Microsoft first-party "public client" that any user can sign into interactively
# without registering their own app. This is the client the official Microsoft
# Graph CLI / PowerShell SDK use; it is a public client (no secret) that allows
# loopback redirects, so you just log in as a regular user and we capture the
# tokens. Used automatically when MS_CLIENT_ID is left blank in exports.
MS_PUBLIC_CLIENT_ID = "14d82eec-204b-4c2f-b7e8-296a70dab67e"


def is_real(value: str) -> bool:
    """True if a credential is set and isn't the exports.example placeholder."""
    return bool(value) and value not in PLACEHOLDER_VALUES


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


def parse_exports(path: str | os.PathLike) -> dict[str, str]:
    """Parse a shell ``exports`` file into a dict without executing it."""
    values: dict[str, str] = {}
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.isidentifier():
            continue
        try:
            parts = shlex.split(value, comments=True)
            value = parts[0] if parts else ""
        except ValueError:
            value = value.strip()
        values[key] = os.path.expandvars(os.path.expanduser(value))
    return values


def _int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc


@dataclass
class Settings:
    google_client_id: str = ""
    google_client_secret: str = ""
    ms_client_id: str = ""
    ms_client_secret: str = ""
    ms_tenant: str = "common"
    ms_shared_client: bool = False  # using the built-in public client (no registration)
    # Extra delegated Graph scopes to request at login. Empty by default so the
    # sign-in never triggers admin approval; files are read via the browser
    # session instead. Advanced users whose tenant allows it can set e.g.
    # MS_EXTRA_SCOPES="Files.Read.All Sites.Read.All" to use Graph for files.
    ms_extra_scopes: tuple[str, ...] = ()
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8750
    mcp_auth_token: str = ""
    oauth_redirect_port: int = 8765
    poll_interval: int = 300
    data_dir: Path = Path.home() / ".local" / "share" / "email_mcp"
    archive_dir: Path | None = None  # None: archiving is off
    log_level: str = "INFO"
    browser_channel: str = ""
    auth_timeout: int = 300

    @property
    def mcp_url(self) -> str:
        return f"http://{self.mcp_host}:{self.mcp_port}/mcp"

    @property
    def accounts_file(self) -> Path:
        return self.data_dir / "accounts.json"

    @property
    def profiles_dir(self) -> Path:
        return self.data_dir / "browser-profiles"

    @property
    def log_file(self) -> Path:
        return self.data_dir / "email_mcp.log"

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Settings":
        data_dir = env.get("EMAIL_MCP_DATA_DIR", "").strip()
        archive_dir = env.get("EMAIL_ARCHIVE_DIR", "").strip()
        # Fall back to the built-in public client so M365 works with no app
        # registration; an explicit MS_CLIENT_ID (not the placeholder) wins.
        ms_client_id = env.get("MS_CLIENT_ID", "").strip()
        ms_shared_client = not is_real(ms_client_id)
        if ms_shared_client:
            ms_client_id = MS_PUBLIC_CLIENT_ID
        return cls(
            google_client_id=env.get("GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=env.get("GOOGLE_CLIENT_SECRET", "").strip(),
            ms_client_id=ms_client_id,
            ms_shared_client=ms_shared_client,
            # A public client has no secret; ignore any stray MS_CLIENT_SECRET.
            ms_client_secret="" if ms_shared_client else env.get("MS_CLIENT_SECRET", "").strip(),
            ms_extra_scopes=tuple(env.get("MS_EXTRA_SCOPES", "").replace(",", " ").split()),
            ms_tenant=env.get("MS_TENANT", "").strip() or "common",
            mcp_host=env.get("MCP_HOST", "").strip() or "127.0.0.1",
            mcp_port=_int(env, "MCP_PORT", 8750),
            mcp_auth_token=env.get("MCP_AUTH_TOKEN", "").strip(),
            oauth_redirect_port=_int(env, "OAUTH_REDIRECT_PORT", 8765),
            poll_interval=max(30, _int(env, "POLL_INTERVAL_SECONDS", 300)),
            data_dir=Path(data_dir).expanduser() if data_dir else cls.data_dir,
            archive_dir=Path(archive_dir).expanduser().resolve() if archive_dir else None,
            log_level=(env.get("LOG_LEVEL", "").strip() or "INFO").upper(),
            browser_channel=env.get("PLAYWRIGHT_BROWSER_CHANNEL", "").strip(),
            auth_timeout=_int(env, "AUTH_TIMEOUT_SECONDS", 300),
        )


def load_settings(exports_path: str | os.PathLike | None = None) -> Settings:
    """Load settings from the exports file (if present) overlaid by os.environ."""
    path = Path(exports_path) if exports_path else DEFAULT_EXPORTS
    env: dict[str, str] = {}
    if path.exists():
        env.update(parse_exports(path))
    elif exports_path:
        raise ConfigError(f"exports file not found: {path}")
    env.update({k: v for k, v in os.environ.items() if v != ""})
    return Settings.from_env(env)
