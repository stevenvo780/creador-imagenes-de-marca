"""Armado de lotes 'server' en un Cloud Run Job (EIKON_BATCH_JOB).

El render real se sustituye por uno falso salvo en la prueba de extremo a extremo.
Los casos de base de datos corren en SQLite y, con EIKON_TEST_POSTGRES_URL, en
Postgres.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from fastapi.testclient import TestClient

from eikon_core.combinatorial import CombinationSpec
from eikon_core.combinatorial.ranking import VariationScore
from webapp.app import create_app
from webapp.config import Settings
from webapp.jobs import run_pending, state, trigger
from webapp.jobs.worker import WorkerPool
from webapp.storage import (
    connect,
    create_batch,
    create_brand,
    create_tenant_user,
    get_batch,
    init_db,
    list_variations,
)
from webapp.storage_backend import LocalStorage

REPO_ROOT = Path(__file__).resolve().parents[2]
AXES_PATH = REPO_ROOT / "config" / "axes.json"
JOB = "projects/demo/locations/us-central1/jobs/eikon-batches"
PNG = b"\x89PNG\r\n\x1a\nfake"
LOGIN = {"email": "owner@job.test", "password": "a-strong-password-123"}


# ── Fixtures ────────────────────────────────────────────────────────────────


@contextmanager
def _postgres_schema() -> Any:
    base = os.environ.get("EIKON_TEST_POSTGRES_URL")
    if not base:
        pytest.skip("Postgres pendiente: definir EIKON_TEST_POSTGRES_URL de prueba")
    import psycopg
    from psycopg import sql

    schema = sql.Identifier("eikon_job_" + uuid.uuid4().hex)
    with psycopg.connect(base, autocommit=True) as con:
        con.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    separator = "&" if "?" in base else "?"
    try:
        yield base + separator + urlencode({"options": f"-csearch_path={schema.as_string()[1:-1]}"})
    finally:
        with psycopg.connect(base, autocommit=True) as con:
            con.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


class Env:
    def __init__(self, db_url: str, tmp_path: Path) -> None:
        self.db = db_url
        self.tmp = tmp_path
        init_db(db_url)
        user = create_tenant_user(
            db_url, "job-tenant", "Job Tenant", LOGIN["email"], LOGIN["password"]
        )
        self.tenant = int(user["tenant_id"])
        brand = create_brand(
            db_url,
            tenant_id=self.tenant,
            slug="job-brand",
            name="Job Brand",
            palette={"bg": "#ffffff", "acento": "#111111"},
            typography={"titulos": "Inter", "cuerpo": "Inter"},
            logo_text="Job",
            logo_symbol="J",
        )
        self.brand = int(brand["id"])
        self.storage = LocalStorage(base_dir=tmp_path / "out")

    def settings(self, *, batch_job: str | None = JOB) -> Settings:
        return Settings(data_root=self.tmp, db_url=self.db, batch_job=batch_job)

    def app(self, *, batch_job: str | None = JOB) -> Any:
        return create_app(
            self.settings(batch_job=batch_job),
            output_root=self.tmp / "out",
            axes_config_path=AXES_PATH,
        )

    def job(self, *, batch_job: str | None = JOB) -> run_pending.JobRun:
        return run_pending.JobRun(self.settings(batch_job=batch_job), storage=self.storage)

    def run_job(self, **kwargs: Any) -> None:
        asyncio.run(self.job(**kwargs).run())

    def batch(
        self,
        status: str = "pending",
        runner: str | None = state.RUNNER_JOB,
        *,
        started_ago: int | None = None,
        created_ago: int | None = None,
        content: dict[str, str] | None = None,
    ) -> int:
        spec = asdict(CombinationSpec(brand="job-brand", asset_types=["isotipo"], count=1))
        if runner:
            spec[state.RUNNER_KEY] = runner
        if content:
            spec["content"] = content
        batch_id = int(
            create_batch(self.db, self.tenant, self.brand, spec=spec, status=status)["id"]
        )
        now = int(time.time())
        with connect(self.db) as con:
            if started_ago is not None:
                con.execute(
                    "UPDATE batches SET started_at = ? WHERE id = ?", (now - started_ago, batch_id)
                )
            if created_ago is not None:
                con.execute(
                    "UPDATE batches SET created_at = ? WHERE id = ?", (now - created_ago, batch_id)
                )
        return batch_id

    def row(self, batch_id: int) -> dict[str, Any]:
        row = get_batch(self.db, self.tenant, batch_id)
        assert row is not None
        return row

    def status(self, batch_id: int) -> str:
        return str(self.row(batch_id)["status"])

    def pieces(self, batch_id: int) -> int:
        return len(list_variations(self.db, self.tenant, batch_id=batch_id))


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(str(tmp_path / "eikon.db"), tmp_path)


@pytest.fixture(params=["sqlite", "postgres"])
def anydb(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "sqlite":
        yield Env(str(tmp_path / "eikon.db"), tmp_path)
        return
    with _postgres_schema() as url:
        yield Env(url, tmp_path)


@pytest.fixture
def renders(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[int]:
    """Render falso: una pieza por combinación. Devuelve los lotes armados."""
    calls: list[int] = []

    async def _fake(
        self: WorkerPool,
        batch_id: int,
        db_url: Any,
        tenant_id: int,
        spec: Any,
        plan: Any,
        marca: Any,
        marca_slug: str,
        category: str,
        asset_type: str,
        *args: Any,
        **kwargs: Any,
    ) -> list[VariationScore]:
        calls.append(batch_id)
        png = tmp_path / f"piece_{batch_id}.png"
        png.write_bytes(PNG)
        return [
            VariationScore(
                idx=c.idx,
                seed=c.seed,
                params=dict(c.params),
                marca=marca_slug,
                asset_type=asset_type,
                png_path=png,
                final_score=1.0,
            )
            for c in plan.combinations
        ]

    monkeypatch.setattr(WorkerPool, "_render_and_rank", _fake)
    return calls


class Google:
    """Metadatos + API de Cloud Run simulados."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[httpx.Request] = []
        self.token_status = 200
        self.run_status = 200
        monkeypatch.setattr(
            trigger,
            "_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "metadata.google.internal":
            return httpx.Response(self.token_status, json={"access_token": "fake-token"})
        return httpx.Response(self.run_status, json={})

    @property
    def runs(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "run.googleapis.com"]


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    return Google(monkeypatch)


def _login(client: TestClient) -> None:
    assert client.post("/auth/login", json=LOGIN).status_code == 200


def _new_batch(client: TestClient, env: Env, render_mode: str = "server") -> httpx.Response:
    return client.post(
        "/api/v1/batches",
        json={"brand_id": env.brand, "count": 1, "render_mode": render_mode},
    )


# ── 1. La web con y sin EIKON_BATCH_JOB ─────────────────────────────────────


def test_web_with_job_leaves_batch_pending_and_runs_job_without_overrides(
    env: Env, google: Google
) -> None:
    app = env.app()
    with TestClient(app) as client:
        assert app.state.worker is None
        _login(client)
        response = _new_batch(client, env)
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "pending"
        assert response.json()["spec"]["runner"] == "job"
        time.sleep(1.5)  # más que el poll del WorkerPool: nadie lo arma en la web
        assert env.status(response.json()["id"]) == "pending"

    token, run = google.requests
    assert token.headers["metadata-flavor"] == "Google"
    assert str(run.url) == f"https://run.googleapis.com/v2/{JOB}:run"
    assert run.method == "POST"
    assert run.headers["authorization"] == "Bearer fake-token"
    assert json.loads(run.content) == {}  # sin overrides


def test_web_without_job_keeps_the_worker_pool(
    env: Env, google: Google, renders: list[int]
) -> None:
    app = env.app(batch_job=None)
    with TestClient(app) as client:
        assert app.state.worker is not None and app.state.worker.running
        _login(client)
        response = _new_batch(client, env)
        batch_id = response.json()["id"]
        assert "runner" not in response.json()["spec"]
        deadline = time.monotonic() + 10
        while env.status(batch_id) != "completed" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert env.status(batch_id) == "completed"
    assert google.requests == []


def test_batch_job_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EIKON_BATCH_JOB", raising=False)
    assert Settings().batch_job is None
    monkeypatch.setenv("EIKON_BATCH_JOB", JOB)
    assert Settings().batch_job == JOB
    monkeypatch.setenv("EIKON_BATCH_JOB", "eikon-batches")
    with pytest.raises(ValueError, match="EIKON_BATCH_JOB"):
        Settings()


# ── 2. El job no arranca ────────────────────────────────────────────────────


@pytest.mark.parametrize("failing", ["token_status", "run_status"])
def test_job_start_failure_is_reported_and_leaves_no_pending_batch(
    env: Env, google: Google, failing: str
) -> None:
    setattr(google, failing, 403)
    with TestClient(env.app()) as client:
        _login(client)
        response = _new_batch(client, env)
    assert response.status_code == 503
    assert "No se pudo arrancar" in response.json()["detail"]
    with connect(env.db) as con:
        rows = con.execute("SELECT status, finished_at FROM batches").fetchall()
    assert [r["status"] for r in rows] == ["failed"]
    assert rows[0]["finished_at"]


def test_job_start_failure_keeps_a_batch_already_taken(
    env: Env, google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _taken_then_fail(_job: str) -> None:
        state.claim_batch(env.db, state.pending_job_batch_ids(env.db)[0])
        raise trigger.JobTriggerError("boom")

    monkeypatch.setattr("webapp.api.batches.trigger_job", _taken_then_fail)
    with TestClient(env.app()) as client:
        _login(client)
        response = _new_batch(client, env)
    assert response.status_code == 202
    assert response.json()["status"] == "running"


# ── 3. La tarea: una a la vez, sin huérfanos, toma atómica ──────────────────


def test_job_builds_marked_pending_batches_and_exits(anydb: Env, renders: list[int]) -> None:
    first, second = anydb.batch(), anydb.batch()
    anydb.run_job()
    assert renders == [first, second]
    for batch_id in (first, second):
        assert anydb.status(batch_id) == "completed"
        assert anydb.pieces(batch_id) == 1

    anydb.run_job()  # doble disparo o reintento
    assert renders == [first, second]
    assert anydb.pieces(first) == anydb.pieces(second) == 1


def test_only_one_execution_at_a_time(anydb: Env, renders: list[int]) -> None:
    batch_id = anydb.batch()
    with state.job_lock(anydb.db) as acquired:
        assert acquired
        with state.job_lock(anydb.db) as again:
            assert not again
        anydb.run_job()
        assert renders == []
        assert anydb.status(batch_id) == "pending"
    anydb.run_job()
    assert anydb.status(batch_id) == "completed"


def test_batch_created_while_previous_execution_ends_is_not_orphaned(
    anydb: Env, renders: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = anydb.batch()
    late: list[int] = []
    real_lock = run_pending.job_lock

    @contextmanager
    def _lock(db_url: Any) -> Any:
        with real_lock(db_url) as acquired:
            yield acquired
            if not late:
                # Ya se vació la cola y aún tenemos el bloqueo: llega un lote y
                # la ejecución que dispara lo ve ocupado y sale.
                late.append(anydb.batch())
                with real_lock(db_url) as other:
                    assert not other

    monkeypatch.setattr(run_pending, "job_lock", _lock)
    anydb.run_job()
    assert renders == [first, late[0]]
    assert anydb.status(late[0]) == "completed"


def test_claim_is_atomic(anydb: Env) -> None:
    batch_id = anydb.batch()
    assert state.claim_batch(anydb.db, batch_id) is True
    assert state.claim_batch(anydb.db, batch_id) is False


@pytest.mark.parametrize("closed_as", ["completed", "failed"])
def test_late_writer_never_duplicates_pieces(
    anydb: Env, renders: list[int], closed_as: str
) -> None:
    batch_id = anydb.batch()
    pool = WorkerPool(anydb.db, storage=anydb.storage, axes_config_path=AXES_PATH)
    render = WorkerPool._render_and_rank

    async def _closed_by_someone_else(self: WorkerPool, *args: Any, **kwargs: Any) -> Any:
        ranked = await render(self, *args, **kwargs)
        with connect(anydb.db) as con:
            con.execute("UPDATE batches SET status = ? WHERE id = ?", (closed_as, batch_id))
        return ranked

    async def _run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(WorkerPool, "_render_and_rank", _closed_by_someone_else)
            try:
                await pool.run_marked_batch(batch_id)
            finally:
                await pool.stop()

    asyncio.run(_run())
    assert anydb.status(batch_id) == closed_as
    assert anydb.pieces(batch_id) == 0


# ── 4 y 5. Topes y cortes ───────────────────────────────────────────────────


def test_batch_over_its_time_limit_ends_failed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _hang(self: WorkerPool, *args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(WorkerPool, "_render_and_rank", _hang)
    batch_id = env.batch()
    job = env.job()
    job.pool.job_timeout_seconds = 0.2
    asyncio.run(job.run())
    assert env.status(batch_id) == "failed"


def test_batch_that_raises_ends_failed_and_the_next_one_runs(
    env: Env, renders: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, fine = env.batch(), env.batch()
    render = WorkerPool._render_and_rank

    async def _boom(self: WorkerPool, batch_id: int, *args: Any, **kwargs: Any) -> Any:
        if batch_id == broken:
            raise RuntimeError("boom")
        return await render(self, batch_id, *args, **kwargs)

    monkeypatch.setattr(WorkerPool, "_render_and_rank", _boom)
    env.run_job()
    assert env.status(broken) == "failed"
    assert env.status(fine) == "completed"


def test_cancelled_execution_leaves_no_running_batch(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()

    async def _hang(self: WorkerPool, *args: Any, **kwargs: Any) -> None:
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(WorkerPool, "_render_and_rank", _hang)
    batch_id = env.batch()

    async def _run() -> None:
        task = asyncio.create_task(env.job().run())
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert env.status(batch_id) == "failed"


_HANGING_JOB = """
import asyncio, pathlib, sys
from webapp.jobs import run_pending
from webapp.jobs.worker import WorkerPool

async def _hang(self, *args, **kwargs):
    pathlib.Path(sys.argv[1]).touch()
    try:
        await asyncio.sleep(120)
    finally:
        await asyncio.sleep(120)  # limpieza colgada: llega el SIGKILL

WorkerPool._render_and_rank = _hang
sys.exit(run_pending.main())
"""


def _start_hanging_job(env: Env) -> subprocess.Popen[bytes]:
    ready = env.tmp / "rendering"
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_HANGING_JOB), str(ready)],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": env.db, "EIKON_ENV": "test"},
    )
    deadline = time.monotonic() + 60
    while not ready.exists():
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.05)
    return process


def test_sigterm_marks_the_batch_failed_before_the_cleanup(env: Env) -> None:
    batch_id = env.batch()
    process = _start_hanging_job(env)
    try:
        assert env.status(batch_id) == "running"
        process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 8  # Cloud Run mata a los 10 s
        while env.status(batch_id) == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert env.status(batch_id) == "failed"
    finally:
        process.kill()
        process.wait(10)


def test_killed_execution_is_closed_on_read_and_by_the_next_one(
    env: Env, renders: list[int], google: Google
) -> None:
    batch_id = env.batch()
    process = _start_hanging_job(env)
    process.kill()
    process.wait(10)
    assert env.status(batch_id) == "running"

    env.run_job()  # aún dentro del tope: podría estar viva en otro sitio
    assert env.status(batch_id) == "running"
    with connect(env.db) as con:
        con.execute(
            "UPDATE batches SET started_at = ? WHERE id = ?",
            (int(time.time()) - state.STALE_RUNNING_SECONDS - 1, batch_id),
        )
    env.run_job()  # el bloqueo se soltó al morir el proceso
    assert env.status(batch_id) == "failed"
    assert renders == []


@pytest.mark.parametrize("runner", [state.RUNNER_JOB, state.RUNNER_REQUEST])
def test_reading_closes_a_stale_running_batch(env: Env, google: Google, runner: str) -> None:
    stale = env.batch("running", runner, started_ago=state.STALE_RUNNING_SECONDS + 5)
    alive = env.batch("running", runner, started_ago=state.BATCH_TIMEOUT_SECONDS - 5)
    with TestClient(env.app()) as client:
        _login(client)
        assert client.get(f"/api/v1/batches/{stale}").json()["status"] == "failed"
        assert client.get(f"/api/v1/batches/{alive}").json()["status"] == "running"


def test_next_execution_closes_stale_running_batches(anydb: Env, renders: list[int]) -> None:
    stale = anydb.batch("running", started_ago=state.STALE_RUNNING_SECONDS + 5)
    anydb.run_job()
    assert anydb.status(stale) == "failed"
    assert renders == []


def test_pending_batch_that_nobody_builds_expires_on_read(env: Env, google: Google) -> None:
    old = state.PENDING_EXPIRY_SECONDS + 5
    orphan = env.batch(created_ago=old)
    recent = env.batch()
    with TestClient(env.app()) as client:
        _login(client)
        assert client.get(f"/api/v1/batches/{orphan}").json()["status"] == "failed"
        assert client.get(f"/api/v1/batches/{recent}").json()["status"] == "pending"


def test_queued_batch_does_not_expire_while_the_job_is_working(env: Env, google: Google) -> None:
    env.batch("running", started_ago=30)
    queued = env.batch(created_ago=state.PENDING_EXPIRY_SECONDS + 5)
    with TestClient(env.app()) as client:
        _login(client)
        assert client.get(f"/api/v1/batches/{queued}").json()["status"] == "pending"


@pytest.mark.parametrize("starts", [True, False])
def test_out_of_time_hands_the_queue_to_another_execution(
    env: Env,
    renders: list[int],
    google: Google,
    monkeypatch: pytest.MonkeyPatch,
    starts: bool,
) -> None:
    monkeypatch.setattr(run_pending, "RUN_BUDGET_SECONDS", 0)
    google.run_status = 200 if starts else 500
    batch_id = env.batch()
    env.run_job()
    assert renders == []
    assert len(google.runs) == 1
    assert env.status(batch_id) == ("pending" if starts else "failed")


def test_production_job_refuses_to_run_without_database_or_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EIKON_ENV", "production")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    assert run_pending.main() == 2


def test_abandoned_request_batch_expires_even_while_the_job_works(env: Env, google: Google) -> None:
    env.batch("running", started_ago=30)
    lost = env.batch(
        runner=state.RUNNER_REQUEST, created_ago=state.REQUEST_PENDING_EXPIRY_SECONDS + 5
    )
    recent = env.batch(runner=state.RUNNER_REQUEST, created_ago=30)
    with TestClient(env.app()) as client:
        _login(client)
        assert client.get(f"/api/v1/batches/{lost}").json()["status"] == "failed"
        assert client.get(f"/api/v1/batches/{recent}").json()["status"] == "pending"


def test_next_execution_closes_abandoned_request_batches(anydb: Env, renders: list[int]) -> None:
    lost = anydb.batch(
        runner=state.RUNNER_REQUEST, created_ago=state.REQUEST_PENDING_EXPIRY_SECONDS + 5
    )
    anydb.run_job()
    assert anydb.status(lost) == "failed"
    assert renders == []


@pytest.mark.parametrize("first_status", ["pending", "running"])
def test_closing_one_orphan_does_not_delay_the_next(
    anydb: Env, google: Google, first_status: str
) -> None:
    old = state.PENDING_EXPIRY_SECONDS + 5
    first = anydb.batch(
        first_status,
        created_ago=old,
        started_ago=old if first_status == "running" else None,
    )
    second = anydb.batch(created_ago=old)
    with TestClient(anydb.app()) as client:
        _login(client)
        for batch_id in (first, second):
            assert client.get(f"/api/v1/batches/{batch_id}").json()["status"] == "failed"


def test_batch_just_built_by_the_job_keeps_the_queue_alive(env: Env, google: Google) -> None:
    done = env.batch("completed", started_ago=40)
    with connect(env.db) as con:
        con.execute("UPDATE batches SET finished_at = ? WHERE id = ?", (int(time.time()), done))
    queued = env.batch(created_ago=state.PENDING_EXPIRY_SECONDS + 5)
    with TestClient(env.app()) as client:
        _login(client)
        assert client.get(f"/api/v1/batches/{queued}").json()["status"] == "pending"


# ── Autoprueba de la tarea ──────────────────────────────────────────────────


def test_selftest_opens_chromium_and_touches_no_batch(
    env: Env, renders: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("playwright")
    batch_id = env.batch()
    monkeypatch.setenv("DATABASE_URL", env.db)
    monkeypatch.setenv("EIKON_BATCH_JOB", JOB)
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    monkeypatch.setattr(run_pending, "get_storage", lambda base_dir: env.storage)
    assert run_pending.main(["--selftest"]) == 0
    assert env.status(batch_id) == "pending"
    assert renders == []


def test_selftest_fails_when_something_is_missing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", env.db)
    monkeypatch.delenv("EIKON_BATCH_JOB", raising=False)
    assert run_pending.main(["--selftest"]) == 2

    monkeypatch.setenv("EIKON_BATCH_JOB", JOB)

    class _Broken(LocalStorage):
        def save(self, tenant_id: int, relative_path: str, content: bytes) -> str:
            raise PermissionError("sin permiso en el bucket")

    monkeypatch.setattr(run_pending, "get_storage", lambda base_dir: _Broken(base_dir=env.tmp))
    with pytest.raises(PermissionError):
        run_pending.main(["--selftest"])


# ── 6. Los lotes viejos sin marca no se tocan ───────────────────────────────


def test_old_unmarked_batches_are_never_touched_or_relaunched(
    anydb: Env, renders: list[int], google: Google
) -> None:
    month = 30 * 24 * 3600
    old = [anydb.batch("running", None, started_ago=month, created_ago=month) for _ in range(28)]
    # Ni uno cuyo contenido de usuario se parezca a la marca.
    old.append(
        anydb.batch(
            "running", None, started_ago=month, created_ago=month, content={"runner": "job"}
        )
    )
    old.append(anydb.batch("pending", None, created_ago=month))
    before = [anydb.row(i) for i in old]

    anydb.run_job()
    state.fail_abandoned(anydb.db)
    with TestClient(anydb.app()) as client:
        _login(client)
        for batch_id in old:
            assert client.get(f"/api/v1/batches/{batch_id}").status_code == 200

    assert [anydb.row(i) for i in old] == before
    assert renders == []
    assert google.runs == []


# ── 7. Pieza suelta (/api/v1/generate) sin WorkerPool ───────────────────────


def test_generate_builds_the_piece_inside_the_request(
    env: Env, renders: list[int], google: Google
) -> None:
    with TestClient(env.app()) as client:
        _login(client)
        response = client.post("/api/v1/generate", json={"brand_id": env.brand})
    assert response.status_code == 200, response.text
    assert response.content == PNG
    batch_id = int(response.headers["x-eikon-batch-id"])
    assert env.status(batch_id) == "completed"
    assert env.row(batch_id)["spec_json"].count('"runner": "request"') == 1
    assert google.requests == []


def test_generate_timeout_returns_504_and_fails_the_batch(
    env: Env, google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _hang(self: WorkerPool, *args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(WorkerPool, "_render_and_rank", _hang)
    monkeypatch.setattr("webapp.app.GENERATE_TIMEOUT_SECONDS", 0.3)
    with TestClient(env.app()) as client:
        _login(client)
        response = client.post("/api/v1/generate", json={"brand_id": env.brand})
    assert response.status_code == 504
    with connect(env.db) as con:
        rows = con.execute("SELECT status FROM batches").fetchall()
    assert [r["status"] for r in rows] == ["failed"]


# ── 8 y progreso ────────────────────────────────────────────────────────────


def test_client_batches_do_not_change(env: Env, google: Google, renders: list[int]) -> None:
    with TestClient(env.app()) as client:
        _login(client)
        response = _new_batch(client, env, render_mode="client")
        assert response.status_code == 202
        batch_id = response.json()["id"]
        assert response.json()["status"] == "running"
        assert "runner" not in response.json()["spec"]
    env.run_job()
    assert env.status(batch_id) == "running"
    assert google.requests == []
    assert renders == []


def test_events_stream_works_without_worker_pool(
    env: Env, renders: list[int], google: Google
) -> None:
    batch_id = env.batch()
    env.run_job()
    with TestClient(env.app()) as client:
        _login(client)
        body = client.get(f"/api/v1/batches/{batch_id}/events").text
    events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    assert [e["type"] for e in events] == ["started", "progress", "completed"]
    assert events[1]["rendered"] == 1
    assert len(events[2]["variations"]) == 1


def test_job_renders_a_real_piece_with_chromium(env: Env) -> None:
    pytest.importorskip("playwright")
    batch_id = env.batch()
    env.run_job()
    assert env.status(batch_id) == "completed"
    assert env.pieces(batch_id) == 1
