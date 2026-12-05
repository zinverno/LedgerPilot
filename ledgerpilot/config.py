from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_BOOK = Path.home() / ".local/share/ledgerpilot/lp03-budget.sqlite3"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    ledgerpilot_db: Path = Path("var/ledgerpilot.sqlite3")
    yookassa_api_key: SecretStr = SecretStr("")
    yookassa_mcp_token: SecretStr = SecretStr("")
    routerai_mcp_token: SecretStr = SecretStr("")
    routerai_api_key: SecretStr = SecretStr("")
    ledgerpilot_shop_id: str = ""
    ledgerpilot_lp03_approved: bool = False
    ledgerpilot_investigator_budget_db: Path = PROJECT_BOOK
    ledgerpilot_lp04_approved: bool = False
    ledgerpilot_lp07_approved: bool = False
