"""Estado de los lotes que se arman fuera del WorkerPool de la web.

Con ``EIKON_BATCH_JOB`` la web no trabaja en segundo plano: un lote lo arma la
tarea (Cloud Run Job) o la propia petición. Esos lotes llevan la marca
``spec_json["runner"]`` y las funciones de barrido de aquí solo tocan lotes
marcados: los demás (históricos, de cliente o del WorkerPool) quedan como estén.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

from webapp.db import parse_db_url
from webapp.storage import connect

RUNNER_KEY = "runner"
RUNNER_JOB = "job"
RUNNER_REQUEST = "request"

# Tope de un lote desde que se toma hasta que queda guardado.
BATCH_TIMEOUT_SECONDS = 5 * 60
# Pasado esto en 'running', quien lo armaba murió sin poder marcarlo.
STALE_RUNNING_SECONDS = BATCH_TIMEOUT_SECONDS + 2 * 60
# Un 'pending' tan viejo sin ninguna tarea activa: la ejecución no llegó a armarlo.
PENDING_EXPIRY_SECONDS = 15 * 60
# El de /api/v1/generate vive lo que su petición (60 s): pasado esto, se perdió.
REQUEST_PENDING_EXPIRY_SECONDS = 2 * 60

_JOB_LOCK_KEY = 2026122701
_MARKED_PATTERN = f'%"{RUNNER_KEY}"%'


def batch_runner(spec_json: Any) -> str | None:
    """Quién arma el lote según su marca de primer nivel, o None si no la tiene."""
    try:
        runner = json.loads(str(spec_json)).get(RUNNER_KEY)
    except (ValueError, AttributeError):
        return None
    return runner if runner in (RUNNER_JOB, RUNNER_REQUEST) else None


def pending_job_batch_ids(db_url: str | Path | None) -> list[int]:
    """Lotes pendientes de la tarea, del más antiguo al más nuevo."""
    with connect(db_url) as con:
        rows = con.execute(
            "SELECT id, spec_json FROM batches WHERE status = 'pending' AND spec_json LIKE ? "
            "ORDER BY id ASC",
            (_MARKED_PATTERN,),
        ).fetchall()
    return [int(row["id"]) for row in rows if batch_runner(row["spec_json"]) == RUNNER_JOB]


def claim_batch(db_url: str | Path | None, batch_id: int) -> bool:
    """Pasa el lote de 'pending' a 'running'. Solo un ejecutor puede lograrlo."""
    with connect(db_url) as con:
        cursor = con.execute(
            "UPDATE batches SET status = 'running', started_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (int(time.time()), batch_id),
        )
        return cursor.rowcount == 1


def fail_batch(
    db_url: str | Path | None,
    batch_id: int,
    *,
    from_statuses: tuple[str, ...] = ("pending", "running"),
) -> bool:
    """Marca failed solo si el lote sigue sin terminar; nunca pisa un resultado."""
    placeholders = ", ".join("?" for _ in from_statuses)
    with connect(db_url) as con:
        cursor = con.execute(
            "UPDATE batches SET status = 'failed', finished_at = ? "
            f"WHERE id = ? AND status IN ({placeholders})",
            (int(time.time()), batch_id, *from_statuses),
        )
        return cursor.rowcount == 1


def fail_abandoned(db_url: str | Path | None) -> list[int]:
    """Cierra los lotes marcados que ya nadie va a terminar.

    Son los que llevan en 'running' más que el tope y los 'pending' de una
    petición que murió. Los 'pending' de la tarea no: esos se arman.
    """
    now = int(time.time())
    with connect(db_url) as con:
        running = con.execute(
            "SELECT id, spec_json FROM batches WHERE status = 'running' AND started_at < ? "
            "AND spec_json LIKE ?",
            (now - STALE_RUNNING_SECONDS, _MARKED_PATTERN),
        ).fetchall()
        pending = con.execute(
            "SELECT id, spec_json FROM batches WHERE status = 'pending' AND created_at < ? "
            "AND spec_json LIKE ?",
            (now - REQUEST_PENDING_EXPIRY_SECONDS, _MARKED_PATTERN),
        ).fetchall()
    abandoned = [(row, "running") for row in running if batch_runner(row["spec_json"])]
    abandoned += [
        (row, "pending") for row in pending if batch_runner(row["spec_json"]) == RUNNER_REQUEST
    ]
    return [
        int(row["id"])
        for row, status in abandoned
        if fail_batch(db_url, int(row["id"]), from_statuses=(status,))
    ]


def _job_recently_active(db_url: str | Path | None) -> bool:
    """¿La tarea está armando o acaba de terminar un lote?

    Los cierres de huérfanos (sin ``started_at``, o dados por muertos tras el
    tope) no cuentan: si no, cerrar uno retrasaría el cierre del siguiente.
    """
    since = int(time.time()) - STALE_RUNNING_SECONDS
    with connect(db_url) as con:
        rows = con.execute(
            "SELECT spec_json FROM batches WHERE spec_json LIKE ? "
            "AND ((status = 'running' AND started_at >= ?) "
            "OR (finished_at >= ? AND finished_at - started_at < ?))",
            (_MARKED_PATTERN, since, since, STALE_RUNNING_SECONDS),
        ).fetchall()
    return any(batch_runner(row["spec_json"]) == RUNNER_JOB for row in rows)


def _is_abandoned(db_url: str | Path | None, row: dict[str, Any], runner: str) -> bool:
    now = int(time.time())
    if row.get("status") == "running":
        return int(row.get("started_at") or now) < now - STALE_RUNNING_SECONDS
    if row.get("status") != "pending":
        return False
    age = now - int(row["created_at"])
    if runner == RUNNER_REQUEST:
        return age > REQUEST_PENDING_EXPIRY_SECONDS
    return age > PENDING_EXPIRY_SECONDS and not _job_recently_active(db_url)


def reconcile_batch(db_url: str | Path | None, row: dict[str, Any]) -> dict[str, Any]:
    """Al leer el estado: cierra un lote marcado que ya nadie va a terminar."""
    runner = batch_runner(row.get("spec_json"))
    if runner is None or not _is_abandoned(db_url, row, runner):
        return row
    batch_id = int(row["id"])
    fail_batch(db_url, batch_id, from_statuses=(str(row["status"]),))
    with connect(db_url) as con:
        fresh = con.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    return fresh or row


@contextlib.contextmanager
def job_lock(db_url: str | Path | None) -> Generator[bool, None, None]:
    """Bloqueo de una sola tarea a la vez. Entrega False si ya lo tiene otra.

    En Postgres es un advisory lock de transacción (sirve también detrás de un
    pooler en modo transacción) y se suelta solo si el proceso muere. En SQLite,
    un ``flock`` sobre un archivo junto a la base.
    """
    dialect, config = parse_db_url(db_url)
    if dialect == "postgres":
        import psycopg

        # keepalive: la conexión queda callada mientras se arma.
        con = psycopg.connect(config["conninfo"], keepalives_idle=30)
        try:
            con.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
            row = con.execute("SELECT pg_try_advisory_xact_lock(%s)", (_JOB_LOCK_KEY,)).fetchone()
            yield bool(row and row[0])
        finally:
            con.close()  # cerrar sin commit suelta el bloqueo
        return

    import fcntl

    path = config["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".job.lock"), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired  # cerrar el archivo suelta el bloqueo
