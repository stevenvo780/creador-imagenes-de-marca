"""Copia local completa: programar → archivo → compuerta → claim → plataforma falsa → reporte.

Base de prueba, archivo ``file://``, API en memoria y plataforma falsa. Cualquier
conexión de red falla, así que no puede tocar Eikón, Google ni una página real.
"""

import asyncio
import base64
import dataclasses
import json
import socket
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import publisher_worker.__main__ as entry
from publisher_worker.client import WorkerClient
from publisher_worker.gate import ZONE
from publisher_worker.monitor import notices
from webapp.publications import schedule_signal
from webapp.publications.auth import issue_grant, resolve_grant
from webapp.publications.campaigns import archive_campaign
from webapp.publications.contracts import Conflict
from webapp.publications.decisions import append_ai_decision
from webapp.tests import test_publication_delivery_concurrency as shared
from webapp.tests.test_publication_campaigns import campaign, freeze
from webapp.tests.test_publication_decisions import evaluated

campaign_case = shared.campaign_case
campaign_clients = shared.campaign_clients
isolated_db = shared.isolated_db
history = shared.history


def bogota(day, hour, minute=0):
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).timestamp())


class FakePlatform:
    """Sustituye el transporte HTTP de los adaptadores; sólo anota lo recibido."""

    def __init__(self):
        self.posts = []

    def request(self, method, url, **kwargs):
        assert method == "POST", "sin conciliación en esta prueba"
        self.posts.append(url)
        return httpx.Response(200, json={"id": "99", "post_id": "42_99"})

    def close(self):
        pass


