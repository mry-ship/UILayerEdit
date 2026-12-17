"""Independent PostgreSQL job worker."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import logging
import os
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from .admin import runtime_flow
from .contract import ROOT
from .pg_workflow import LostLease, PgWorkflow, production_kind
from .providers import ArkProvider, OutcomeUnknown
from .workflow import QuotaUnavailable


def perform_production(flow, job, state):
    run = job["run_id"]
    if job["kind"] == "atlas":
        return flow.produce_atlas(run, job["asset"], finish=False)
    asset = next(item for item in state["plan"]["assets"] if item["id"] == job["asset"])
    redo = state.get("redo") or {}
    atlas = bool(redo.get("atlas") and redo.get("asset") == asset["id"])
    flow.make_asset(run, asset, job.get("notes") or "", atlas=atlas)
    return "continue"


def work_once(flow, owner, lease_seconds=60):
    job = flow.claim(owner, lease_seconds)
    if not job:
        return False
    stopped = Event()

    def heartbeat():
        while not stopped.wait(lease_seconds / 3):
            try:
                if not flow.heartbeat(job, lease_seconds):
                    break
            except Exception:
                logging.exception("Heartbeat failed for job %s", job["id"])
                break

    thread = Thread(target=heartbeat, daemon=True)
    thread.start()
    flow.context.job = job
    try:
        run = job["run_id"]
        state = flow.get(run)
        if job["applied"]:
            outcome = state["status"] if job["kind"] == "analysis" and state["status"] in {"uncertain","failed","cancelled"} else "done"
            flow.finish(job, outcome)
        elif job["touched_provider"]:
            attempts = [row for row in state["attempts"] if row.get("job") == job["id"]]
            unresolved = any(row["state"] in {"submitted", "uncertain"} for row in attempts)
            if unresolved:
                flow.finish(job, "uncertain", "上次执行已发送付费请求，等待核实后再处理。")
            elif not state["cancel"] and flow.continue_asset_review(state, job):
                flow.finish(job, "done")
            else:
                flow.finish(job, "failed", "供应商已响应，交付前执行中断。已保留调用记录。")
        elif state["cancel"] or state["status"] == "uncertain":
            flow.finish(job, "cancelled")
        elif job["kind"] == "analysis":
            flow.analyze(run)
            status = flow.get(run)["status"]
            flow.finish(job, status if status in {"uncertain","failed","cancelled"} else "done")
        else:
            result = perform_production(flow, job, state)
            if job["kind"] == "atlas" and result == "stop":
                flow.finish(job, "uncertain")
            elif job["kind"] == "atlas" and result is None:
                flow.finish(job, "failed", "图集不在当前计划中。")
            else:
                flow.finish(job, "done")
    except LostLease:
        logging.warning("Worker lost lease on job %s", job["id"])
    except Exception as error:
        try:
            outcome = ("uncertain" if isinstance(error, OutcomeUnknown) else
                       "quota_paused" if production_kind(job["kind"]) and isinstance(error, QuotaUnavailable) else "failed")
            flow.finish(job, outcome, str(error)[:300] or "任务执行失败。")
        except LostLease:
            logging.warning("Expired worker could not finish job %s", job["id"])
    finally:
        flow.context.job = None
        stopped.set()
        thread.join(timeout=2)
    return True


def worker_loop(flow, stop):
    owner = uuid4().hex
    while not stop.is_set():
        with runtime_flow(flow) as scoped:
            worked = scoped.provider is not None and work_once(scoped, owner)
        if not worked:
            stop.wait(1)


def main():
    provider = ArkProvider.from_env()
    flow = PgWorkflow(Path(os.environ.get("GAMEUI_DATA_DIR", ROOT / "storage-m2")),
                      provider, os.environ["GAMEUI_DATABASE_URL"])
    concurrency = int(os.environ.get("GAMEUI_WORKER_CONCURRENCY", "2"))
    if concurrency < 1:
        raise ValueError("GAMEUI_WORKER_CONCURRENCY must be positive.")
    stop = Event()
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="gameui-worker") as workers:
        futures = [workers.submit(worker_loop, flow, stop) for _ in range(concurrency)]
        try:
            done, _ = wait(futures, return_when=FIRST_EXCEPTION)
            for future in done:
                future.result()
        finally:
            stop.set()


if __name__ == "__main__":
    main()
