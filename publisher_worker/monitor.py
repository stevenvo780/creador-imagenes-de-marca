"""Salud de systemd y alertas con el bot existente, sin transportar secretos por SSH."""

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen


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
    return {
        "failure_at": failure["failure_at"],
        "failure_simulated": failure.get("unit") == "eikon-publisher-qa-403.service",
        "service_result": status,
        "grant_metadata_valid": valid,
        "grant_expires_at": expires,
    }


def notices(value, now):
    result = []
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
    for key, event, message in notices(value, now):
        previous = state.get(key, {})
        cooldown = 3600 if key == "worker_failure" else 86400
        seen = previous.get("event") == event
        # Una falla recuperada se avisa una vez; los vencimientos se recuerdan diariamente.
        due = not previous or (
            now - previous["sent_at"] >= cooldown and (not seen or key != "worker_failure")
        )
        if due:
            send(message)
            state[key] = {"event": event, "sent_at": now}
            save_json(state_file, state)
            sent += 1
    save_json(state_file, state)
    return sent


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


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["record-failure", "snapshot", "watch"])
    parser.add_argument("tenant", type=int, choices=[17])
    parser.add_argument("--state", type=Path)
    parser.add_argument("--telegram-env", type=Path)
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
        else:
            if not args.state or not args.telegram_env:
                raise ValueError("monitor_configuration_required")
            remote = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=10",
                    "server2",
                    "sudo",
                    "-n",
                    "/opt/eikon/.venv/bin/python",
                    "-I",
                    "/opt/eikon/publisher_worker/monitor.py",
                    "snapshot",
                    str(args.tenant),
                ],
                capture_output=True,
                text=True,
                timeout=35,
                check=True,
            )
            sent = notify_snapshot(
                json.loads(remote.stdout),
                args.state,
                telegram_sender(args.telegram_env),
                int(time.time()),
            )
            result = {"state": "monitor_ok", "notifications_sent": sent}
        print(json.dumps(result))
    except Exception:
        # Ni errores HTTP (incluyen URL con token), ni stdout remoto se imprimen.
        print(json.dumps({"state": "monitor_failed"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
