"""Compuerta, lectura autenticada y avisos, sin red ni credenciales reales."""

import base64
import json
import subprocess
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from publisher_worker import monitor, schedule_source
from publisher_worker.client import WorkerClient
from publisher_worker.gate import ZONE, Gate
from publisher_worker.outbox import Outbox


def at(hour, minute=0, day=10):
    return int(datetime(2027, 3, day, hour, minute, tzinfo=ZONE).timestamp())


def write(path, written, windows=(), missed=(), tenant=17):
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "tenant": tenant,
                "written_at": written,
                "windows": [list(w) for w in windows],
                "missed": list(missed),
            }
        )
    )


@pytest.fixture
def server(tmp_path):
    box = Outbox(tmp_path / "outbox.sqlite3", tenant_id=17)
    file = tmp_path / "schedule.json"
    gate = Gate(f"file://{file}", tmp_path / "gate.json", 17)
    return SimpleNamespace(box=box, file=file, gate=gate, path=tmp_path / "gate.json")


def ran(server, when):
    server.gate.succeeded(when)


def test_calls_only_from_one_minute_before_until_expiry(server):
    due = at(14, 30)
    write(server.file, at(13), [(due, due + 3600)])
    ran(server, at(13))
    for now, reason in [
        (due - 61, None),
        (due - 60, "window"),
        (due, "window"),
        (due + 3599, "window"),
    ]:
        assert server.gate.decide(server.box, now).reason == reason


def test_one_more_call_after_an_expired_window(server):
    due = at(14, 30)
    write(server.file, at(14), [(due, due + 3600)])
    ran(server, due + 3540)
    assert server.gate.decide(server.box, due + 3600).reason == "after_window"
    ran(server, due + 3600)
    write(server.file, due + 3600, missed=[due + 3600])
    assert server.gate.decide(server.box, due + 3660).reason is None


def test_first_run_and_daily_control(server):
    write(server.file, at(7))
    assert server.gate.decide(server.box, at(7)).reason == "daily_control"
    ran(server, at(7))
    assert server.gate.decide(server.box, at(8, 49)).reason is None
    # El temporizador puede saltarse el minuto exacto.
    assert server.gate.decide(server.box, at(8, 51)).reason == "daily_control"
    ran(server, at(8, 51))
    write(server.file, at(8, 51))
    assert server.gate.decide(server.box, at(22, 34)).reason is None
    # Segundo control, antes del tramo en que se publica.
    assert server.gate.decide(server.box, at(22, 35)).reason == "daily_control"
    ran(server, at(22, 35))
    write(server.file, at(22, 35))
    assert server.gate.decide(server.box, at(23, 59)).reason is None


def test_pending_outbox_always_calls(server):
    write(server.file, at(10))
    ran(server, at(10))
    claim = {"attempt_id": "a1", "claim_id": "c1"}
    assert server.box.reserve(claim, {"tenant_id": 17})
    assert server.gate.decide(server.box, at(11)).reason == "pending"
    server.gate.decide(server.box, at(12))
    assert json.loads(server.path.read_text())["pending_since"] == at(11)


@pytest.mark.parametrize(
    "setup, warning",
    [
        (lambda f: None, "schedule_missing"),
        (lambda f: f.write_text("no es json"), "schedule_invalid"),
        (lambda f: write(f, at(10), tenant=18), "schedule_invalid"),
        (lambda f: write(f, at(23, day=12)), "schedule_invalid"),
        (lambda f: f.mkdir(), "schedule_unreadable"),
        (lambda f: write(f, at(8, 50, day=9)), "schedule_stale"),
        (lambda f: write(f, at(8, 50)), "schedule_not_refreshed"),
    ],
)
def test_unusable_file_warns_and_follows_the_previous_timetable(server, setup, warning):
    setup(server.file)
    ran(server, at(10, 58))
    for now, reason in [
        (at(11, 0), None),
        (at(12, 1), "fallback"),
        (at(22, 34), "fallback"),  # 18:00 pendiente
    ]:
        decision = server.gate.decide(server.box, now)
        assert (decision.reason, decision.warning) == (reason, warning)
        if decision.call:
            ran(server, now)
    ran(server, at(22, 39))
    for now in (at(22, 40), at(23, 30), at(0, 59, day=11)):
        assert server.gate.decide(server.box, now).reason == "fallback"
    ran(server, at(0, 59, day=11))
    assert server.gate.decide(server.box, at(1, 0, day=11)).reason is None
    assert json.loads(server.path.read_text())["warning"]["reason"] == warning


