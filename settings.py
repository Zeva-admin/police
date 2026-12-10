"""Environment-backed application settings with backward-compatible defaults."""

from collections.abc import Mapping
from dataclasses import dataclass
import os


DEFAULT_CLAN_TAG = "#2GYQ8VJV2"
DEFAULT_CLAN_DISPLAY_NAME = "В.К.Л"
DEFAULT_OWNER_USER_ID = 8185960083
DEFAULT_CHAT_ID = -1002552886756


@dataclass(frozen=True)
class Settings:
    clan_tag: str
    clan_display_name: str
    owner_user_id: int
    chat_id: int


def _read_string(environ: Mapping[str, str], name: str, default: str) -> str:
    value = environ.get(name, "").strip()
    return value or default


def _read_int(environ: Mapping[str, str], name: str, default: int) -> int:
    value = environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer; got {value!r}") from exc


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read settings from an environment mapping, falling back to current defaults."""
    source = os.environ if environ is None else environ
    return Settings(
        clan_tag=_read_string(source, "CLAN_TAG", DEFAULT_CLAN_TAG),
        clan_display_name=_read_string(
            source, "CLAN_DISPLAY_NAME", DEFAULT_CLAN_DISPLAY_NAME
        ),
        owner_user_id=_read_int(source, "OWNER_USER_ID", DEFAULT_OWNER_USER_ID),
        chat_id=_read_int(source, "CHAT_ID", DEFAULT_CHAT_ID),
    )
