from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CARVET_")

    env: Literal["dev", "prod"] = "dev"
    model_version: str = "v1"
    models_dir: Path = Path("models")
    db_url: str = ""
    admin_host: str = ""
    log_level: str = "INFO"
