"""Arranca el Cloud Run Job que arma los lotes (API REST, sin overrides)."""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
RUN_API_URL = "https://run.googleapis.com/v2/"
TRIGGER_TIMEOUT_SECONDS = 10.0


class JobTriggerError(RuntimeError):
    """No se pudo pedir una ejecución del job."""


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TRIGGER_TIMEOUT_SECONDS)


async def trigger_job(job_name: str) -> None:
    """Pide una ejecución de ``projects/P/locations/R/jobs/NOMBRE``.

    El cuerpo va vacío a propósito: el job corre tal como está desplegado y para
    pedirlo basta con permiso de ejecución, sin permiso de overrides.
    """
    try:
        async with _client() as client:
            token_response = await client.get(
                METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}
            )
            token_response.raise_for_status()
            token = token_response.json()["access_token"]
            response = await client.post(
                f"{RUN_API_URL}{job_name}:run",
                headers={"Authorization": f"Bearer {token}"},
                json={},
            )
            response.raise_for_status()
    except Exception as exc:
        logger.error("No se pudo arrancar el job %s: %s", job_name, exc)
        raise JobTriggerError(job_name) from exc
