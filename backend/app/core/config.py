from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "StockPilot"
    debug: bool = False
    database_url: str = "sqlite:///./stockpilot.db"
    # Reserved for the phase 3 reorder policy; exposed read-only for now.
    reorder_budget_usd: float = Field(default=1000.0, gt=0)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
