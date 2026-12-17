"""Screen orchestration. All graph writes use the caller's locked run transaction."""
from time import sleep
from typing import TypedDict

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import dict_row


class Screen(TypedDict):
    run: str
    batch: str
    phase: str
    decision: str


def setup(dsn):
    # The official saver's migrations include CREATE INDEX CONCURRENTLY.
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as db:
        # A blocking SELECT waiting on this lock would hold a snapshot needed by
        # CREATE INDEX CONCURRENTLY. Each unsuccessful try ends its transaction.
        while not db.execute("SELECT pg_try_advisory_lock(499817032) AS acquired").fetchone()["acquired"]:
            sleep(0.05)
        PostgresSaver(db).setup()


def config(run):
    return {"configurable": {"thread_id": run}}


def redo_jobs(state):
    """Jobs for one regenerating batch: a mixed sheet, its leftover singles, or one asset redo."""
    mix = state.get("mix")
    if mix:
        sheets = [("atlas", sheet, "") for sheet in mix.get("sheets") or []]
        singles = [("asset", key, "") for key in mix.get("singles") or []]
        return sheets + singles
    redo = state["redo"]
    return [("asset", redo["asset"], redo.get("notes") or "")]


def compiled(db):
    # The saver uses background threads and psycopg pipelines. Serialize graph-node SQL
    # with checkpoint I/O on the same transaction connection.
    saver = PostgresSaver(db)

    def state_for(screen):
        return db.execute("SELECT state FROM gameui_runs WHERE id=%s", (screen["run"],)).fetchone()["state"]

    def dispatch(screen):
        with saver.lock:
            state = state_for(screen)
            if screen["phase"] == "analysis":
                items = [("analysis", "", "")]
            elif screen["phase"] == "resume":
                return {}
            elif screen["phase"] == "redo":
                items = redo_jobs(state)
            else:
                items = [("asset", asset["id"], "") for asset in state["plan"]["assets"]]
            with db.cursor() as cur:
                cur.executemany("""INSERT INTO gameui_jobs(run_id,batch,kind,asset,notes)
                                   VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                [(screen["run"], screen["batch"], *item) for item in items])
            return {}

    def wait_plan(screen):
        return {"decision": interrupt("plan")}

    def approve_plan(screen):
        approval = interrupt("approval")
        return {"decision": approval["decision"], "phase": "assets", "batch": approval["batch"]}

    def wait_assets(screen):
        interrupt("assets")
        return {}

    def collect(screen):
        with saver.lock:
            state = state_for(screen)
            statuses = job_statuses(db, screen["run"], screen["batch"])
            if "uncertain" in statuses and (screen["phase"] != "resume" or "stopped" in statuses):
                decision = "uncertain"
            elif state["cancel"]:
                decision = "cancelled"
            elif "quota_paused" in statuses:
                decision = "quota_paused"
            elif not statuses or statuses & {"failed", "stopped", "cancelled", "uncertain"} or state["failures"]:
                decision = "partial" if state["assets"] else "failed"
            else:
                expected = {asset["id"] for asset in state["plan"]["assets"]}
                decision = "completed" if expected == state["assets"].keys() else "partial"
            return {"decision": decision}

    def review_screen(screen):
        return {"decision": interrupt("visual_review")}

    builder = StateGraph(Screen)
    for node in (dispatch, wait_plan, approve_plan, wait_assets, collect, review_screen):
        builder.add_node(node.__name__, node)
    builder.add_conditional_edges(START, lambda s: {"visual": "review_screen", "plan": "approve_plan"}.get(s["phase"], "dispatch"))
    builder.add_conditional_edges("dispatch", lambda s: "wait_plan" if s["phase"] == "analysis" else "wait_assets")
    builder.add_conditional_edges("wait_plan", lambda s: "approve_plan" if s["decision"] == "planned" else END)
    builder.add_conditional_edges("approve_plan", lambda s: "dispatch" if s["decision"] == "approved" else END)
    builder.add_edge("wait_assets", "collect")
    builder.add_conditional_edges("collect", lambda s: "review_screen" if s["decision"] == "completed" else END)
    builder.add_edge("review_screen", END)
    return builder.compile(checkpointer=saver)


def job_statuses(db, run, batch):
    return {r["status"] for r in db.execute(
        "SELECT DISTINCT status FROM gameui_jobs WHERE run_id=%s AND batch=%s", (run, batch))}


def advance(db, state, start=None):
    """Run until the next unsatisfied wait. Queue, checkpoint and caller's state commit together."""
    graph = compiled(db)
    cfg = config(state["id"])
    if start:
        if start in {"redo", "visual"} and graph.get_state(cfg).next == ("review_screen",):
            graph.invoke(Command(resume="superseded"), cfg, durability="sync")
        graph.invoke({"run": state["id"], "batch": state["batch"], "phase": start, "decision": ""},
                     cfg, durability="sync")
    while True:
        saved = graph.get_state(cfg)
        if not saved.next:
            return None
        node, = saved.next
        status = state["status"]
        if node == "wait_plan":
            if status == "analyzing":
                return None
            signal = "planned" if status in {"producing", "awaiting_confirmation"} else status
        elif node == "approve_plan":
            if status == "awaiting_confirmation":
                return None
            signal = {"decision": "approved" if status == "producing" else status, "batch": state["batch"]}
        elif node == "wait_assets":
            statuses = job_statuses(db, state["id"], saved.values["batch"])
            if statuses & {"queued", "working"}:
                return None
            result = graph.invoke(Command(resume=True), cfg, durability="sync")
            return result["decision"]
        elif node == "review_screen":
            review = state.get("screenReview")
            if not review or review["revision"] != state["revision"] or review["status"] != "approved":
                return None
            signal = "approved"
        else:
            raise RuntimeError(f"Unexpected durable screen node: {node}")
        graph.invoke(Command(resume=signal), cfg, durability="sync")


def position(flow, run):
    with flow.connect() as db:
        return compiled(db).get_state(config(run)).next
