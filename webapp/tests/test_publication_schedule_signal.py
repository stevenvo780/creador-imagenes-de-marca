"""Archivo de horas que escribe Eikón: cada cambio, fallos y escrituras cruzadas."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.api_core.exceptions import PreconditionFailed

from webapp.api import publication_reviewer as publication_reviewer_api
from webapp.api import publication_worker as publication_worker_api
from webapp.api.publications import publication_owner
from webapp.publications import deliveries, media_delivery, schedule_signal
from webapp.publications.auth import publication_reviewer, publication_worker
from webapp.publications.campaigns import archive_campaign
from webapp.publications.schedule_signal import ScheduleSignalUnavailable
from webapp.tests import test_publication_decisions as decisions
from webapp.tests import test_publication_delivery_concurrency as shared
from webapp.tests.test_publication_campaigns import freeze
from webapp.tests.test_publication_delivery_concurrency import history, prepared, scheduled

campaign_case = shared.campaign_case
campaign_clients = shared.campaign_clients
delivery_case = shared.delivery_case
isolated_db = shared.isolated_db
decision_case = decisions.decision_case


@pytest.fixture
def signal(delivery_case, tmp_path, monkeypatch):
    monkeypatch.setenv(schedule_signal.ENV, f"file://{tmp_path}/tenant-{{tenant}}.json")
    case = delivery_case
    file = tmp_path / f"tenant-{case['a']['tenant']}.json"
    return case, file


def read(file):
    return json.loads(file.read_text())


def test_nothing_is_written_without_the_variable(delivery_case, monkeypatch):
    monkeypatch.delenv(schedule_signal.ENV, raising=False)
    monkeypatch.setattr(schedule_signal, "_target", lambda *_: pytest.fail("no debe escribir"))
    assert scheduled(delivery_case)["state"] == "scheduled"


def test_schedule_and_cancel_refresh_only_hours(signal):
    c, file = signal
    row = scheduled(c)
    assert read(file) == {
        "version": 1,
        "tenant": c["a"]["tenant"],
        "written_at": c["now"],
        "windows": [[row["due_at"], row["expires_at"]]],
        "missed": [],
    }
    deliveries.cancel_delivery(c["url"], c["a"]["tenant"], c["a"]["owner"], row["id"], c["now"] + 1)
    assert read(file)["windows"] == [] and read(file)["written_at"] == c["now"] + 1


def test_hold_keeps_the_window_and_expiry_becomes_missed(signal):
    c, file = signal
    claim = prepared(c)
    file.unlink()
    deliveries.hold_claim(
        c["url"], c["worker"], claim["claim_id"], claim["contract_hash"], "requires_auth", c["now"]
    )
    (window,) = read(file)["windows"]
    assert deliveries.claim_due(c["url"], c["worker"], window[1]) is None
    assert read(file)["windows"] == [] and read(file)["missed"] == [window[1]]
    later = window[1] + schedule_signal.MISSED_SECONDS
    assert schedule_signal.document(c["url"], c["a"]["tenant"], later)["missed"] == []


def test_claim_and_report_refresh(signal):
    c, file = signal
    claim = prepared(c)
    assert len(read(file)["windows"]) == 1
    deliveries.start_attempt(
        c["url"], c["worker"], claim["claim_id"], claim["contract_hash"], c["now"]
    )
    deliveries.report_attempt(
        c["url"],
        c["worker"],
        claim["attempt_id"],
        "worker:1",
        {
            "state": "published",
            "remote_id": "42_99",
            "permalink": None,
            "evidence": {"receipt_sha256": "a" * 64},
        },
        c["now"] + 2,
    )
    assert read(file)["windows"] == [] and read(file)["written_at"] == c["now"] + 2


def test_superseding_a_revision_drops_its_window(signal):
    c, file = signal
    scheduled(c)
    revision = c["revision"]
    freeze(
        c["url"],
        c["a"],
        {"id": revision["snapshot"]["campaign_id"]},
        supersedes_revision_id=revision["id"],
        supersedes_contract_hash=revision["contract_hash"],
        caption="Nueva hora",
    )
    assert read(file)["windows"] == []


def calendar(c):
    return deliveries.list_calendar(c["url"], c["a"]["tenant"], c["a"]["owner"])["items"]


def test_failed_write_on_scheduling_commits_nothing_and_retry_works(signal, monkeypatch):
    c, file = signal
    history(c)
    path = f"/api/v1/publications/calendar/revisions/{c['revision']['id']}/schedule"
    monkeypatch.setenv(schedule_signal.ENV, f"file://{file.parent}/missing/{{tenant}}.json")
    failed = c["a"]["client"].post(path, json={})
    assert failed.status_code == 503
    assert failed.json() == {"detail": "schedule_signal_unavailable"}
    assert calendar(c) == []
    monkeypatch.setenv(schedule_signal.ENV, f"file://{file.parent}/tenant-{{tenant}}.json")
    for _ in range(2):
        assert c["a"]["client"].post(path, json={}).status_code == 200
    assert len(calendar(c)) == 1 and len(read(file)["windows"]) == 1


def schedule(c):
    return deliveries.schedule_revision(c["url"], c["a"]["tenant"], c["revision"]["id"], c["now"])


class Died(BaseException):
    """La instancia desaparece: nada captura esto."""


def test_dying_before_commit_leaves_only_an_extra_window(signal, monkeypatch):
    c, file = signal
    history(c)
    replace = schedule_signal._FileObject.replace

    def die(target, *args):
        replace(target, *args)
        raise Died

    monkeypatch.setattr(schedule_signal._FileObject, "replace", die)
    with pytest.raises(Died):
        schedule(c)
    assert calendar(c) == [] and len(read(file)["windows"]) == 1


def test_dying_after_commit_keeps_the_window(signal, monkeypatch):
    c, file = signal
    history(c)
    publish = deliveries.publish_schedule

    def die(*args, **kwargs):
        if not kwargs.get("required"):
            raise Died
        publish(*args, **kwargs)

    monkeypatch.setattr(deliveries, "publish_schedule", die)
    with pytest.raises(Died):
        schedule(c)
    (row,) = calendar(c)
    assert read(file)["windows"] == [[row["due_at"], row["expires_at"]]]


def test_no_other_writer_can_drop_a_window_before_commit(signal, monkeypatch):
    c, file = signal
    history(c)
    replace = schedule_signal._FileObject.replace
    others, blocked = [], []

    def interleave(target, *args):
        done = replace(target, *args)
        if not others:
            # Como un claim que termina justo ahora y refresca el archivo.
            other = threading.Thread(
                target=schedule_signal.publish, args=(c["url"], c["a"]["tenant"], c["now"])
            )
            others.append(other)
            other.start()
            other.join(0.5)
            blocked.append(other.is_alive() and len(read(file)["windows"]) == 1)
        return done

    monkeypatch.setattr(schedule_signal._FileObject, "replace", interleave)
    schedule(c)
    others[0].join(10)
    assert blocked == [True] and not others[0].is_alive()
    assert len(read(file)["windows"]) == 1


def test_retrying_the_evaluation_after_503_schedules_it(decision_case, tmp_path, monkeypatch):
    c = decision_case
    history(c)
    material, answer = decisions.delivered(c), decisions.response()
    payload = {
        "expected_contract_hash": c["revision"]["contract_hash"],
        "policy_version": 1,
        "material_hashes": material["material_hashes"],
        "model_receipt": decisions.receipt(c, material, answer),
        "response": answer,
    }
    route = f"/api/v1/publications/reviewer/candidates/{c['revision']['id']}/evaluations"
    headers = {"Authorization": f"Bearer {c['token']}"}
    # Sin la cookie del dueño: el revisor sólo presenta su token.
    client = TestClient(c["app"])
    monkeypatch.setenv(schedule_signal.ENV, f"file://{tmp_path}/missing/{{tenant}}.json")
    failed = client.post(route, headers=headers, json=payload)
    assert (failed.status_code, failed.json()) == (503, {"detail": "schedule_signal_unavailable"})
    assert calendar(c) == []
    monkeypatch.setenv(schedule_signal.ENV, f"file://{tmp_path}/{{tenant}}.json")
    retried = client.post(route, headers=headers, json=payload)
    assert retried.status_code == 201 and retried.json()["delivery"]["state"] == "scheduled"
    assert len(read(tmp_path / f"{c['a']['tenant']}.json")["windows"]) == 1


def test_storage_has_a_total_deadline(delivery_case, monkeypatch):
    c = delivery_case
    clock, timeouts = [100.0], []

    class Slow(Bucket):
        def get_blob(self, _name, *, timeout, retry):
            timeouts.append((timeout, retry.timeout))
            clock[0] += 4

        def upload(self, _body, **_kwargs):
            raise PreconditionFailed("changed")

    monkeypatch.setattr(schedule_signal.time, "monotonic", lambda: clock[0])
    bucket = Slow()
    monkeypatch.setattr(schedule_signal, "_gcs_client", SimpleNamespace(bucket=lambda _: bucket))
    monkeypatch.setenv(schedule_signal.ENV, "gs://bucket/tenant-{tenant}.json")
    with pytest.raises(ScheduleSignalUnavailable):
        schedule_signal.publish(c["url"], c["a"]["tenant"], c["now"], required=True)
    assert timeouts == [(5, 10.0), (5, 6.0), (2.0, 2.0)]


@pytest.mark.parametrize("uri", ["file:///nonexistent/{tenant}", "gs://bucket/without-tenant"])
def test_other_changes_never_fail_because_of_the_file(signal, monkeypatch, caplog, uri):
    c, _ = signal
    row = scheduled(c)
    monkeypatch.setenv(schedule_signal.ENV, uri)
    assert deliveries.claim_due(c["url"], c["worker"], c["now"])
    cancelled = deliveries.cancel_delivery(
        c["url"], c["a"]["tenant"], c["a"]["owner"], row["id"], c["now"]
    )
    assert cancelled["state"] == "cancelled"
    assert "schedule_signal_write_failed" in caplog.text and "nonexistent" not in caplog.text
    with pytest.raises(ScheduleSignalUnavailable):
        deliveries.schedule_revision(c["url"], c["a"]["tenant"], c["revision"]["id"], c["now"])


def test_archived_campaign_is_held_for_good(signal):
    c, file = signal
    archive_campaign(
        c["url"], c["a"]["tenant"], c["a"]["owner"], c["revision"]["snapshot"]["campaign_id"]
    )
    row = scheduled(c)
    assert row["state"] == "held" and "campaign_archived" in row["hold_reasons"]
    assert len(read(file)["windows"]) == 1
    assert deliveries.claim_due(c["url"], c["worker"], c["now"]) is None


class Bucket:
    """Objeto de GCS en memoria con precondición de generación."""

    def __init__(self):
        self.generation, self.body, self.interfere = 0, None, None

    def get_blob(self, _name, **_kwargs):
        value = None if self.body is None else SimpleNamespace(generation=self.generation)
        if self.interfere:
            action, self.interfere = self.interfere, None
            action()
        return value

    def blob(self, _name):
        return SimpleNamespace(upload_from_string=self.upload)

    def upload(self, body, *, if_generation_match, **_kwargs):
        if if_generation_match != self.generation:
            raise PreconditionFailed("changed")
        self.body, self.generation = body, self.generation + 1


def test_slow_writer_cannot_overwrite_newer_hours(delivery_case, monkeypatch):
    c = delivery_case
    monkeypatch.delenv(schedule_signal.ENV, raising=False)
    row = scheduled(c)
    bucket = Bucket()
    monkeypatch.setattr(schedule_signal, "_gcs_client", SimpleNamespace(bucket=lambda _: bucket))
    monkeypatch.setenv(schedule_signal.ENV, "gs://bucket/tenant-{tenant}.json")
    # Mientras un claim tiene tomada la generación, el dueño cancela y escribe.
    bucket.interfere = lambda: deliveries.cancel_delivery(
        c["url"], c["a"]["tenant"], c["a"]["owner"], row["id"], c["now"]
    )
    schedule_signal.publish(c["url"], c["a"]["tenant"], c["now"], required=True)
    assert json.loads(bucket.body)["windows"] == [] and bucket.generation == 2


def test_routes_that_wait_for_the_lock_leave_the_event_loop(delivery_case, monkeypatch):
    """Quien programa retiene el lock mientras escribe: nadie debe esperarlo en el bucle."""
    c, app, on_loop = delivery_case, delivery_case["app"], {}

    def fake(name, result):
        def call(*_args, **_kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_loop[name] = False
            else:
                on_loop[name] = True
            return dict(result)

        return call

    monkeypatch.setenv("EIKON_PUBLICATION_MEDIA_DELIVERY_ENABLED", "1")
    monkeypatch.setenv("EIKON_PUBLICATION_MEDIA_ORIGIN", "https://media.invalid")
    monkeypatch.setattr(publication_worker_api, "service_key", lambda _: b"synthetic")
    for module, name, result in [
        (deliveries, "start_attempt", {}),
        (deliveries, "claim_credential", {}),
        (deliveries, "reconciliation_credential", {}),
        (deliveries, "reconcile_attempt", {}),
        (media_delivery, "issue_media_ticket", {"ticket": "synthetic"}),
        (publication_reviewer_api, "submit_evaluation", {"decision": {"outcome": "reject"}}),
    ]:
        monkeypatch.setattr(module, name, fake(name, result))
    who = {"tenant_id": c["a"]["tenant"], "user_id": c["a"]["owner"]}
    for dependency in (publication_worker, publication_owner, publication_reviewer):
        monkeypatch.setitem(app.dependency_overrides, dependency, lambda: who)
    client = TestClient(app, base_url="https://testserver")
    report = {"event_key": "e", "result": {}, "confirmation": {}}
    evaluation = {
        "expected_contract_hash": "h",
        "policy_version": 1,
        "material_hashes": {},
        "model_receipt": {},
        "response": {},
    }
    for path, body in [
        ("worker/claims/x/start", {"contract_hash": "h"}),
        ("worker/claims/x/credential", {}),
        ("worker/attempts/x/reconciliation-credential", {}),
        ("worker/attempts/x/media-ticket", {}),
        ("calendar/attempts/x/reconcile", report),
        ("calendar/attempts/x/withdrawal", report),
        ("reviewer/candidates/1/evaluations", evaluation),
    ]:
        on_loop.clear()
        response = client.post(f"/api/v1/publications/{path}", json=body)
        assert response.status_code < 300, (path, response.text)
        assert list(on_loop.values()) == [False], path
