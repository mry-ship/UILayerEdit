"""Crash/replay checks against the real PostgreSQL checkpointer."""
from concurrent.futures import ThreadPoolExecutor

from io import BytesIO
import json

import pytest
from PIL import Image
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.pg_workflow import PgWorkflow
from backend.tests.session import sign_in
from backend.tests.test_pg_worker import db_url
from backend.tests.test_w01 import Fixture, create
from backend.worker import work_once


def test_screen_checkpoint_rollback_restart_and_replay(tmp_path, db_url, monkeypatch):
    from backend import screen_graph

    flow = PgWorkflow(tmp_path, Fixture(), db_url)
    with TestClient(create_app(tmp_path, Fixture(), database_url=db_url)) as api:
        sign_in(api)
        project = api.post("/api/projects", json={"name": "整屏恢复"}).json()["id"]
        run = create(api, project).json()["id"]
        assert work_once(flow, "analysis")
        assert flow.get(run)["scope"] == "screen"
        assert screen_graph.position(flow, run) == ("approve_plan",)
        # Roll back the whole approval after both graph and queue have been written.
        advance = screen_graph.advance
        def abort(*args, **kwargs):
            advance(*args, **kwargs)
            assert not flow.claim("before-commit", 60)
            raise RuntimeError("crash before commit")
        with monkeypatch.context() as patch:
            patch.setattr(screen_graph, "advance", abort)
            with pytest.raises(RuntimeError):
                flow.approve(run, 12, [])
        restarted = PgWorkflow(tmp_path, Fixture(), db_url)
        assert screen_graph.position(restarted, run) == ("approve_plan",)
        assert not restarted.claim("premature", 60)
        assert api.post(f"/api/runs/{run}/approve", json={"budget":12}).status_code == 202
        assert screen_graph.position(flow, run) == ("wait_assets",)
        assert work_once(restarted, "completer")
        assert screen_graph.position(flow, run) == ("review_screen",)
        assert api.get(f"/api/runs/{run}/export?format=unity&reviewed=1").status_code == 409
        assert api.post(f"/api/runs/{run}/screen-review", json={"revision":1}).status_code == 200
        first = flow.get(run)
        assert api.post(f"/api/runs/{run}/screen-review", json={"revision":1}).status_code == 200
        assert flow.get(run)["events"] == first["events"]
        assert api.get(f"/api/runs/{run}/export?format=unity&reviewed=1").status_code == 200
        hidden = api.get(f"/api/runs/{run}/preview?hide=gem_two")
        assert hidden.status_code == 200 and api.get(f"/api/runs/{run}/preview?mask=2").content == hidden.content
        assert screen_graph.position(flow, run) == ()
        before = flow.get(run)
        assert before["status"] == "completed" and before["revision"] == 1
        def replay(_):
            with restarted.guard(run):
                screen_graph.advance(restarted.context.db, restarted.get(run))
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(replay, range(2)))
        assert restarted.get(run) == before
        assert not work_once(flow, "replay")
        with flow.connect() as db:
            assert db.execute("SELECT count(*) n FROM gameui_job_events WHERE run_id=%s", (run,)).fetchone()["n"] == 2
        assert api.post(f"/api/runs/{run}/assets/gem/regenerate", json={}).status_code == 202
        assert screen_graph.position(flow, run) == ("wait_assets",)
        assert work_once(flow, "redo")
        assert flow.get(run)["revision"] == 2 and screen_graph.position(flow, run) == ("review_screen",)
        assert api.post(f"/api/runs/{run}/screen-review", json={"revision":1}).status_code == 409
        assert api.get(f"/api/runs/{run}/export?format=unity&reviewed=1").status_code == 409