def test_known_hours_survive_a_lost_file(server):
    due = at(15, 17)
    write(server.file, at(11), [(due, due + 3600)])
    ran(server, at(11))
    assert server.gate.decide(server.box, at(11, 1)).reason is None
    server.file.unlink()
    decision = server.gate.decide(server.box, due)
    assert (decision.reason, decision.warning) == ("window", "schedule_missing")


def test_expired_window_still_listed_keeps_calling_despite_clock_skew(server):
    due = at(14, 30)
    write(server.file, due + 3590, [(due, due + 3600)])
    for now in (due + 3601, due + 3661, due + 3721):
        ran(server, now - 60)
        assert server.gate.decide(server.box, now).reason == "after_window"


def test_frozen_file_does_not_call_every_minute(server):
    """Storage deja leer pero no escribir: el archivo se queda como estaba."""
    due = at(14, 30)
    write(server.file, at(14), [(due, due + 3600)])
    ran(server, at(14))
    calls = []
    for now in range(at(14, 1), at(14, 1) + 46 * 3600, 60):
        decision = server.gate.decide(server.box, now)
        if decision.call:
            calls.append((now, decision.reason))
            ran(server, now)
    late = {reason for now, reason in calls if now > due + 3600 + 360}
    assert late <= {"fallback", "daily_control"}
    assert not [now for now, _ in calls if at(19) <= now < at(22, 35)]
    # La ventana, el horario de respaldo de dos noches y poco más.
    assert len(calls) < 380


def test_remembered_window_is_retried_within_the_clock_margin(server):
    due = at(14, 30)
    write(server.file, at(14), [(due, due + 3600)])
    ran(server, at(14))
    server.gate.decide(server.box, at(14, 1))
    server.file.unlink()
    ran(server, due + 3601)
    assert server.gate.decide(server.box, due + 3660).reason == "after_window"
    ran(server, due + 3900)
    assert server.gate.decide(server.box, due + 3960).reason is None


def test_bad_file_with_an_expired_window_reports_a_possible_loss(server):
    due = at(14, 30)
    write(server.file, at(14), [(due, due + 3600)])
    ran(server, at(14))
    server.gate.decide(server.box, at(14, 1))
    assert "possibly_missed" not in json.loads(server.path.read_text())
    server.file.write_text("roto")
    server.gate.decide(server.box, due + 3599)
    assert json.loads(server.path.read_text())["possibly_missed"] == []
    server.gate.decide(server.box, due + 3600)
    state = json.loads(server.path.read_text())
    assert state["possibly_missed"] == [due + 3600]
    value = healthy(due + 3600, **{k: state[k] for k in ("possibly_missed",)})
    (notice,) = monitor.notices(value, due + 3600)
    assert notice[0] == f"maybe_missed:{due + 3600}"
    assert "pudo caducar; revisar" in notice[2]


def test_changed_token_or_failed_call_is_never_taken_as_proven(tmp_path):
    box = Outbox(tmp_path / "outbox.sqlite3", tenant_id=17)
    file, state = tmp_path / "schedule.json", tmp_path / "gate.json"
    write(file, at(10))
    old = Gate(f"file://{file}", state, 17, token="SYNTHETIC_ONE")
    assert old.decide(box, at(10)).call
    old.succeeded(at(10))
    assert old.decide(box, at(10, 1)).reason is None
    new = Gate(f"file://{file}", state, 17, token="SYNTHETIC_TWO")
    # Sin confirmar la consulta, cada barrido insiste.
    for minute in (2, 3):
        assert new.decide(box, at(10, minute)).reason == "credential_changed"
    new.succeeded(at(10, 3))
    assert new.decide(box, at(10, 4)).reason is None
    assert "SYNTHETIC" not in state.read_text()
    # Una consulta que no terminó bien se repite con el mismo token.
    write(file, at(10), [(at(10, 6), at(10, 7))])
    assert new.decide(box, at(10, 5)).reason == "window"
    write(file, at(10, 8))
    assert new.decide(box, at(10, 20)).reason == "unconfirmed"


def test_corrupt_state_or_internal_error_calls(server):
    write(server.file, at(7))
    server.path.write_text("{")
    assert server.gate.decide(server.box, at(7)).call
    broken = SimpleNamespace(active=lambda: (_ for _ in ()).throw(OSError()))
    assert server.gate.decide(broken, at(7)).reason == "gate_error"


def test_gate_is_absent_without_configuration(monkeypatch, tmp_path):
    monkeypatch.delenv("EIKON_PUBLISHER_SCHEDULE_URI", raising=False)
    assert Gate.from_environment(17, str(tmp_path / "outbox"), "SYNTHETIC") is None


