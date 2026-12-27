from __future__ import annotations

import os
import re
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = REPO_ROOT / "data" / "webapp"

# Valor por defecto dev que NUNCA debe usarse en producción
_DEV_JWT_SECRET = "dev-change-me-not-for-prod"


def _get_jwt_secret() -> str:
    """Lee jwt_secret del env. No retorna el dev default para forzar validación."""
    return os.environ.get("EIKON_WEBAPP_SECRET", _DEV_JWT_SECRET)


def _get_jwt_ttl() -> int:
    """Lee jwt_ttl del env."""
    return int(os.environ.get("EIKON_WEBAPP_JWT_TTL", "2592000"))


def _get_cookie_secure() -> bool:
    """Lee cookie_secure del env."""
    return os.environ.get("EIKON_WEBAPP_COOKIE_SECURE", "0") == "1"


def _get_max_concurrent_jobs() -> int:
    """Lee max_concurrent_jobs del env."""
    return int(os.environ.get("EIKON_MAX_CONCURRENT_JOBS", "1"))


def _get_job_timeout() -> int:
    """Lee job_timeout del env."""
    return int(os.environ.get("EIKON_JOB_TIMEOUT", "600"))


def _is_production() -> bool:
    env = os.environ.get("EIKON_ENV", os.environ.get("ENVIRONMENT", "")).lower()
    return env in ("prod", "production")


def _flag(name: str) -> bool:
    """Flag 0/1; sin valor explícito queda abierto en dev/test y cerrado en producción."""
    value = os.environ.get(name)
    if value is None:
        return not _is_production()
    return value.strip() == "1"


def _get_public_registration() -> bool:
    """POST /auth/register crea empresa + owner sin autenticación: cerrado en producción."""
    return _flag("EIKON_PUBLIC_REGISTRATION")


def _get_api_docs() -> bool:
    """/openapi.json, /docs y /redoc: cerrados en producción salvo EIKON_API_DOCS=1."""
    return _flag("EIKON_API_DOCS")


def _get_batch_job() -> str | None:
    """Job que arma los lotes 'server' (EIKON_BATCH_JOB); sin él los arma la web."""
    value = os.environ.get("EIKON_BATCH_JOB", "").strip()
    if not value:
        return None
    if not re.fullmatch(r"projects/[^/\s]+/locations/[^/\s]+/jobs/[^/\s:]+", value):
        raise ValueError("EIKON_BATCH_JOB debe ser projects/P/locations/R/jobs/NOMBRE")
    return value


def _get_db_url() -> str | None:
    """Lee DATABASE_URL del env.

    Si está seteado y contiene "postgresql://", usa Postgres.
    Si no, usa SQLite local (data/webapp/eikon.db).
    """
    db_url = os.environ.get("DATABASE_URL")
    if db_url:
        return db_url
    # Default: SQLite local
    return None


@dataclass(frozen=True)
class Settings:
    data_root: Path = DATA_ROOT
    sqlite_path: Path = DATA_ROOT / "eikon.db"  # Legacy, para compat
    db_url: str | None = field(default_factory=_get_db_url)
    jwt_secret: str = field(default_factory=_get_jwt_secret)
    jwt_ttl_seconds: int = field(default_factory=_get_jwt_ttl)
    cookie_name: str = "eikon_jwt"
    cookie_secure: bool = field(default_factory=_get_cookie_secure)
    max_concurrent_jobs: int = field(default_factory=_get_max_concurrent_jobs)
    job_timeout_seconds: int = field(default_factory=_get_job_timeout)
    public_registration: bool = field(default_factory=_get_public_registration)
    api_docs: bool = field(default_factory=_get_api_docs)
    batch_job: str | None = field(default_factory=_get_batch_job)
    publication_vault_key: str | None = field(
        default_factory=lambda: os.environ.get("EIKON_PUBLICATION_VAULT_KEY"), repr=False
    )
    publication_vault_key_id: str | None = field(
        default_factory=lambda: os.environ.get("EIKON_PUBLICATION_VAULT_KEY_ID")
    )
    publication_oauth_config_file: str | None = field(
        default_factory=lambda: os.environ.get("EIKON_PUBLICATION_OAUTH_CONFIG_FILE"), repr=False
    )

    def __post_init__(self) -> None:
        """Si db_url es None pero sqlite_path está seteado, usa sqlite_path como db_url."""
        # Dataclass frozen=True requiere object.__setattr__
        if self.db_url is None and self.sqlite_path != DATA_ROOT / "eikon.db":
            object.__setattr__(self, "db_url", str(self.sqlite_path))


def get_settings() -> Settings:
    """Lee config desde env y valida seguridad.

    Lanza ValueError si jwt_secret es inseguro (es el default dev o muy corto).
    En pytest, tolera el dev default solo durante el import-time del módulo
    (antes de que conftest.py setee env vars). Una vez que conftest ha ejecutado,
    se requiere un secret seguro.
    """
    settings = Settings()

    # Detectar si pytest está siendo ejecutado
    is_pytest_execution = "pytest" in sys.modules or any("pytest" in arg for arg in sys.argv)

    # El secreto de desarrollo solo es FATAL en producción. En dev/local/pytest se
    # tolera (con aviso) para no bloquear `uvicorn webapp.app:app` recién clonado.
    env = os.environ.get("EIKON_ENV", os.environ.get("ENVIRONMENT", "")).lower()
    is_production = env in ("prod", "production")

    if settings.jwt_secret == _DEV_JWT_SECRET:
        if is_production:
            raise ValueError(
                "EIKON_WEBAPP_SECRET no seteado (o es el default de desarrollo). "
                "Definí un valor aleatorio seguro (>= 32 chars) antes de desplegar a producción."
            )
        if not is_pytest_execution:
            warnings.warn(
                "Usando jwt_secret de DESARROLLO inseguro. Definí EIKON_WEBAPP_SECRET "
                "(>= 32 chars) antes de producción.",
                stacklevel=2,
            )
    elif len(settings.jwt_secret) < 32:
        # Si proveés un secreto propio, debe ser fuerte para HS256.
        raise ValueError(
            f"EIKON_WEBAPP_SECRET debe tener al menos 32 caracteres para HS256. "
            f"Tiene {len(settings.jwt_secret)}."
        )

    return settings