def test_full_screen_plan_fanout_partial_and_targeted_repair(tmp_path, db_url):
    from backend import screen_graph
    from backend.providers import Output, ProviderError

    class MultiRegion(Fixture):
        reject = True

        def analyze(self, path, prompt):
            assert "entire screenshot" in prompt
            sample = super().analyze(path, prompt)
            return {"assets": [dict(sample["assets"][0], id=f"item_{i}", description=f"isolated_{i}")
                               for i in range(13)],
                    "layers": [dict(sample["layers"][0], instanceId=f"place_{i}", asset=f"item_{i}",
                                    section=f"region_{i // 4}") for i in range(13)]}

        def generate(self, image, prompt, opaque):
            if self.reject and "isolated_1。" in prompt:
                raise ProviderError("QA deterministic rejection")
            result = super().generate(image, prompt, opaque)
            if "isolated_1。" in prompt:
                with Image.open(BytesIO(result.data)) as asset:
                    asset.putpixel((40, 40), (0, 255, 0, 255))
                    buffer = BytesIO()
                    asset.save(buffer, format="PNG")
                return Output(buffer.getvalue(), result.reference)
            return result

    provider = MultiRegion()
    flow = PgWorkflow(tmp_path, provider, db_url)
    with TestClient(create_app(tmp_path, provider, database_url=db_url)) as api:
        sign_in(api)
        project = api.post("/api/projects", json={"name": "整屏计划"}).json()["id"]
        run = create(api, project, budget=100).json()["id"]
        assert work_once(flow, "analysis") and flow.get(run)["planned"] == 13
        # Keep two distinct regions; each asset remains independently dispatchable.
        removed = [f"item_{i}" for i in range(13) if i not in (1, 8)]
        assert api.post(f"/api/runs/{run}/approve", json={"budget":100, "excluded":removed}).status_code == 202
        with ThreadPoolExecutor(2) as pool:
            assert all(pool.map(lambda owner: work_once(flow, owner), ("left", "right")))
        partial = flow.get(run)
        assert partial["status"] == "partial" and set(partial["assets"]) == {"item_8"}
        assert partial["events"][-1]["status"] == "partial"
        assert screen_graph.position(flow, run) == ()
        provider.reject = False
        flow.begin_regenerate(run, "item_1")
        assert work_once(flow, "repair")
        final = flow.get(run)
        assert final["status"] == "completed" and final["revision"] == 2, final["failures"]
        assert final["assets"]["item_8"] == partial["assets"]["item_8"]
        report = json.loads(flow.artifact(run, "revisions/2/report.json").read_text("utf-8"))
        assert report["coverage"] == "approved_screen_plan" and report["scope"] == "screen"


def test_cancel_between_quick_dispatch_and_analysis_finish(tmp_path, db_url):
    from backend import screen_graph

    flow = PgWorkflow(tmp_path, Fixture(), db_url)
    with TestClient(create_app(tmp_path, Fixture(), database_url=db_url)) as api:
        sign_in(api)
        project = api.post("/api/projects", json={"name":"取消窗口"}).json()["id"]
        run = create(api, project, mode="quick").json()["id"]
        job = flow.claim("analysis", 60)
        flow.context.job = job
        flow.analyze(run)
        assert api.post(f"/api/runs/{run}/cancel").status_code == 202
        flow.finish(job, "done")
        flow.context.job = None
        assert flow.get(run)["status"] == "cancelled"
        assert screen_graph.position(flow, run) == ()
        assert not work_once(flow, "late")


def test_finalization_retry_keeps_published_asset(tmp_path, db_url, monkeypatch):
    from backend import screen_graph

    flow = PgWorkflow(tmp_path, Fixture(), db_url)
    with TestClient(create_app(tmp_path, Fixture(), database_url=db_url)) as api:
        sign_in(api)
        project = api.post("/api/projects", json={"name":"汇总重试"}).json()["id"]
        run = create(api, project, mode="quick").json()["id"]
        assert work_once(flow, "analysis")
        original = screen_graph.advance
        def fail_once(db, state, *args, **kwargs):
            if state["revision"]:
                monkeypatch.setattr(screen_graph, "advance", original)
                raise RuntimeError("temporary finalization failure")
            return original(db, state, *args, **kwargs)
        monkeypatch.setattr(screen_graph, "advance", fail_once)
        assert work_once(flow, "asset")
        state = flow.get(run)
        assert state["status"] == "completed" and state["failures"] == {}
        assert len(state["attempts"]) == 3 and screen_graph.position(flow, run) == ("review_screen",)


