"""Archivo de próximas horas para el publicador externo: sólo horas, nunca contenido.

El publicador lo lee sin llamar a Eikón y así no despierta la instancia cuando no
toca. Sin ``EIKON_PUBLISHER_SCHEDULE_URI`` no se escribe nada.

La escritura es optimista: se toma la generación del objeto, después se lee la
base y sólo se reemplaza si nadie escribió entretanto. Así una escritura lenta
nunca pisa con horas viejas a otra más nueva. La base se lee con el lock de la
empresa: quien programa escribe su ventana antes de confirmar y nadie puede
reescribir el archivo sin ella.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from webapp import db

from .contracts import PublicationError
from .policies import lock_tenant

ENV = "EIKON_PUBLISHER_SCHEDULE_URI"
MISSED_SECONDS = 7 * 86400
# Plazo total de Storage por acción; un intento suelto no pasa de 5 s.
DEADLINE = 10.0
_ATTEMPTS = 5
_log = logging.getLogger(__name__)
_gcs_client = None


class ScheduleSignalUnavailable(PublicationError):
    """No se pudo anotar la hora: no se programó nada y hay que repetir."""

    status_code = 503
    code = "schedule_signal_unavailable"


def document(db_url: str | Path | None, tenant_id: int, now: int) -> dict:
    with db.connect(db_url) as con:
        lock_tenant(con, tenant_id)
        return _document(con, tenant_id, now)


def _document(con: db.DualConnection, tenant_id: int, now: int) -> dict:
    """Ventanas sin intento iniciado, ni canceladas ni sustituidas por otra revisión."""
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

    def generation(self, _left: float) -> str:
        try:
            return hashlib.sha256(self.path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ""

    def replace(self, body: str, generation: str, _left: float) -> bool:
        with open(f"{self.path}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.generation(_left) != generation:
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

    def generation(self, left: float) -> str:
        from google.cloud.storage.retry import DEFAULT_RETRY

        blob = self.bucket.get_blob(
            self.name, timeout=min(5, left), retry=DEFAULT_RETRY.with_timeout(left)
        )
        # "0" como precondición exige que el objeto todavía no exista.
        return "0" if blob is None else str(blob.generation)

    def replace(self, body: str, generation: str, left: float) -> bool:
        from google.api_core.exceptions import PreconditionFailed
        from google.cloud.storage.retry import DEFAULT_RETRY

        blob = self.bucket.blob(self.name)
        blob.cache_control = "no-store"
        try:
            blob.upload_from_string(
                body,
                content_type="application/json",
                if_generation_match=int(generation),
                timeout=min(5, left),
                retry=DEFAULT_RETRY.with_timeout(left),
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


def deadline() -> float:
    return time.monotonic() + DEADLINE


def _left(until: float) -> float:
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError("schedule_deadline")
    return left


def publish(
    db_url: str | Path | None,
    tenant_id: int,
    now: int,
    *,
    required: bool = False,
    con: db.DualConnection | None = None,
    until: float | None = None,
) -> None:
    """Refresca el archivo de una empresa.

    ``con`` es la transacción, con el lock de la empresa, de quien aún no
    confirmó: el archivo incluye su cambio antes de que exista para los demás.
    ``required`` se usa ahí: si no se puede escribir, el 503 revierte todo y se
    repite la acción. En los demás cambios un fallo sólo se registra; el
    publicador detecta que el archivo no se refrescó y avisa.
    """
    template = os.environ.get(ENV)
    if not template:
        return
    until = deadline() if until is None else until
    try:
        target = _target(template, tenant_id)
        for _ in range(_ATTEMPTS):
            generation = target.generation(_left(until))
            value = (
                document(db_url, tenant_id, now) if con is None else _document(con, tenant_id, now)
            )
            body = json.dumps(value, separators=(",", ":"))
            if target.replace(body, generation, _left(until)):
                return
        raise TimeoutError("schedule_concurrent_writes")
    except Exception as exc:
        # Sin URI ni mensaje del proveedor en el registro.
        _log.error("schedule_signal_write_failed tenant=%s error=%s", tenant_id, type(exc).__name__)
        if required:
            raise ScheduleSignalUnavailable() from None
