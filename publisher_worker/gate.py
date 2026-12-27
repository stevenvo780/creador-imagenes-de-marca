"""Decide sin llamar a Eikón si este barrido toca. Ante cualquier duda, llama.

Sin ``EIKON_PUBLISHER_SCHEDULE_URI`` no existe la compuerta y cada barrido llama.
El estado (``gate.json``, junto al outbox) tiene horas, códigos y la huella del
token de la última consulta buena; el vigía lo lee para avisar (sin la huella).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import schedule_source

ZONE = ZoneInfo("America/Bogota")
MAX_AGE = 26 * 3600
SKEW = 300
LEAD = 60
# Controles diarios: además de consultar, hacen que Eikón reescriba el archivo.
# El de las 22:35 llega antes del tramo en que se publica.
CONTROL = ((8, 50), (22, 35))
KEEP = 7 * 86400
# Horario del temporizador anterior a la compuerta; se usa si el archivo no sirve.
FALLBACK_POINTS = ((6, 0), (8, 50), (8, 55), (12, 0), (18, 0))


def _last_instant(now: int, points) -> int:
    """Última hora local ya pasada; tolera que el temporizador salte su minuto."""
    today = datetime.fromtimestamp(now, ZONE)
    stamps = (
        int(day.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp())
        for day in (today, today - timedelta(days=1))
        for hour, minute in points
    )
    return max(stamp for stamp in stamps if stamp <= now)


def fallback_due(now: int, last_ok: int) -> bool:
    local = datetime.fromtimestamp(now, ZONE)
    if (local.hour, local.minute) >= (22, 40) or local.hour == 0:
        return True
    return last_ok < _last_instant(now, FALLBACK_POINTS)


def parse(raw: bytes, tenant: int, now: int) -> tuple[list, list, int]:
    try:
        value = json.loads(raw)
        windows = [[int(due), int(expires)] for due, expires in value["windows"]]
        missed = [int(stamp) for stamp in value["missed"]]
        written = value["written_at"]
        if (
            value["version"] != 1
            or value["tenant"] != tenant
            or type(written) is not int
            or written > now + SKEW
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise schedule_source.ScheduleError("schedule_invalid") from None
    return windows, missed, written


def _reason(now, last_ok, windows, listed, pending, warning, unproven) -> str | None:
    """Por qué llamar ahora; ``None`` si este barrido no toca."""
    if pending:
        return "pending"
    if any(due - LEAD <= now < expires for due, expires in windows):
        return "window"
    # Hasta que Eikón registre la caducidad: mientras el archivo recién leído
    # la conserve, o con margen de reloj si sólo se conoce de memoria.
    if any(expires <= now for _, expires in listed) or any(
        expires <= now and last_ok < expires + SKEW for _, expires in windows
    ):
        return "after_window"
    if last_ok < _last_instant(now, CONTROL):
        return "daily_control"
    if warning and fallback_due(now, last_ok):
        return "fallback"
    if unproven:
        return unproven
    return None


@dataclass(frozen=True)
class Decision:
    reason: str | None
    warning: str | None = None

    @property
    def call(self) -> bool:
        return self.reason is not None


def _load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path: Path, value: dict) -> None:
    try:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value))
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError:
        # Sin estado el siguiente barrido vuelve a llamar; el vigía ve el latido viejo.
        print(json.dumps({"state": "gate_state_unwritable"}))


class Gate:
    def __init__(self, uri, state_path, tenant: int, *, credentials=None, token=None):
        self.uri, self.path, self.tenant = uri, Path(state_path), tenant
        self.credentials = credentials
        self.fingerprint = hashlib.sha256(token.encode()).hexdigest() if token else None

    @classmethod
    def from_environment(cls, tenant: int, outbox_path: str, token: str) -> Gate | None:
        uri = os.environ.get("EIKON_PUBLISHER_SCHEDULE_URI")
        if not uri:
            return None
        return cls(
            uri.replace("{tenant}", str(tenant)),
            Path(outbox_path).with_name("gate.json"),
            tenant,
            credentials=os.environ.get("EIKON_PUBLISHER_SCHEDULE_CREDENTIALS"),
            token=token,
        )

    def decide(self, outbox, now: int) -> Decision:
        try:
            return self._decide(outbox, now)
        except Exception:
            state = _load(self.path)
            state.update(last_run_at=now, warning={"reason": "gate_error", "at": now})
            _save(self.path, state)
            return Decision("gate_error", "gate_error")

    def _decide(self, outbox, now: int) -> Decision:
        state = _load(self.path)
        last_ok = state.get("last_ok_at") or 0
        if last_ok > now + SKEW:
            last_ok = 0
        cached = state.get("windows") or []
        warning = None
        try:
            raw = schedule_source.read(self.uri, self.credentials, now)
            windows, missed, written = parse(raw, self.tenant, now)
        except schedule_source.ScheduleError as exc:
            warning, windows, missed = exc.reason, cached, state.get("missed") or []
        else:
            if now - written > MAX_AGE:
                warning = "schedule_stale"
            elif written < last_ok - SKEW:
                # Hubo una consulta buena y Eikón no reescribió el archivo.
                warning = "schedule_not_refreshed"
            if warning:
                windows = windows + [w for w in cached if w not in windows]
        # Con un archivo fiable manda lo que enumera; con aviso (p. ej. congelado
        # porque no se puede escribir) sólo la memoria, que tiene fin.
        listed = [] if warning else windows
        pending = bool(outbox.active())
        state.update(
            last_run_at=now,
            windows=windows,
            missed=missed,
            pending_since=(state.get("pending_since") or now) if pending else None,
        )
        if warning:
            # Se conserva tras recuperarse para que el vigía no pierda un fallo breve.
            state["warning"] = {"reason": warning, "at": now}
            # Sin archivo fiable no se sabe si lo vencido llegó a salir.
            expired = {expires for _, expires in windows if expires <= now}
            state["possibly_missed"] = sorted(
                stamp
                for stamp in expired.union(state.get("possibly_missed") or [])
                if stamp > now - KEEP
            )
        unproven = None
        if state.get("token_sha256") != self.fingerprint:
            unproven = "credential_changed"
        elif state.get("unconfirmed"):
            unproven = "unconfirmed"
        reason = _reason(now, last_ok, windows, listed, pending, warning, unproven)
        if reason:
            # Si el barrido falla o muere, el siguiente vuelve a llamar.
            state["unconfirmed"] = True
        _save(self.path, state)
        return Decision(reason, warning)

    def succeeded(self, started: int) -> None:
        state = _load(self.path)
        state.update(last_ok_at=started, token_sha256=self.fingerprint, unconfirmed=False)
        _save(self.path, state)
