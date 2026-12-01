from email_mcp.providers.base import ApiError, Provider
from email_mcp.providers.google import GoogleProvider
from email_mcp.providers.microsoft import MicrosoftProvider

PROVIDERS: dict[str, Provider] = {p.key: p for p in (MicrosoftProvider(), GoogleProvider())}


def get_provider(key: str) -> Provider:
    try:
        return PROVIDERS[key]
    except KeyError:
        raise ValueError(f"Unknown provider {key!r}; expected one of {', '.join(PROVIDERS)}") from None


__all__ = ["ApiError", "Provider", "PROVIDERS", "get_provider"]