def test_pre_graph_plan_remains_resumable(tmp_path, db_url):
    from backend.tests.test_w01 import PHOTO
    from backend.workflow import Workflow
    from psycopg.types.json import Jsonb

    flow = PgWorkflow(tmp_path, Fixture(), db_url)
    project = flow.create_project("历史计划")["id"]
    old = Workflow(tmp_path, Fixture())
    run = old.create(project, "子区", "", "professional", 12, PHOTO.read_bytes(), [2048, 1152])
    legacy = old.get(run)
    legacy["scope"] = "slice"
    old.put(legacy)
    old.analyze(run)
    state = old.get(run)
    assert state["scope"] == "slice" and state["status"] == "awaiting_confirmation"
    with flow.connect() as db:
        db.execute("INSERT INTO gameui_runs VALUES (%s,%s,%s)", (run, project, Jsonb(state)))
    flow.approve(run, 12, [])
    assert work_once(flow, "legacy")
    finished = flow.get(run)
    assert finished["status"] == "completed" and "screenReview" not in finished
    assert flow.export(run, "unity").is_file()
    with flow.connect() as db:
        assert not db.execute("SELECT 1 FROM checkpoints WHERE thread_id=%s", (run,)).fetchone()


@pytest.mark.parametrize("stage", ["before_confirmation", "queued", "claimed"])
def test_restart_cancelled_screen_reuses_plan_and_resumes_unsent_assets(tmp_path, db_url, stage):
    from backend.providers import Output
    from backend.workflow import Conflict

    class TwoAssets(Fixture):
        def analyze(self, path, prompt):
            plan = super().analyze(path, prompt)
            plan["assets"].append(dict(plan["assets"][0], id="gem_alt", description="第二件"))
            plan["layers"][1]["asset"] = "gem_alt"
            return plan

        def generate(self, image, prompt, opaque):
            result = super().generate(image, prompt, opaque)
            if "第二件" not in prompt:
                return result
            with Image.open(BytesIO(result.data)) as png:
                png.putpixel((40, 40), (0, 255, 0, 255))
                buffer = BytesIO()
                png.save(buffer, format="PNG")
            return Output(buffer.getvalue(), result.reference)

    provider = TwoAssets()
    flow = PgWorkflow(tmp_path, provider, db_url)
    with TestClient(create_app(tmp_path, provider, database_url=db_url)) as api:
        sign_in(api)
        project = api.post("/api/projects", json={"name": "取消后再发起"}).json()["id"]
        run = create(api, project).json()["id"]
        root = f"/api/runs/{run}"
        assert work_once(flow, "analyzer")
        approve_first = stage != "before_confirmation"
        if approve_first:
            assert api.post(root + "/approve", json={}).status_code == 202
            assert work_once(flow, "first-asset")
        job = flow.claim("preparing-asset", 60) if stage == "claimed" else None
        if stage == "claimed":
            assert job
        assert api.post(root + "/cancel").status_code == 202
        if job:
            assert api.post(root + "/resume").status_code == 409
            flow.context.job = job
            try:
                with pytest.raises(Conflict, match="已停止新请求") as interruption:
                    flow.paid(run, "generation", provider.image_cost, provider.generate, asset=job["asset"])
                flow.finish(job, "failed", str(interruption.value))
            finally:
                flow.context.job = None
        cancelled = api.get(root).json()
        assert cancelled["status"] == "cancelled"
        assert cancelled["completed"] == int(approve_first)
        assert cancelled["canRestorePlan"] == (not approve_first)
        assert cancelled["resumable"] == int(approve_first)
        assert api.post(root + "/resume").status_code == 202
        assert api.post(root + "/resume").status_code == 409
        started = api.get(root).json()
        assert started["plan"] == cancelled["plan"]
        assert started["assets"] == cancelled["assets"]
        assert [row["kind"] for row in flow.get(run)["attempts"]].count("analysis") == 1
        if not approve_first:
            assert started["status"] == "awaiting_confirmation"
            assert not work_once(flow, "before-approval")
            assert api.post(root + "/approve", json={}).status_code == 202
            assert work_once(flow, "first-asset")
        else:
            assert started["status"] == "producing"
        assert work_once(flow, "remaining-asset")
        finished = api.get(root).json()
        assert finished["status"] == "completed", finished["failures"]
        assert finished["completed"] == 2
        assert provider.calls == 2


