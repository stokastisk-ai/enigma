from __future__ import annotations

import os
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Heartbeat freshness thresholds (seconds). Overridable only so end-to-end tests can reach "offline" quickly; production keeps the defaults.
RUNTIME_ONLINE_S = int(os.environ.get("ENIGMA_RUNTIME_ONLINE_S", "30"))     # younger than this => online
RUNTIME_STALE_S = int(os.environ.get("ENIGMA_RUNTIME_STALE_S", "120"))      # younger than this => stale, older => offline


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ENIGMA_", extra="ignore", env_file=None)

    env: str = "development"                      # development | test | production
    store: str = "memory"                          # memory | postgres  (LOCAL compatibility only; production data lives in Cloud Firestore)
    # Admin allow-list for the /me is_admin flag: comma-separated verified user ids (Firebase UIDs). Empty = nobody is admin.
    admin_subjects: str = ""                         # ENIGMA_ADMIN_SUBJECTS
    build_sha: str = ""                              # ENIGMA_BUILD_SHA
    environment: str = "dev"                         # ENIGMA_ENVIRONMENT
    # Local PostgreSQL (development / contract tests only): libpq DSN. Never logged.
    db_dsn: str = ""                                 # env ENIGMA_DB_DSN (prefix-derived)
    deployment: str = ""                             # env ENIGMA_DEPLOYMENT: public label of this LOCAL instance
    # User plane: Firebase Authentication ID tokens (RS256, issuer/audience pinned to the Firebase project). The same identities as production.
    auth_provider: str = "firebase"
    firebase_project_id: str = Field(default="engima-60fb0", validation_alias="ENIGMA_FIREBASE_PROJECT")
    firebase_jwks_url: str = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
    # dev-only auth (HS256 tokens minted by local tests). Refused in any production configuration.
    dev_auth: bool = False
    dev_jwt_secret: str = ""
    cron_secret: str = Field(default="", validation_alias="CRON_SECRET")
    # Migration hold (owner-approved 2026-11-28): while now < ENIGMA_RETENTION_HOLD_UNTIL (ISO 8601 with timezone), the daily prune keeps the
    # streaming events of finished jobs (imported history); every other retention rule still runs. At most 7 days ahead; it expires on its own.
    retention_hold_until: str = ""
    # limits
    max_body_bytes_runtime: int = 256 * 1024
    max_body_bytes_telemetry: int = 1024 * 1024
    max_body_bytes_app: int = 128 * 1024
    max_prompt_chars: int = 16000
    credential_default_days: int = 30

    @property
    def retention_hold(self):
        """Parsed hold end (aware datetime) or None. Invalid values are reported by validate_for_startup."""
        from datetime import datetime
        if not self.retention_hold_until:
            return None
        try:
            t = datetime.fromisoformat(self.retention_hold_until.replace("Z", "+00:00"))
        except ValueError:
            return None
        return t if t.tzinfo else None

    @property
    def firebase_issuer(self) -> str:
        import re as _re
        return f"https://securetoken.google.com/{self.firebase_project_id}" if _re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.firebase_project_id) else ""

    @property
    def deployment_label(self) -> str:
        """What /api/v1/health reports. "production" only for the authoritative production deployment; anything else must say what it is."""
        return self.deployment or ("production" if self.is_production else self.env)

    @property
    def data_plane(self) -> str:
        """Public, NON-secret fingerprint of the data store this deployment reads and writes (no host, user, password or table name is exposed).
        Two deployments report the same value only if they share one authoritative store; notebook 03 compares it with the expected value."""
        import hashlib
        from urllib.parse import urlsplit
        if self.store == "postgres":
            u = urlsplit(self.db_dsn)
            src = f"postgres:{u.hostname or ''}{u.path or ''}"
        else:
            return "memory"
        return hashlib.sha256(src.encode()).hexdigest()[:16]

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    def validate_for_startup(self) -> list[str]:
        """Return a list of fatal configuration problems. Called at app creation; production refuses to boot with any."""
        problems: list[str] = []
        prod = self.is_production
        if self.auth_provider != "firebase":
            problems.append("ENIGMA_AUTH_PROVIDER must be 'firebase'")
        if not self.firebase_issuer:
            problems.append("ENIGMA_FIREBASE_PROJECT is malformed (it pins the token issuer and audience)")
        if self.retention_hold_until:
            from datetime import datetime, timedelta, timezone
            h = self.retention_hold
            if h is None:
                problems.append("ENIGMA_RETENTION_HOLD_UNTIL must be an ISO 8601 timestamp with a timezone")
            elif h > datetime.now(timezone.utc) + timedelta(days=7, hours=1):
                problems.append("ENIGMA_RETENTION_HOLD_UNTIL may be at most 7 days ahead (bounded migration hold)")
        if self.dev_auth and (prod or self.env not in ("development", "test")):
            problems.append("ENIGMA_DEV_AUTH must not be enabled in production/Railway/non-dev environments")
        if self.dev_auth and len(self.dev_jwt_secret) < 32:
            problems.append("ENIGMA_DEV_JWT_SECRET must be at least 32 characters when dev auth is on")
        if prod:
            # Firebase Spark cannot host a persistent Python server: production is Firebase Hosting + Auth + Firestore + Security Rules.
            problems.append("this FastAPI service is a LOCAL development / compatibility interface; it is not deployed in production (Firebase Spark)")
        if self.store not in ("memory", "postgres"):
            problems.append("ENIGMA_STORE must be 'memory' or 'postgres' (local)")
        return problems


@lru_cache
def get_settings() -> Settings:
    return Settings()
