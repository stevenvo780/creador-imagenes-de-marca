"""Archivo de próximas horas para el publicador externo: sólo horas, nunca contenido.

El publicador lo lee sin llamar a Eikón y así no despierta la instancia cuando no
toca. Sin ``EIKON_PUBLISHER_SCHEDULE_URI`` no se escribe nada.

La escritura es optimista: se toma la generación del objeto, después se lee la
base y sólo se reemplaza si nadie escribió entretanto. Así una escritura lenta
nunca pisa con horas viejas a otra más nueva.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from webapp import db

from .contracts import PublicationError

ENV = "EIKON_PUBLISHER_SCHEDULE_URI"
MISSED_SECONDS = 7 * 86400
_ATTEMPTS = 5
_log = logging.getLogger(__name__)
_gcs_client = None


class ScheduleSignalUnavailable(PublicationError):
    """La entrega quedó guardada, pero el publicador aún no conoce su hora."""

    status_code = 503
    code = "schedule_signal_unavailable"


def document(db_url: str | Path | None, tenant_id: int, now: int) -> dict:
    """Ventanas sin intento iniciado, ni canceladas ni sustituidas por otra revisión."""
    with db.connect(db_url) as con:
        rows = con.execute(
            "SELECT d.due_at,d.expires_at FROM publication_deliveries d "
            "WHERE d.tenant_id=? AND d.started_at IS NULL AND d.state<>'cancelled' AND d.expires_at>? "
            "AND NOT EXISTS (SELECT 1 FROM publication_revision_supersessions s "
            "WHERE s.tenant_id=d.tenant_id AND s.predecessor_id=d.revision_id) "
            "ORDER BY d.due_at,d.expires_at",
            (tenant_id, now - MISSED_SECONDS),
        ).fetchall()
    windows = {(r["due_at"], r["expires_at"]) for r in rows if r["expires_at"] > now}
    return {
        "version": 1,
        "tenant": tenant_id,
        "written_at": now,
        "windows": [list(window) for window in sorted(windows)],
        "missed": sorted({r["expires_at"] for r in rows if r["expires_at"] <= now}),
    }


class _FileObject:
    """Sólo para pruebas y copias locales: mismo contrato de generación que GCS."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)

    def generation(self) -> str:
        try:
            return hashlib.sha256(self.path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ""

    def replace(self, body: str, generation: str) -> bool:
        with open(f"{self.path}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.generation() != generation:
                return False
            temporary = Path(f"{self.path}.tmp")
            temporary.write_text(body)
            temporary.replace(self.path)
        return True


class _GCSObject:
    def __init__(self, bucket: str, name: str) -> None:
        global _gcs_client
        from google.cloud import storage

        if _gcs_client is None:
            _gcs_client = storage.Client()
        self.bucket = _gcs_client.bucket(bucket)
        self.name = name

    def generation(self) -> str:
        from google.cloud.storage.retry import DEFAULT_RETRY

        blob = self.bucket.get_blob(self.name, timeout=5, retry=DEFAULT_RETRY.with_timeout(10))
        # "0" como precondición exige que el objeto todavía no exista.
        return "0" if blob is None else str(blob.generation)

    def replace(self, body: str, generation: str) -> bool:
        from google.api_core.exceptions import PreconditionFailed
        from google.cloud.storage.retry import DEFAULT_RETRY

        blob = self.bucket.blob(self.name)
        blob.cache_control = "no-store"
        try:
            blob.upload_from_string(
                body,
                content_type="application/json",
                if_generation_match=int(generation),
                timeout=5,
                retry=DEFAULT_RETRY.with_timeout(10),
            )
        except PreconditionFailed:
            return False
        return True


def _target(template: str, tenant_id: int) -> _FileObject | _GCSObject:
    if "{tenant}" not in template:
        raise ValueError("schedule_uri_needs_tenant")
    parsed = urlsplit(template.replace("{tenant}", str(tenant_id)))
    if parsed.scheme == "file" and parsed.path:
        return _FileObject(parsed.path)
    if parsed.scheme == "gs" and parsed.netloc and parsed.path.strip("/"):
        return _GCSObject(parsed.netloc, parsed.path.lstrip("/"))
    raise ValueError("schedule_uri_invalid")


def publish(db_url: str | Path | None, tenant_id: int, now: int, *, required: bool = False) -> None:
    """Refresca el archivo tras un cambio ya confirmado en la base.

    ``required`` se usa al programar: el llamador recibe 503 y repetir la misma
    acción es idempotente. En los demás cambios un fallo sólo se registra; el
    publicador detecta que el archivo no se refrescó y avisa.
    """
    template = os.environ.get(ENV)
    if not template:
        return
    try:
        target = _target(template, tenant_id)
        for _ in range(_ATTEMPTS):
            generation = target.generation()
            body = json.dumps(document(db_url, tenant_id, now), separators=(",", ":"))
            if target.replace(body, generation):
                return
        raise TimeoutError("schedule_concurrent_writes")
    except Exception as exc:
        # Sin URI ni mensaje del proveedor en el registro.
        _log.error("schedule_signal_write_failed tenant=%s error=%s", tenant_id, type(exc).__name__)
        if required:
            raise ScheduleSignalUnavailable() from None
