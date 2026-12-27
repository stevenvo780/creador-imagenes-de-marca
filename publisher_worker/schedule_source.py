"""Lectura del archivo de horas con una cuenta de sólo lectura, sin SDK de Google.

La firma de la cuenta de servicio la hace ``openssl``; la clave pasa por una
tubería y nunca por argumentos, variables ni archivos temporales.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
MAX_BYTES = 64 * 1024
OPENSSL = "/usr/bin/openssl"


class ScheduleError(Exception):
    """Sólo códigos locales: nunca URL, token ni respuesta de Google."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _b64(raw: bytes) -> bytes:
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def _sign(private_key: str, content: bytes) -> bytes:
    reader, writer = os.pipe()
    try:
        # Una clave PEM cabe de sobra en el búfer de la tubería.
        with os.fdopen(writer, "wb") as handle:
            handle.write(private_key.encode())
        return subprocess.run(
            [OPENSSL, "dgst", "-sha256", "-sign", f"/dev/fd/{reader}"],
            input=content,
            pass_fds=(reader,),
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout
    finally:
        os.close(reader)


def _access_token(credentials: Path, http: httpx.Client, now: int) -> str:
    key = json.loads(credentials.read_text())
    if key.get("type") != "service_account" or key.get("token_uri") != TOKEN_URI:
        raise ScheduleError("schedule_unreadable")
    claims = {
        "iss": key["client_email"],
        "scope": SCOPE,
        "aud": TOKEN_URI,
        "iat": now,
        "exp": now + 600,
    }
    content = b".".join(
        _b64(json.dumps(part).encode()) for part in ({"alg": "RS256", "typ": "JWT"}, claims)
    )
    assertion = content + b"." + _b64(_sign(key["private_key"], content))
    response = http.post(
        TOKEN_URI,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion.decode(),
        },
    )
    response.raise_for_status()
    return str(response.json()["access_token"])


def _read_gcs(bucket, name, credentials, now, http) -> bytes:
    token = _access_token(Path(credentials), http, now)
    response = http.get(
        "https://storage.googleapis.com/storage/v1/b/"
        f"{quote(bucket, safe='')}/o/{quote(name, safe='')}",
        params={"alt": "media"},
        headers={"Authorization": "Bearer " + token},
    )
    if response.status_code == 404:
        raise ScheduleError("schedule_missing")
    response.raise_for_status()
    return response.content


def read(uri: str, credentials: str | None, now: int, *, http: httpx.Client | None = None) -> bytes:
    try:
        parsed = urlsplit(uri)
        if parsed.scheme == "file" and parsed.path:
            try:
                raw = Path(parsed.path).read_bytes()
            except FileNotFoundError:
                raise ScheduleError("schedule_missing") from None
        elif parsed.scheme == "gs" and parsed.netloc and credentials:
            client = http or httpx.Client(
                trust_env=False, follow_redirects=False, timeout=httpx.Timeout(10, connect=5)
            )
            try:
                raw = _read_gcs(parsed.netloc, parsed.path.lstrip("/"), credentials, now, client)
            finally:
                if http is None:
                    client.close()
        else:
            raise ScheduleError("schedule_unreadable")
        if len(raw) > MAX_BYTES:
            raise ScheduleError("schedule_invalid")
        return raw
    except ScheduleError:
        raise
    except Exception:
        raise ScheduleError("schedule_unreadable") from None
