"""Generate unique local development credentials. Never overwrite an existing .env."""

import os
import secrets
from pathlib import Path

if __name__ == "__main__":
    dest = Path(__file__).resolve().parents[1] / ".env"
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("Keeping existing .env")
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as config:
            config.write(
                f"POSTGRES_PASSWORD={secrets.token_hex(24)}\n"
                f"JWT_SECRET={secrets.token_hex(32)}\n"
                "ENABLE_EVAL=true\nWEBHOOK_SECRET=whsec_aiopen_r2_test\n"
            )
        print("Wrote .env for the local mock provider. Do not commit it.")