class Copy:
    """Eikón y server2 de mentira, con un reloj común controlado por la prueba."""

    def __init__(self, case, tmp_path, monkeypatch, capsys):
        url, (a, _), app = case
        self.url, self.a, self.app, self.capsys = url, a, app, capsys
        app.state.settings = dataclasses.replace(
            app.state.settings, publication_vault_key=base64.b64encode(b"k" * 32).decode()
        )
        tomorrow = datetime.now(ZONE).date() + timedelta(days=1)
        self.day, self.now = tomorrow, bogota(tomorrow, 14)
        self.due = bogota(tomorrow, 16)
        monkeypatch.setattr(time, "time", lambda: self.now)

        def offline(*_args, **_kwargs):
            raise AssertionError("la prueba no puede abrir conexiones")

        monkeypatch.setattr(socket.socket, "connect", offline)
        monkeypatch.setattr(socket, "getaddrinfo", offline)

        # Storage nunca se escribe desde el bucle de eventos de la API.
        self.on_loop, replace = [], schedule_signal._FileObject.replace

        def watched(target, *args):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                self.on_loop.append(False)
            else:
                self.on_loop.append(True)
            return replace(target, *args)

        monkeypatch.setattr(schedule_signal._FileObject, "replace", watched)

        self.file = tmp_path / f"tenant-{a['tenant']}.json"
        monkeypatch.setenv(
            "EIKON_PUBLISHER_SCHEDULE_URI", f"file://{tmp_path}/tenant-{{tenant}}.json"
        )
        worker_token, _ = issue_grant(
            url, a["tenant"], a["owner"], "worker", "server2", 1, self.now + 200000
        )
        token_file = self.token_file = tmp_path / "token"
        token_file.write_text(worker_token)
        self.outbox = tmp_path / "server2" / "outbox.sqlite3"
        for name, value in {
            "ENABLED": "1",
            "TENANT": str(a["tenant"]),
            "TOKEN_FILE": str(token_file),
            "GRAPH_VERSION": "v24.0",
            "ORIGIN": "https://testserver",
            "OUTBOX": str(self.outbox),
        }.items():
            monkeypatch.setenv("EIKON_PUBLISHER_" + name, value)

        self.requests, self.platform, self.down = [], FakePlatform(), False
        self.bridge = TestClient(app, base_url="https://testserver")

        def handle(request):
            if self.down:
                raise httpx.ConnectError("eikon caído")
            self.requests.append(request.url.path.rsplit("/worker", 1)[1])
            response = self.bridge.request(
                request.method,
                str(request.url),
                headers=dict(request.headers),
                content=request.content,
            )
            return httpx.Response(response.status_code, content=response.content)

        def client(origin, token, *, tenant_id):
            http = httpx.Client(transport=httpx.MockTransport(handle))
            return WorkerClient(origin, token, tenant_id=tenant_id, http=http)

        monkeypatch.setattr(entry, "WorkerClient", client)
        monkeypatch.setattr(entry, "HTTPTransport", lambda: self.platform)

    def freeze(self):
        """Revisión de Facebook para las 16:00 de mañana."""
        history(vars(self))
        self.campaign = campaign(self.url, self.a)
        scheduled_at = datetime.fromtimestamp(self.due, UTC).isoformat()
        return freeze(self.url, self.a, self.campaign, scheduled_at=scheduled_at)

    def approve(self, revision):
        token, _ = issue_grant(
            self.url,
            self.a["tenant"],
            self.a["owner"],
            "reviewer",
            "own-codex",
            1,
            self.now + 200000,
        )
        principal = resolve_grant(self.url, token, "reviewer", self.now)
        case = {
            "url": self.url,
            "a": self.a,
            "revision": revision,
            "principal": principal,
            "now": self.now,
            "app": self.app,
        }
        append_ai_decision(self.url, principal, evaluated(case), self.now)

    def program(self, revision):
        return self.a["client"].post(
            f"/api/v1/publications/calendar/revisions/{revision['id']}/schedule", json={}
        )

    def server2(self, at):
        """Un barrido del temporizador; devuelve su línea de journal y las llamadas."""
        self.now, before = at, len(self.requests)
        self.capsys.readouterr()
        entry.main()
        return json.loads(self.capsys.readouterr().out.splitlines()[-1]), self.requests[before:]

    def document(self):
        return json.loads(self.file.read_text())

    def warning(self):
        return json.loads(self.outbox.with_name("gate.json").read_text())["warning"]

    def alerts(self):
        """Avisos aparte del archivo ausente antes del primer control."""
        gate = json.loads(self.outbox.with_name("gate.json").read_text())
        gate.pop("warning", None)
        value = {
            "failure_at": 0,
            "service_result": "success",
            "grant_metadata_valid": True,
            "grant_expires_at": self.now + 10**8,
            "schedule_configured": True,
            "gate": gate,
        }
        return [key for key, _, _ in notices(value, self.now)]

    def delivery(self):
        return self.a["client"].get("/api/v1/publications/calendar").json()["items"][0]


@pytest.fixture
def copy(campaign_case, tmp_path, monkeypatch, capsys):
    value = Copy(campaign_case, tmp_path, monkeypatch, capsys)
    yield value
    value.bridge.close()


def test_scheduled_publication_travels_the_whole_path(copy):
    revision = copy.freeze()
    copy.approve(revision)

    # Antes de programar nada: el primer barrido es el control y crea el archivo.
    first = copy.now
    line, calls = copy.server2(first)
    assert calls == ["/claims"]
    assert line == {"state": "idle", "processed": 0, "schedule_warning": "schedule_missing"}
    assert copy.document()["windows"] == []

    assert copy.program(revision).status_code == 200
    assert copy.document()["windows"] == [[copy.due, copy.due + 3600]]

    for moment in (copy.now + 60, copy.due - 600, copy.due - 61):
        assert copy.server2(moment) == ({"state": "waiting"}, [])

    line, calls = copy.server2(copy.due - 60)
    assert calls == ["/claims"] and line["state"] == "idle" and not copy.platform.posts

    line, calls = copy.server2(copy.due + 5)
    assert line == {"state": "completed_sweep", "processed": 1}
    assert [path.rsplit("/", 1)[-1] for path in calls] == [
        "claims",
        calls[1].rsplit("/", 1)[-1],
        "original",
        "credential",
        "start",
        "reports",
        "claims",
    ]
    assert copy.platform.posts == ["https://graph.facebook.com/v24.0/page-42/photos"]
    assert copy.delivery()["state"] == "published"
    assert copy.document()["windows"] == [] and copy.document()["missed"] == []

    assert copy.server2(copy.due + 120) == ({"state": "waiting"}, [])
    assert len(copy.platform.posts) == 1 and copy.alerts() == []

    evening = bogota(copy.day, 22, 35)
    assert copy.server2(evening)[1] == ["/claims"]
    control = bogota(copy.day + timedelta(days=1), 8, 50)
    assert copy.server2(control - 60) == ({"state": "waiting"}, [])
    assert copy.server2(control)[1] == ["/claims"]
    assert copy.document()["written_at"] == control
    assert copy.server2(control + 60) == ({"state": "waiting"}, [])
    # Ningún aviso nuevo después del archivo ausente inicial.
    assert copy.warning() == {"reason": "schedule_missing", "at": first}
    assert copy.on_loop and not any(copy.on_loop)


