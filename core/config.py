from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Hyperliquid credentials
    hl_wallet_address: str = ""
    hl_api_key: str = ""
    hl_api_secret: str = ""
    hl_testnet: bool = False

    # SAFETY: paper_mode=True by default — no real orders placed
    # Must explicitly set PAPER_MODE=false in .env to enable live trading
    paper_mode: bool = True

    # Risk limits
    max_dollar_risk_per_trade: float = 500.0
    max_open_setups: int = 10

    # Trigger window: cross candle + next candle = 2 candles
    reentry_candle_window: int = 2

    # WebSocket feed settings
    feed_reconnect_delay_seconds: float = 5.0
    feed_timeout_seconds: float = 30.0

    # Bad setup filter (disabled by default for MVP)
    bad_filter_enabled: bool = False
    bad_filter_min_overshoot: float = 0.0
    bad_filter_max_sweep_seconds: float = 0.0
    cvd_threshold: float = -10.0

    # Storage
    database_path: str = "trading_executioner.db"

    # API server
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    # On a VPS the React build is served by FastAPI itself (same origin), so CORS
    # only matters during local dev (Vite on :5173).  Default ["*"] makes the app
    # work everywhere out of the box.  Override in .env with specific origins if
    # you add authentication later (note: credentials are not compatible with "*").
    cors_origins: list[str] = ["*"]

    @property
    def is_live_mode(self) -> bool:
        return not self.paper_mode


settings = Settings()
