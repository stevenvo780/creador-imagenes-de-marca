"""Fallos de claims y avisos operativos sin publicaciones ni red de proveedores."""

import json
import os
import subprocess
import sys

import httpx
import pytest

from publisher_worker.client import WorkerClient, run_once
from publisher_worker.outbox import Outbox


@pytest.mark.parametrize("status", [301, 400, 401, 403, 429, 500, 503])
def test_claims_non_2xx_is_failed_not_completed(tmp_path, status):
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, json={"detail": "private"}))
    ) as http:
        client = WorkerClient("https://worker.invalid", "SYNTHETIC", tenant_id=17, http=http)
        box = Outbox(tmp_path / "outbox.sqlite3", tenant_id=17)
        result = run_once(client, box, {}, lambda: 1000)
    assert result["state"] == "failed"
    assert result["reason"] == "claims_unavailable"
    assert result["http_status"] == status
    assert box.active() == []


@pytest.mark.parametrize("status, expected", [(200, "idle"), (204, "idle")])
def test_empty_successful_claims_remain_successful(tmp_path, status, expected):
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, content=b"null"))
    ) as http:
        client = WorkerClient("https://worker.invalid", "SYNTHETIC", tenant_id=17, http=http)
        assert (
            run_once(client, Outbox(tmp_path / "box", tenant_id=17), {}, 1000)["state"] == expected
        )


def test_claims_timeout_is_failed(tmp_path):
    def timeout(_):
        raise httpx.ReadTimeout("SYNTHETIC_PRIVATE_RESPONSE")

    with httpx.Client(transport=httpx.MockTransport(timeout)) as http:
        client = WorkerClient("https://worker.invalid", "SYNTHETIC", tenant_id=17, http=http)
        result = run_once(client, Outbox(tmp_path / "box", tenant_id=17), {}, 1000)
    assert result["state"] == "failed"
    assert result["results"][0]["reason"] == "network_timeout"
    assert "SYNTHETIC_PRIVATE_RESPONSE" not in str(result)


@pytest.mark.parametrize("status, exit_code, state", [(200, 0, "idle"), (403, 1, "failed")])
def test_entrypoint_exit_and_sanitized_log(tmp_path, status, exit_code, state):
    token = tmp_path / "token"
    token.write_text("SYNTHETIC_PRIVATE_TOKEN")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import httpx