@pytest.mark.parametrize("close_first", [False, True])
def test_resume_only_untouched_assets_after_uncertain_model_call(tmp_path, db_url, close_first):
    from backend.providers import OutcomeUnknown, ProviderError

    class Batch(Fixture):
        def analyze(self, path, prompt):
            standard = super().analyze(path, prompt)
            names = ("image_uncertain", "image_rejected", "image_good")
            return {"assets": [dict(standard["assets"][0], id=name, description=name) for name in names],
                    "layers": [dict(standard["layers"][0], instanceId=name, asset=name) for name in names]}

        def generate(self, path, prompt, opaque):
            if "image_uncertain" in prompt:
                raise OutcomeUnknown("网关读取超时，接单状态待核实。")
            if "image_rejected" in prompt:
                raise ProviderError("候选未通过")
            return super().generate(path, prompt, opaque)

    provider = Batch()
    worker = PgWorkflow(tmp_path, provider, db_url)
    with TestClient(create_app(tmp_path, provider, database_url=db_url)) as api:
        sign_in(api)
        pid = api.post("/api/projects", json={"name": "续跑"}).json()["id"]
        run = create(api, pid, budget="0").json()["id"]
        root = f"/api/runs/{run}"
        assert work_once(worker, "analyzer")
        assert api.post(root + "/approve", json={}).status_code == 202
        assert work_once(worker, "before-pause")
        state = api.get(root).json()
        assert state["status"] == "uncertain" and state["resumable"] == 2
        assert state["unknownCalls"][0]["asset"] == "image_uncertain"
        assert "超时" in state["failures"]["image_uncertain"]
        if close_first:
            assert api.post(root + "/cancel").status_code == 202
            state = api.get(root).json()
            assert state["status"] == "cancelled" and state["resumable"] == 2
        assert api.post(root + "/resume").status_code == 202
        assert api.post(root + "/resume").status_code == 409
        assert work_once(worker, "first-resumed")
        assert api.get(root).json()["status"] == "producing"
        assert work_once(worker, "second-resumed")
        state = api.get(root).json()
        assert state["status"] == "partial" and not state.get("resumable")
        assert state["completed"] == 1
        attempts = worker.get(run)["attempts"]
        assert sum(a["asset"] == "image_uncertain" for a in attempts) == 1
        assert set(state["assets"]) == {"image_good"}
        assert api.get(root + "/export?format=unity").status_code == 200
        assert api.post(root + "/assets/image_uncertain/regenerate", json={}).status_code == 409
        assert api.post(root + "/assets/image_rejected/regenerate", json={}).status_code == 202


def test_parallel_generation_can_publish_after_another_call_becomes_uncertain(tmp_path, db_url):
    from threading import Event
    from backend.providers import OutcomeUnknown

    started, release = Event(), Event()

    class ConcurrentBatch(Fixture):
        def analyze(self, path, prompt):
            standard = super().analyze(path, prompt)
            names = ("image_active", "image_uncertain", "image_waiting")
            return {"assets": [dict(standard["assets"][0], id=name, description=name) for name in names],
                    "layers": [dict(standard["layers"][0], instanceId=name, asset=name) for name in names]}

        def generate(self, path, prompt, opaque):
            if "image_active" in prompt:
                started.set()
                assert release.wait(30)
                return super().generate(path, prompt, opaque)
            raise OutcomeUnknown("网关没有确认结果。")

    provider = ConcurrentBatch()
    work = PgWorkflow(tmp_path, provider, db_url)
    with TestClient(create_app(tmp_path, provider, database_url=db_url)) as api:
        sign_in(api)
        pid = api.post("/api/projects", json={"name": "并发故障"}).json()["id"]
        run = create(api, pid, mode="quick").json()["id"]
        root = f"/api/runs/{run}"
        assert work_once(work, "analysis")
        with ThreadPoolExecutor(2) as pool:
            in_flight = pool.submit(work_once, work, "first")
            try:
                assert started.wait(15)
                second = pool.submit(work_once, work, "second")
                assert second.result(timeout=15)
                state = api.get(root).json()
                assert state["status"] == "uncertain" and state["resumable"] == 0
            finally:
                release.set()
            assert in_flight.result(timeout=20)
        state = api.get(root).json()
        assert state["status"] == "uncertain" and state["resumable"] == 1
        assert set(state["assets"]) == {"image_active"}
        paid = work.get(run)["attempts"]
        assert sorted(a["kind"] for a in paid if a.get("asset") == "image_active") == ["generation", "review"]
        assert not any(a.get("asset") == "image_waiting" for a in paid)