def test_client_waits_for_cold_start():
    client = WorkerClient("https://worker.invalid", "SYNTHETIC", tenant_id=17)
    try:
        assert client.http.timeout.read == 60 and client.http.timeout.connect == 5
    finally:
        client.close()


@pytest.fixture
def credentials(tmp_path):
    pem = subprocess.run(
        [schedule_source.OPENSSL, "genrsa", "2048"], capture_output=True, text=True, check=True
    ).stdout
    path = tmp_path / "reader.json"
    path.write_text(
        json.dumps(
            {
                "type": "service_account",
                "client_email": "reader@example.invalid",
                "private_key": pem,
                "token_uri": schedule_source.TOKEN_URI,
            }
        )
    )
    public = tmp_path / "public.pem"
    subprocess.run(
        [schedule_source.OPENSSL, "rsa", "-pubout", "-out", str(public)],
        input=pem,
        text=True,
        capture_output=True,
        check=True,
    )
    return path, public


def google(status=200, seen=None):
    def handle(request):
        if seen is not None:
            seen.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "SYNTHETIC_ACCESS"})
        return httpx.Response(status, content=b"{}")

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_reads_one_object_with_a_signed_read_only_assertion(credentials, tmp_path):
    path, public = credentials
    seen = []
    with google(seen=seen) as http:
        raw = schedule_source.read("gs://bucket/dir/tenant-17.json", str(path), 1000, http=http)
    assert raw == b"{}"
    assertion = parse_qs(seen[0].content.decode())["assertion"][0]
    head, claims, signature = assertion.split(".")

    def decode(part):
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(decode(claims))["scope"].endswith("devstorage.read_only")
    (tmp_path / "sig").write_bytes(decode(signature))
    subprocess.run(
        [
            *(schedule_source.OPENSSL, "dgst", "-sha256", "-verify", str(public)),
            *("-signature", str(tmp_path / "sig")),
        ],
        input=f"{head}.{claims}".encode(),
        capture_output=True,
        check=True,
    )
    assert seen[1].method == "GET"
    assert seen[1].url.raw_path == b"/storage/v1/b/bucket/o/dir%2Ftenant-17.json?alt=media"
    assert seen[1].headers["Authorization"] == "Bearer SYNTHETIC_ACCESS"


@pytest.mark.parametrize(
    "status, reason",
    [(404, "schedule_missing"), (403, "schedule_unreadable"), (500, "schedule_unreadable")],
)
def test_google_failures_are_closed_codes(credentials, status, reason):
    with google(status) as http, pytest.raises(schedule_source.ScheduleError) as error:
        schedule_source.read("gs://bucket/object", str(credentials[0]), 1000, http=http)
    assert error.value.reason == reason


def test_credentials_for_another_token_endpoint_are_never_sent(credentials):
    path = credentials[0]
    path.write_text(path.read_text().replace("oauth2.googleapis.com", "other.invalid"))
    seen = []
    with google(seen=seen) as http, pytest.raises(schedule_source.ScheduleError):
        schedule_source.read("gs://bucket/object", str(path), 1000, http=http)
    assert seen == []


def healthy(now, **gate):
    return {
        "failure_at": 0,
        "service_result": "success",
        "grant_metadata_valid": True,
        "grant_expires_at": now + 10**8,
        "timer_active": True,
        "timer_enabled": True,
        "schedule_configured": True,
        "gate": {"last_run_at": now, "missed": []} | gate,
    }


def test_stopped_timer_and_stale_heartbeat_alert_and_realert(tmp_path):
    now, state, sent = at(10), tmp_path / "state.json", []
    stopped = healthy(now, last_run_at=now - 601) | {"timer_active": False}
    # La primera lectura avisa del latido viejo; el temporizador espera confirmación.
    assert monitor.notify_snapshot(stopped, state, sent.append, now) == 1
    assert monitor.notify_snapshot(stopped, state, sent.append, now + 60) == 1
    assert "no está activo" in sent[-1]
    assert monitor.notify_snapshot(stopped, state, sent.append, now + 120) == 0
    assert monitor.notify_snapshot(healthy(now + 180), state, sent.append, now + 180) == 0
    again = healthy(now + 240) | {"timer_enabled": False}
    assert monitor.notify_snapshot(again, state, sent.append, now + 240) == 0
    assert monitor.notify_snapshot(healthy(now + 300), state, sent.append, now + 300) == 0
    assert monitor.notify_snapshot(again, state, sent.append, now + 360) == 0
    assert monitor.notify_snapshot(again, state, sent.append, now + 420) == 1
    # Un barrido largo en curso no es un temporizador detenido.
    busy = healthy(now, last_run_at=now - 900) | {"service_running": True}
    assert monitor.notices(busy, now) == []


