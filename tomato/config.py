import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    jwt_secret: str
    webhook_secret: str
    enable_eval: bool = False
    workers: int = 3
    radius_m: int = 5000
    surge_radius_m: int = 8000
    offer_seconds: int = 30
    offline_seconds: int = 60
    pool_size: int = 20
    token_hours: int = 24

    def __post_init__(self):
        if len(self.jwt_secret.encode()) < 32 or not self.webhook_secret:
            raise ValueError("Set JWT_SECRET (at least 32 bytes) and WEBHOOK_SECRET")
        if not 0 <= self.workers <= 16 or not 1 <= self.radius_m <= self.surge_radius_m <= 50000:
            raise ValueError("Check worker count and dispatch radii")
        if not self.enable_eval and self.webhook_secret == "whsec_aiopen_r2_test":
            raise ValueError("Use a private WEBHOOK_SECRET outside evaluation mode")

    @classmethod
    def load(cls):
        return cls(
            database_url=os.environ["DATABASE_URL"],
            jwt_secret=os.environ["JWT_SECRET"],
            webhook_secret=os.environ["WEBHOOK_SECRET"],
            enable_eval=os.getenv("ENABLE_EVAL", "false").lower() in ("1", "true", "yes"),
            workers=int(os.getenv("DISPATCH_WORKERS", "3")),
            radius_m=int(os.getenv("RADIUS_M", "5000")),
            surge_radius_m=int(os.getenv("SURGE_RADIUS_M", "8000")),
        )