def test_renewed_or_invalid_token_is_proven_before_reporting_success(copy, capsys):
    copy.server2(copy.now)
    start, good = copy.now, copy.token_file.read_text()
    assert copy.server2(start + 60) == ({"state": "waiting"}, [])

    copy.token_file.write_text("SYNTHETIC_INVALID")
    for moment in (start + 120, start + 180):
        with pytest.raises(SystemExit) as failed:
            copy.server2(moment)
        assert failed.value.code == 1
        line = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert line["state"] == "failed" and line["http_status"] in (401, 403)

    copy.token_file.write_text(good)
    # Volver al token bueno no basta: la última consulta falló.
    assert copy.server2(start + 240)[1] == ["/claims"]
    assert copy.server2(start + 300) == ({"state": "waiting"}, [])

    renewed, _ = issue_grant(
        copy.url, copy.a["tenant"], copy.a["owner"], "worker", "renewed", 1, copy.now + 200000
    )
    copy.token_file.write_text(renewed)
    line, calls = copy.server2(start + 360)
    assert calls == ["/claims"] and line["state"] == "idle"
    assert copy.server2(start + 420) == ({"state": "waiting"}, [])


def test_archived_campaign_reaches_the_claim_but_can_never_publish(copy):
    """La prueba propuesta para producción: retenida de forma irreversible."""
    revision = copy.freeze()
    archive_campaign(copy.url, copy.a["tenant"], copy.a["owner"], copy.campaign["id"])
    copy.server2(copy.now)
    response = copy.program(revision)
    assert response.json()["state"] == "held"
    assert "campaign_archived" in response.json()["hold_reasons"]
    # Ni siquiera admite una aprobación posterior.
    with pytest.raises(Conflict, match="candidate_stale"):
        copy.approve(revision)
    assert copy.document()["windows"] == [[copy.due, copy.due + 3600]]

    for moment in (copy.due - 60, copy.due, copy.due + 1800, copy.due + 3599):
        line, calls = copy.server2(moment)
        assert calls == ["/claims"] and line == {"state": "idle", "processed": 0}

    assert copy.server2(copy.due + 3600)[1] == ["/claims"]
    assert copy.delivery()["state"] == "expired"
    assert copy.document()["missed"] == [copy.due + 3600]
    assert copy.server2(copy.due + 3660) == ({"state": "waiting"}, [])
    assert copy.alerts() == [f"missed:{copy.due + 3600}"]
    assert copy.platform.posts == []


def test_publication_lost_while_eikon_is_down_is_recorded_and_alerted(copy):
    revision = copy.freeze()
    copy.approve(revision)
    copy.server2(copy.now)
    assert copy.program(revision).status_code == 200
    copy.server2(copy.now + 60)

    copy.down = True
    with pytest.raises(SystemExit):
        copy.server2(copy.due)
    copy.down = False

    assert copy.server2(copy.due + 7200)[1] == ["/claims"]
    assert copy.delivery()["state"] == "expired"
    copy.server2(copy.due + 7260)
    assert f"missed:{copy.due + 3600}" in copy.alerts()
    assert copy.platform.posts == []