def test_missed_publication_alerts_exactly_once(tmp_path):
    now, state, sent = at(10), tmp_path / "state.json", []
    value = healthy(now, missed=[now - 100])
    assert monitor.notify_snapshot(value, state, sent.append, now) == 1
    later = healthy(now + 3 * 86400, missed=[now - 100])
    assert monitor.notify_snapshot(later, state, sent.append, now + 3 * 86400) == 0
    assert "caducó sin enviarse" in sent[0]


def test_schedule_warning_and_stuck_outbox():
    now = at(10)
    value = healthy(now, warning={"reason": "schedule_stale", "at": now}, pending_since=now - 7201)
    keys = [notice[0] for notice in monitor.notices(value, now)]
    assert keys == ["schedule_warning", "outbox_stuck"]


def test_old_snapshot_without_new_fields_is_still_accepted():
    old = {"failure_at": 0, "service_result": "success", "grant_metadata_valid": True}
    assert monitor.notices(old | {"grant_expires_at": 10**10}, at(10)) == []


def test_unreachable_server_alerts_fast_near_the_hour_and_later_otherwise(tmp_path):
    due, sent = at(14, 30), []
    near, far = tmp_path / "near.json", tmp_path / "far.json"
    value = healthy(at(14), windows=[[due, due + 3600]])
    monitor.remember_server(near, value)
    assert monitor.notify_unreachable(near, sent.append, at(14, 5)) == 0
    assert monitor.notify_unreachable(near, sent.append, at(14, 7)) == 1
    assert monitor.notify_unreachable(near, sent.append, at(14, 8)) == 0
    assert monitor.notify_unreachable(near, sent.append, at(15, 7)) == 1
    assert "publicación cerca" in sent[0]
    assert monitor.notify_unreachable(far, sent.append, at(10)) == 0
    assert monitor.notify_unreachable(far, sent.append, at(10, 29)) == 0
    assert monitor.notify_unreachable(far, sent.append, at(10, 30)) == 1
    monitor.remember_server(far, value)
    assert "_ssh" not in json.loads(far.read_text())


def test_unreachable_alert_is_retried_when_telegram_fails(tmp_path):
    state = tmp_path / "state.json"
    monitor.save_json(state, {"_ssh": {"since": at(10)}})

    def rejected(_):
        raise OSError

    with pytest.raises(OSError):
        monitor.notify_unreachable(state, rejected, at(11))
    sent = []
    assert monitor.notify_unreachable(state, sent.append, at(11, 1)) == 1


@pytest.mark.parametrize(
    "failure", [subprocess.TimeoutExpired("ssh", 35), subprocess.CalledProcessError(255, "ssh")]
)
def test_watch_no_longer_fails_silently(monkeypatch, tmp_path, failure):
    def broken(*_args, **_kwargs):
        raise failure

    sent, state = [], tmp_path / "state.json"
    monitor.save_json(state, {"_ssh": {"since": 0}})
    monkeypatch.setattr(monitor.subprocess, "run", broken)
    monkeypatch.setattr(monitor, "telegram_sender", lambda _: sent.append)
    with pytest.raises(type(failure)):
        monitor.watch(17, "server2", state, tmp_path / "env")
    assert len(sent) == 1 and "no responde por SSH" in sent[0]


def test_simulation_marks_every_sample():
    sent = []
    assert monitor.simulate(sent.append, at(10)) == 6
    assert len(sent) == 6 and all(m.startswith("[PRUEBA SIMULADA] ") for m in sent)


def test_snapshot_reads_timer_and_heartbeat(monkeypatch, tmp_path):
    (tmp_path / "gate.json").write_text('{"last_run_at": 5, "token_sha256": "SYNTHETIC"}')
    config = {
        "EIKON_PUBLISHER_SCHEDULE_URI": "gs://bucket/object",
        "EIKON_PUBLISHER_OUTBOX": str(tmp_path / "outbox.sqlite3"),
    }
    monkeypatch.setattr(monitor, "read_environment", lambda _: config)

    def systemctl(command, **_kwargs):
        if command[2].endswith(".timer"):
            return SimpleNamespace(stdout="ActiveState=inactive\nUnitFileState=enabled\n")
        if "--value" in command:
            return SimpleNamespace(stdout="success\n")
        return SimpleNamespace(stdout="ActiveState=activating\n")

    monkeypatch.setattr(monitor.subprocess, "run", systemctl)
    value = monitor.snapshot(17)
    assert value["timer_active"] is False and value["timer_enabled"] is True
    assert value["service_running"] is True and value["service_result"] == "success"
    assert value["gate"] == {"last_run_at": 5}
