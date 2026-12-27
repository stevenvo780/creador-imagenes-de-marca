"""Archivo de horas que escribe Eikón: cada cambio, fallos y escrituras cruzadas."""

import json
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import PreconditionFailed

from webapp.publications import deliveries, schedule_signal
from webapp.publications.campaigns import archive_campaign
from webapp.publications.schedule_signal import ScheduleSignalUnavailable
from webapp.tests import test_publication_delivery_concurrency as shared
from webapp.tests.test_publication_campaigns import freeze
from webapp.tests.test_publication_delivery_concurrency import history, prepared, scheduled

campaign_case = shared.campaign_case
campaign_clients = shared.campaign_clients
delivery_case = shared.delivery_case
isolated_db = shared.isolated_db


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


def test_failed_write_on_scheduling_is_an_error_and_retry_is_idempotent(signal, monkeypatch):
    c, file = signal
    history(c)
    path = f"/api/v1/publications/calendar/revisions/{c['revision']['id']}/schedule"
    monkeypatch.setenv(schedule_signal.ENV, f"file://{file.parent}/missing/{{tenant}}.json")
    failed = c["a"]["client"].post(path, json={})
    assert failed.status_code == 503
    assert failed.json() == {"detail": "schedule_signal_unavailable"}
    monkeypatch.setenv(schedule_signal.ENV, f"file://{file.parent}/tenant-{{tenant}}.json")
    assert c["a"]["client"].post(path, json={}).status_code == 200
    calendar = deliveries.list_calendar(c["url"], c["a"]["tenant"], c["a"]["owner"])["items"]
    assert len(calendar) == 1 and len(read(file)["windows"]) == 1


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
