"""Salud de systemd y alertas con el bot existente, sin transportar secretos por SSH."""

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

# Autónomo a propósito: server2 lo ejecuta suelto con ``python -I``.
ZONE = ZoneInfo("America/Bogota")
STALE_RUN = 600
STUCK_OUTBOX = 7200
COOLDOWN = {
    "worker_failure": 3600,
    "schedule_warning": 21600,
    "timer_down": 21600,
    "timer_stale": 21600,
}
# Sucesos: se repiten sólo si hay uno nuevo. El resto recuerda mientras dure.
EVENTS = {"worker_failure", "schedule_warning"}
CONDITIONS = ("timer_down", "timer_stale", "outbox_stuck")


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.chmod(0o600)
    temporary.replace(path)


def grant_metadata(metadata, token_file):
    """La fecha debe corresponder al token actual; nunca se devuelve su hash ni el secreto."""
    try:
        value = json.loads(metadata.read_text())
        digest = hashlib.sha256(token_file.read_text().strip().encode()).hexdigest()
        expires = value["expires_at"]
        if value["token_sha256"] == digest and type(expires) is int and expires > 0:
            return True, expires
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return False, None


def unit_properties(unit, *names):
    output = subprocess.run(
        ["systemctl", "show", unit, *(f"--property={name}" for name in names)],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def gate_snapshot(tenant):
    """Latido y avisos de la compuerta del archivo de horas, si está configurada."""
    try:
        config = read_environment(Path(f"/etc/eikon/publisher-{tenant}.env"))
    except (OSError, ValueError, KeyError, TypeError):
        return False, None
    if not config.get("EIKON_PUBLISHER_SCHEDULE_URI"):
        return False, None
    try:
        outbox = Path(config["EIKON_PUBLISHER_OUTBOX"])
        gate = json.loads(outbox.with_name("gate.json").read_text())
        # La huella del token no sale de server2.
        gate.pop("token_sha256", None)
        return True, gate
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return True, None


def snapshot(tenant):
    try:
        config = read_environment(Path(f"/etc/eikon/publisher-{tenant}.env"))
        valid, expires = grant_metadata(
            Path(f"/etc/eikon/worker-{tenant}.grant.json"),
            Path(config["EIKON_PUBLISHER_TOKEN_FILE"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        valid, expires = False, None
    marker = Path(f"/var/lib/eikon-publisher-alert-{tenant}/failure.json")
    failure = json.loads(marker.read_text()) if marker.exists() else {"failure_at": 0}
    status = subprocess.run(
        ["systemctl", "show", f"eikon-publisher@{tenant}.service", "--property=Result", "--value"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    timer = unit_properties(f"eikon-publisher@{tenant}.timer", "ActiveState", "UnitFileState")
    service = unit_properties(f"eikon-publisher@{tenant}.service", "ActiveState")
    configured, gate = gate_snapshot(tenant)
    return {
        "timer_active": timer["ActiveState"] == "active" if "ActiveState" in timer else None,
        "timer_enabled": timer["UnitFileState"] == "enabled" if "UnitFileState" in timer else None,
        "service_running": service.get("ActiveState") == "activating",
        "schedule_configured": configured,
        "gate": gate,
        "failure_at": failure["failure_at"],
        "failure_simulated": failure.get("unit") == "eikon-publisher-qa-403.service",
        "service_result": status,
        "grant_metadata_valid": valid,
        "grant_expires_at": expires,
    }


def local_time(stamp):
    return datetime.fromtimestamp(stamp, ZONE).strftime("%Y-%m-%d %H:%M (Bogotá)")


def schedule_notices(value, now):
    result: list[tuple] = []
    if value.get("timer_active") is False or value.get("timer_enabled") is False:
        result.append(
            (
                "timer_down",
                "down",
                "[Eikon/server2] eikon-publisher@17.timer no está activo y habilitado: no se publica nada.",
            )
        )
    if not value.get("schedule_configured"):
        return result
    gate = value.get("gate") or {}
    last = gate.get("last_run_at") or 0
    if not value.get("service_running") and now - last > STALE_RUN:
        seen = local_time(last) if last else "nunca"
        result.append(
            (
                "timer_stale",
                last,
                f"[Eikon/server2] El publicador dejó de correr; último barrido: {seen}.",
            )
        )
    warning = gate.get("warning")
    if warning:
        result.append(
            (
                "schedule_warning",
                warning["at"],
                f"[Eikon/server2] El archivo de horas no sirve ({warning['reason']}, "
                f"{local_time(warning['at'])}). Se consulta con el horario de respaldo: "
                "una publicación fuera de él puede no salir.",
            )
        )
    result.extend(
        (
            f"missed:{stamp}",
            stamp,
            "[Eikon/server2] Una publicación caducó sin enviarse; su ventana cerró "
            f"{local_time(stamp)}. Revisar el calendario.",
        )
        for stamp in gate.get("missed") or []
    )
    result.extend(
        (
            f"maybe_missed:{stamp}",
            stamp,
            "[Eikon/server2] El archivo de horas no sirve y una publicación pudo caducar; "
            f"revisar el calendario. Su ventana cerró {local_time(stamp)}.",
        )
        for stamp in gate.get("possibly_missed") or []
    )
    pending = gate.get("pending_since")
    if pending and now - pending > STUCK_OUTBOX:
        result.append(
            (
                "outbox_stuck",
                pending,
                "[Eikon/server2] La bandeja local tiene un intento sin cerrar desde "
                f"{local_time(pending)}; server2 consulta a Eikon cada minuto.",
            )
        )
    return result


def notices(value, now):
    result = schedule_notices(value, now)
    if value["failure_at"] or value["service_result"] not in {"success", ""}:
        prefix = "[PRUEBA SIMULADA] " if value.get("failure_simulated") else ""
        result.append(
            (
                "worker_failure",
                value["failure_at"],
                prefix
                + "[Eikon/server2] Falló el publicador (salida no cero). Revisar journalctl en server2.",
            )
        )
    if not value["grant_metadata_valid"]:
        result.append(
            (
                "grant_metadata",
                "invalid",
                "[Eikon/server2] No se puede verificar el vencimiento del grant: faltan metadatos o cambió la credencial. Actualizar worker-17.grant.json.",
            )
        )
    elif value["grant_expires_at"] - now < 7 * 86400:
        expires = value["grant_expires_at"]
        date = datetime.fromtimestamp(expires, UTC).isoformat()
        result.append(
            (
                "grant_expiry",
                expires,
                f"[Eikon/server2] El grant del worker 17 vence {date} (menos de 7 días o ya vencido). Renovar grant y metadatos.",
            )
        )
    return result


def notify_snapshot(value, state_file, send, now):
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    sent = 0
    current = notices(value, now)
    # Una sola lectura puede caer en mitad de un reinicio: se exigen dos seguidas.
    down = any(notice[0] == "timer_down" for notice in current)
    state["_timer_reads"] = state.get("_timer_reads", 0) + 1 if down else 0
    if state["_timer_reads"] < 2:
        current = [notice for notice in current if notice[0] != "timer_down"]
    for key in CONDITIONS:
        # Resuelta la condición, una recaída vuelve a avisar de inmediato.
        if key not in {notice[0] for notice in current}:
            state.pop(key, None)
    for key, event, message in current:
        previous = state.get(key, {})
        cooldown = COOLDOWN.get(key, 86400)
        seen = previous.get("event") == event
        # Una falla recuperada se avisa una vez; los vencimientos se recuerdan diariamente.
        due = not previous or (
            not key.startswith(("missed:", "maybe_missed:"))
            and now - previous["sent_at"] >= cooldown
            and (not seen or key not in EVENTS)
        )
        if due:
            send(message)
            state[key] = {"event": event, "sent_at": now}
            save_json(state_file, state)
            sent += 1
    save_json(state_file, state)
    return sent


def load_state(state_file):
    return json.loads(state_file.read_text()) if state_file.exists() else {}


def near_publication(windows, now):
    """Cerca de una hora conocida, o del tramo nocturno habitual."""
    if any(due - 1800 <= now < expires + 3600 for due, expires in windows):
        return True
    local = datetime.fromtimestamp(now, ZONE)
    return (local.hour, local.minute) >= (22, 30) or local.hour == 0


def notify_unreachable(state_file, send, now):
    state = load_state(state_file)
    down = state.setdefault("_ssh", {"since": now})
    save_json(state_file, state)
    near = near_publication(state.get("_windows", []), now)
    # Cerca de la hora bastan dos minutos; lejos, media hora evita avisos por cortes breves.
    if now - down["since"] < (120 if near else 1800):
        return 0
    recent = "sent_at" in down and now - down["sent_at"] < 3600
    if recent and (down.get("near") or not near):
        return 0
    urgency = " y hay una publicación cerca" if near else ""
    send(
        f"[Eikon/server2] server2 no responde por SSH desde {local_time(down['since'])}{urgency}. "
        "No se puede comprobar el publicador."
    )
    down.update(sent_at=now, near=near)
    save_json(state_file, state)
    return 1


def remember_server(state_file, value):
    """Guarda las horas conocidas para saber si un corte de SSH es urgente."""
    state = load_state(state_file)
    state.pop("_ssh", None)
    if value.get("gate"):
        state["_windows"] = value["gate"].get("windows") or []
    save_json(state_file, state)


def simulate(send, now):
    """Envía una muestra marcada de cada aviso, sin tocar server2 ni el estado real."""
    fake = {
        "failure_at": 0,
        "service_result": "success",
        "grant_metadata_valid": True,
        "grant_expires_at": now + 365 * 86400,
        "timer_active": False,
        "schedule_configured": True,
        "gate": {
            "last_run_at": now - 3600,
            "warning": {"reason": "schedule_missing", "at": now},
            "missed": [now],
            "possibly_missed": [now],
        },
    }

    def marked(message):
        send("[PRUEBA SIMULADA] " + message)

    with tempfile.TemporaryDirectory() as directory:
        state_file = Path(directory) / "state.json"
        # Dos lecturas: el aviso de temporizador detenido exige confirmación.
        sent = notify_snapshot(fake, state_file, marked, now)
        sent += notify_snapshot(fake, state_file, marked, now + 60)
        save_json(state_file, {"_ssh": {"since": now - 3600}})
        return sent + notify_unreachable(state_file, marked, now)


def read_environment(path, keys=None):
    values = {}
    for line in path.read_text().splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, raw = line.split("=", 1)
        if keys is not None and key.strip() not in keys:
            continue
        words = shlex.split(raw, comments=True)
        if len(words) == 1:
            values[key.strip()] = words[0]
    return values


def telegram_sender(env_file):
    # Se leen únicamente aquí las credenciales originales de la flota. No se copian.
    values = read_environment(env_file, keys={"TG_TOKEN", "TG_CHAT"})
    token, chat = values["TG_TOKEN"], values["TG_CHAT"]

    def send(message):
        request = Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=urlencode({"chat_id": chat, "text": message}).encode(),
            method="POST",
        )
        with urlopen(request, timeout=20) as response:
            if not json.load(response).get("ok"):
                raise RuntimeError("notification_rejected")

    return send


def watch(tenant, server, state_file, telegram_env):
    try:
        remote = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                server,
                "sudo",
                "-n",
                "/opt/eikon/.venv/bin/python",
                "-I",
                "/opt/eikon/publisher_worker/monitor.py",
                "snapshot",
                str(tenant),
            ],
            capture_output=True,
            text=True,
            timeout=35,
            check=True,
        )
        value = json.loads(remote.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        notify_unreachable(state_file, telegram_sender(telegram_env), int(time.time()))
        raise
    remember_server(state_file, value)
    sent = notify_snapshot(value, state_file, telegram_sender(telegram_env), int(time.time()))
    return {"state": "monitor_ok", "notifications_sent": sent}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["record-failure", "snapshot", "watch", "simulate"])
    parser.add_argument("tenant", type=int, choices=[17])
    parser.add_argument("--state", type=Path)
    parser.add_argument("--telegram-env", type=Path)
    parser.add_argument("--server", default="server2")
    args = parser.parse_args()
    try:
        if args.action == "record-failure":
            save_json(
                Path(f"/var/lib/eikon-publisher-alert-{args.tenant}/failure.json"),
                {"failure_at": time.time_ns(), "unit": os.environ.get("MONITOR_UNIT", "")},
            )
            result = {"state": "failure_recorded"}
        elif args.action == "snapshot":
            result = snapshot(args.tenant)
        elif args.action == "simulate":
            if not args.telegram_env:
                raise ValueError("monitor_configuration_required")
            sent = simulate(telegram_sender(args.telegram_env), int(time.time()))
            result = {"state": "simulation_sent", "notifications_sent": sent}
        else:
            if not args.state or not args.telegram_env:
                raise ValueError("monitor_configuration_required")
            result = watch(args.tenant, args.server, args.state, args.telegram_env)
        print(json.dumps(result))
    except Exception:
        # Ni errores HTTP (incluyen URL con token), ni stdout remoto se imprimen.
        print(json.dumps({"state": "monitor_failed"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
