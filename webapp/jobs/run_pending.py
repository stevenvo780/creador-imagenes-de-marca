"""Entrada del Cloud Run Job: ``python -m webapp.jobs.run_pending``.

Arma los lotes pendientes marcados para la tarea y termina. Solo una ejecución
trabaja a la vez; las demás salen enseguida. Se despliega con ``--max-retries 0``
y ``--task-timeout 3600``.

``--selftest`` comprueba base, almacenamiento y Chromium sin armar ningún lote.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from pathlib import Path

from eikon_core.constants import OUTPUT_DIR
from eikon_core.playwright_lazy import _get_playwright
from webapp.config import REPO_ROOT, Settings, _is_production
from webapp.jobs.state import fail_abandoned, fail_batch, job_lock, pending_job_batch_ids
from webapp.jobs.trigger import JobTriggerError, trigger_job
from webapp.jobs.worker import CHROMIUM_ARGS, WorkerPool
from webapp.storage_backend import StorageBackend, get_storage

logger = logging.getLogger(__name__)

# Pasado este tiempo no se empiezan lotes nuevos. Con el tope por lote (300 s)
# la ejecución acaba holgada antes del task-timeout de 3600 s.
RUN_BUDGET_SECONDS = 50 * 60


class JobRun:
    """Una ejecución de la tarea."""

    def __init__(
        self,
        settings: Settings,
        *,
        storage: StorageBackend | None = None,
        axes_config_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.pool = WorkerPool(
            settings.db_url,
            max_concurrent_jobs=1,
            axes_config_path=axes_config_path or REPO_ROOT / "config" / "axes.json",
            storage=storage or get_storage(base_dir=OUTPUT_DIR),
        )
        self.current: int | None = None

    def interrupt(self) -> None:
        """SIGTERM: cerrar el lote en curso ya, antes de la limpieza lenta."""
        if self.current is not None:
            self.pool.fail_if_unfinished(self.current)

    async def run(self) -> None:
        """Vacía la cola de lotes de la tarea."""
        db_url = self.settings.db_url
        deadline = time.monotonic() + RUN_BUDGET_SECONDS
        attempted: set[int] = set()
        try:
            while True:
                with job_lock(db_url) as acquired:
                    if not acquired:
                        logger.info("Otra ejecución está armando; esta termina.")
                        return
                    for batch_id in fail_abandoned(db_url):
                        logger.warning("Lote %d abandonado: marcado como failed", batch_id)
                    while time.monotonic() < deadline:
                        pending = self._pending(attempted)
                        if not pending:
                            break
                        attempted.add(pending[0])
                        await self._run_one(pending[0])
                # Ya sin el bloqueo: un lote creado mientras terminábamos pudo
                # arrancar otra ejecución que lo vio ocupado y salió.
                left = self._pending(attempted)
                if not left:
                    return
                if time.monotonic() >= deadline:
                    await self._hand_over(left)
                    return
        finally:
            await self.pool.stop()

    def _pending(self, attempted: set[int]) -> list[int]:
        return [i for i in pending_job_batch_ids(self.settings.db_url) if i not in attempted]

    async def _run_one(self, batch_id: int) -> None:
        self.current = batch_id
        try:
            await self.pool.run_marked_batch(batch_id)
        finally:
            self.current = None

    async def _hand_over(self, pending: list[int]) -> None:
        """Se acabó el tiempo: otra ejecución sigue; si no se puede, no dejar huérfanos."""
        if self.settings.batch_job:
            with contextlib.suppress(JobTriggerError):
                await trigger_job(self.settings.batch_job)
                return
        for batch_id in pending:
            fail_batch(self.settings.db_url, batch_id, from_statuses=("pending",))


async def selftest(settings: Settings, *, storage: StorageBackend | None = None) -> None:
    """Lanza una excepción si la tarea no podría armar lotes. No toma ninguno."""
    pending = pending_job_batch_ids(settings.db_url)
    logger.info("Base de datos: bien (%d lotes pendientes de la tarea)", len(pending))

    storage = storage or get_storage(base_dir=OUTPUT_DIR)
    probe = "selftest/probe.txt"
    storage.save(0, probe, b"ok")  # empresa 0: no existe
    storage.delete(0, probe)
    logger.info("Almacenamiento: bien")

    apw, _ = _get_playwright()
    async with apw() as pw:
        browser = await pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        try:
            page = await browser.new_page()
            await page.set_content("<p>Eikon</p>")
            await page.screenshot()
        finally:
            await browser.close()
    logger.info("Chromium: bien")


async def _run_until_sigterm(job: JobRun) -> int:
    task = asyncio.create_task(job.run())

    def _on_sigterm() -> None:
        job.interrupt()
        task.cancel()

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, _on_sigterm)
    try:
        await task
    except asyncio.CancelledError:
        logger.error("Ejecución interrumpida por SIGTERM")
        return 143
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    if _is_production() and not (settings.db_url and os.environ.get("GCS_BUCKET")):
        # Sin ellos armaría sobre una base y un disco vacíos que se pierden al salir.
        logger.error("En producción la tarea necesita DATABASE_URL y GCS_BUCKET")
        return 2
    if "--selftest" in (sys.argv[1:] if argv is None else argv):
        if not settings.batch_job:
            logger.error("Falta EIKON_BATCH_JOB: la tarea no podría pedir otra ejecución")
            return 2
        asyncio.run(asyncio.wait_for(selftest(settings), timeout=120))
        logger.info("Autoprueba correcta; no se armó ningún lote")
        return 0
    return asyncio.run(_run_until_sigterm(JobRun(settings)))


if __name__ == "__main__":
    sys.exit(main())