import publisher_worker.__main__ as entry
from publisher_worker.client import WorkerClient
http = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response({status}, content=b"null")))
entry.WorkerClient = lambda origin, token, tenant_id: WorkerClient(origin, token, tenant_id=tenant_id, http=http)
entry.main()
""",
        ],
        env=os.environ
        | {
            "EIKON_PUBLISHER_ENABLED": "1",
            "EIKON_PUBLISHER_TENANT": "17",
            "EIKON_PUBLISHER_TOKEN_FILE": str(token),
            "EIKON_PUBLISHER_GRAPH_VERSION": "v24.0",
            "EIKON_PUBLISHER_ORIGIN": "https://worker.invalid",
            "EIKON_PUBLISHER_OUTBOX": str(tmp_path / "outbox"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert result.returncode == exit_code
    assert json.loads(result.stdout)["state"] == state
    if status == 403:
        assert json.loads(result.stdout)["http_status"] == 403
    assert result.stderr == ""
    assert "SYNTHETIC_PRIVATE_TOKEN" not in result.stdout


def test_grant_warning_boundary_and_invalid_metadata():
    from publisher_worker.monitor import notices

    base = {"failure_at": 0, "service_result": "success", "grant_metadata_valid": True}
    assert notices(base | {"grant_expires_at": 605800}, 1000) == []
    warning = notices(base | {"grant_expires_at": 605799}, 1000)
    assert warning[0][0] == "grant_expiry"
    assert "1970-01-08" in warning[0][2]
    assert notices(base | {"grant_expires_at": 999}, 1000)[0][0] == "grant_expiry"
    invalid = base | {"grant_metadata_valid": False, "grant_expires_at": None}
    assert notices(invalid, 1000)[0][0] == "grant_metadata"


def test_monitor_persists_dedup_only_after_delivery(tmp_path):
    from publisher_worker.monitor import notify_snapshot

    snapshot = {
        "failure_at": 900,
        "service_result": "success",
        "grant_metadata_valid": True,
        "grant_expires_at": 9999999,
    }
    state = tmp_path / "state.json"
    delivered = []

    def unavailable(_):
        raise OSError("SYNTHETIC_PRIVATE_URL")

    with pytest.raises(OSError):
        notify_snapshot(snapshot, state, unavailable, 1000)
    assert not state.exists()
    assert notify_snapshot(snapshot, state, delivered.append, 1000) == 1
    assert notify_snapshot(snapshot, state, delivered.append, 1060) == 0
    # Una nueva falla no inunda Telegram; tras una hora se permite recordatorio.
    assert notify_snapshot(snapshot | {"failure_at": 1050}, state, delivered.append, 1060) == 0
    # El último fallo pendiente se entrega al terminar el cooldown aunque ya se recuperó.
    assert notify_snapshot(snapshot | {"failure_at": 1050}, state, delivered.append, 4700) == 1
    assert len(delivered) == 2


def test_simulated_failure_is_labeled_and_expiry_reminds_daily(tmp_path):
    from publisher_worker.monitor import notify_snapshot

    snapshot = {
        "failure_at": 900,
        "service_result": "success",
        "grant_metadata_valid": True,
        "grant_expires_at": 1001,
        "failure_simulated": True,
    }
    delivered = []
    state = tmp_path / "state.json"
    assert notify_snapshot(snapshot, state, delivered.append, 1000) == 2
    assert delivered[0].startswith("[PRUEBA SIMULADA]")
    assert notify_snapshot(snapshot, state, delivered.append, 87400) == 1
    assert len(delivered) == 3


def test_each_confirmed_notice_is_saved_when_next_delivery_fails(tmp_path):
    from publisher_worker.monitor import notify_snapshot

    value = {"failure_at": 900, "service_result": "success", "grant_metadata_valid": False}
    delivered = []

    def send(message):
        if "vencimiento" in message:
            raise OSError("notification_unavailable")
        delivered.append(message)

    state = tmp_path / "state.json"
    for now in (1000, 1060):
        with pytest.raises(OSError):
            notify_snapshot(value, state, send, now)
    assert len(delivered) == 1


def test_snapshot_detects_rotated_token_and_missing_metadata(tmp_path):
    import hashlib

    from publisher_worker.monitor import grant_metadata

    token = tmp_path / "token"
    token.write_text("SYNTHETIC_ONE")
    metadata = tmp_path / "grant.json"
    assert grant_metadata(metadata, token) == (False, None)

    metadata.write_text(
        json.dumps(
            {
                "grant_id": 7,
                "expires_at": 9999999,
                "token_sha256": hashlib.sha256(token.read_bytes()).hexdigest(),
            }
        )
    )
    assert grant_metadata(metadata, token) == (True, 9999999)
    token.write_text("SYNTHETIC_TWO")
    assert grant_metadata(metadata, token) == (False, None)


@pytest.mark.parametrize("error", [FileNotFoundError, ValueError, KeyError])
def test_snapshot_still_alerts_when_worker_environment_is_unreadable(monkeypatch, error):
    from types import SimpleNamespace

    from publisher_worker import monitor

    def unreadable(_):
        raise error()

    monkeypatch.setattr(monitor, "read_environment", unreadable)
    monkeypatch.setattr(
        monitor.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="exit-code\n")
    )
    value = monitor.snapshot(17)
    assert value["service_result"] == "exit-code"
    assert value["grant_metadata_valid"] is False
    assert {notice[0] for notice in monitor.notices(value, 1000)} == {
        "worker_failure",
        "grant_metadata",
    }
