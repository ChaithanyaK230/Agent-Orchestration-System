"""Application settings, read from environment variables or the .env file in the repo root."""

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "backend" / "config"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    database_url: str
    redis_url: str = "redis://127.0.0.1:6379/0"
    llm_mode: Literal["fake", "claude_cli", "live"] = "fake"
    wikipedia_contact: str = ""  # sent to Wikipedia; search stays off while empty
    workspace_dir: Path = REPO_ROOT / "workspace"
    jwt_secret: str = ""  # signs login tokens; the API refuses to start without it
    fake_delay_s: float = 0  # slows fake answers down, to watch progress or kill a worker


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_yaml(name: str) -> dict[str, Any]:
    return yaml.safe_load((CONFIG_DIR / name).read_text(encoding="utf-8"))


def load_prompt(name: str) -> str:
    return (CONFIG_DIR / "prompts" / f"{name}.md").read_text(encoding="utf-8")
