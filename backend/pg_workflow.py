"""M2 state and durable dispatch. Artifacts live on the API/worker shared volume."""
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import local
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import screen_graph
from .billing import check_project_available, reserve
from .artifacts import ArtifactUnavailable, S3Artifacts, file_hash
from .contract import ui_pack
from .skill_rules import active_skill, delivery_overrides
from .atlas import find_sheet
from .workflow import BUSY, Conflict, QuotaUnavailable, Workflow, export_zip_name


def production_kind(kind):
    return kind in {"asset", "atlas"}


class LostLease(Exception):
    pass


class PgWorkflow(Workflow):
    def __init__(self, root, provider, dsn):
        self.root = root
        self.provider = provider
        self.dsn = dsn
        self.store = S3Artifacts.from_env()
        self.work_root = Path(os.environ.get("GAMEUI_S3_WORK_DIR") or root)
        if self.store:
            (self.work_root / "runs").mkdir(parents=True, exist_ok=True)
        self.context = local()
        (root / "runs").mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(499817031)")
            db.execute(Path(__file__).with_name("m2.sql").read_text("utf-8"))

        screen_graph.setup(self.dsn)

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row)

    @contextmanager
    def connection(self):
        transaction = getattr(self.context, "db", None)
        if transaction is not None:
            yield transaction
        else:
            with self.connect() as db:
                yield db

    @contextmanager
    def guard(self, run):
        if getattr(self.context, "db", None) is not None:
            yield
            return
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (run,))
            job = getattr(self.context, "job", None)
            if job:
                if job["run_id"] != run:
                    raise LostLease()
                valid = db.execute(
                    """SELECT id FROM gameui_jobs WHERE id=%s AND fence=%s AND status='working'
                       AND lease_until>clock_timestamp() FOR UPDATE""", (job["id"], job["fence"])
                ).fetchone()
                if not valid:
                    raise LostLease()
            self.context.db = db
            try:
                yield
            finally:
                self.context.db = None

    def project(self, key):
        with self.connection() as db:
            row = db.execute("SELECT id,name FROM gameui_projects WHERE id=%s", (key,)).fetchone()
            if not row:
                raise FileNotFoundError(key)
            return row

    def projects(self, owner_id):
        with self.connection() as db:
            return db.execute("SELECT id,name FROM gameui_projects WHERE owner_id=%s ORDER BY name,id", (owner_id,)).fetchall()

    def recent_projects(self, owner_id):
        with self.connection() as db:
            return db.execute("""
                SELECT p.id,p.name,latest.id AS "sourceRun"
                FROM gameui_projects p
                LEFT JOIN LATERAL (
                    SELECT r.id,r.state->'events'->-1->>'time' AS activity
                    FROM gameui_runs r
                    WHERE r.project_id=p.id
                    ORDER BY activity DESC NULLS LAST,r.id DESC LIMIT 1
                ) latest ON true
                WHERE p.owner_id=%s
                ORDER BY latest.activity DESC NULLS LAST,p.name,p.id
                LIMIT 3
            """, (owner_id,)).fetchall()

    def create_project(self, name, owner_id=None):
        with self.connection() as db:
            return db.execute("INSERT INTO gameui_projects(id,name,owner_id) VALUES (%s,%s,%s) RETURNING id,name",
                              (uuid4().hex, name, owner_id)).fetchone()

    def runs_for_project(self, project):
        with self.connection() as db:
            return [row["state"] for row in db.execute("SELECT state FROM gameui_runs WHERE project_id=%s",
                                                       (project,))]

    def get(self, run):
        with self.connection() as db:
            row = db.execute("SELECT state FROM gameui_runs WHERE id=%s", (run,)).fetchone()
            if not row:
                raise FileNotFoundError(run)
            return row["state"]

    def start_auto_production(self, run):
        # put() has already committed the plan and its individual jobs together.
        pass

    def new_directory(self, run):
        return (self.work_root if self.store else self.root) / "runs" / run

    def directory(self, run):
        if self.work_root != self.root and self.get(run).get("artifactBucket"):
            return self.work_root / "runs" / run
        return super().directory(run)

    def object_store(self, state):
        bucket = state.get("artifactBucket")
        if not bucket:
            return None
        if not self.store or self.store.bucket != bucket:
            raise ArtifactUnavailable("此任务的对象存储桶尚未正确配置。")
        return self.store

    def save_new(self, state, source):
        if not self.store:
            return super().save_new(state, source)
        state["artifactBucket"] = self.store.bucket
        state["progressivePublish"] = True
        record = self.stage_file(state, "source.png", source, {})
        with self.guard(state["id"]):
            super().save_new(state, source)
            self.record_files([record])

    def stage_file(self, state, relative, path, known):
        sha = file_hash(path)
        if sha not in known:
            known[sha] = self.object_store(state).upload(state["project"], state["id"], path, sha)
        return (state["id"], relative, *known[sha])

    def known_objects(self, run):
        with self.connection() as db:
            rows = db.execute("SELECT DISTINCT object_key,sha256,size_bytes FROM gameui_artifacts WHERE run_id=%s",
                              (run,)).fetchall()
        return {r["sha256"]: (r["object_key"], r["sha256"], r["size_bytes"]) for r in rows}

    def record_files(self, rows, db=None):
        database = self.context.db if db is None else db
        with database.cursor() as cursor:
            cursor.executemany("""INSERT INTO gameui_artifacts(run_id,path,object_key,sha256,size_bytes)
                                  VALUES(%s,%s,%s,%s,%s)""", rows)

    def artifact(self, run, relative):
        state = self.get(run)
        store = self.object_store(state)
        if not store:
            return super().artifact(run, relative)
        with self.connection() as db:
            row = db.execute("SELECT * FROM gameui_artifacts WHERE run_id=%s AND path=%s",
                             (run, relative)).fetchone()
        if not row:
            raise ArtifactUnavailable("已发布制品缺少对象记录。")
        return store.materialize(row, self.work_root / "cache" / run / relative)

    def revision_directory(self, run, revision):
        state = self.get(run)
        store = self.object_store(state)
        if not store:
            return super().revision_directory(run, revision)
        self.ensure_revision(state, revision)
        prefix = f"revisions/{revision}/"
        with self.connection() as db:
            rows = db.execute("""SELECT * FROM gameui_artifacts
                                 WHERE run_id=%s AND starts_with(path,%s) AND right(path,4)<>'.zip'""",
                              (run, prefix)).fetchall()
        cache = self.work_root / "cache" / run
        for row in rows:
            store.materialize(row, cache / row["path"])
        return cache / prefix

    def ensure_revision(self, state, revision):
        history = state.get("versionHistory", {})
        if not history.get(str(revision), {}).get("deferred"):
            return
        run = state["id"]
        manifest = f"revisions/{revision}/manifest.json"
        with self.connect() as db:
            # This lock coalesces concurrent reads of a draft without blocking the asset queue.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (f"{run}:{revision}",))
            if db.execute("SELECT 1 FROM gameui_artifacts WHERE run_id=%s AND path=%s", (run, manifest)).fetchone():
                return
            assets = {}
            for index in range(1, revision + 1):
                item = history[str(index)]["asset"]
                assets[item["id"]] = item
            records = self.stage_revision(state, assets, revision, self.known_objects(run))
            self.record_files(records, db)

    def preview_artifact(self, run, revision):
        self.ensure_revision(self.get(run), revision)
        return super().preview_artifact(run, revision)

    def export_rules(self, kind):
        if kind != "unity":
            return {}
        with self.connect() as db:
            return delivery_overrides(active_skill(db))

    def export(self, run, kind, revision=None):
        state = self.get(run)
        revision = state["revision"] if revision is None else revision
        if not self.object_store(state) or not revision:
            return super().export(run, kind, revision)
        prefix = f"revisions/{revision}/"
        if kind == "manifest":
            self.ensure_revision(state, revision)
            return self.artifact(run, prefix + "manifest.json")
        rules = self.export_rules(kind)
        relative = prefix + export_zip_name(kind, rules)
        with self.connection() as db:
            saved = db.execute("SELECT 1 FROM gameui_artifacts WHERE run_id=%s AND path=%s",
                               (run, relative)).fetchone()
        if not saved:
            directory = self.revision_directory(run, revision)
            with TemporaryDirectory(dir=self.work_root) as staging:
                path = Path(staging) / (kind + ".zip")
                self.write_export(directory, kind, path, rules)
                record = self.stage_file(state, relative, path, {})
            with self.connect() as db:
                db.execute("""INSERT INTO gameui_artifacts(run_id,path,object_key,sha256,size_bytes)
                              VALUES(%s,%s,%s,%s,%s) ON CONFLICT (run_id,path) DO NOTHING""", record)
        return self.artifact(run, relative)

    def put(self, state, status=None, message=None):
        db = self.context.db
        first = not state["events"]
        if first:
            rules = active_skill(db)
            state["scope"] = "screen"
            state["skillRevision"] = rules["revision"]
            state["skillRules"] = {key: rules[key] for key in ("splitting", "generation")}
        job = getattr(self.context, "job", None)
        if state.get("closedAfterUnknown"):
            status = "cancelled"
        if state["cancel"]:
            db.execute("UPDATE gameui_jobs SET status='cancelled' WHERE run_id=%s AND status='queued'", (state["id"],))
            if not db.execute("SELECT id FROM gameui_jobs WHERE run_id=%s AND batch=%s AND status='working' LIMIT 1",
                              (state["id"], state.get("batch", ""))).fetchone() and status != "uncertain":
                status = "cancelled"
        if status in {"analyzing", "producing", "regenerating"}:
            state["batch"] = uuid4().hex
        visual_start = False
        if state.get("scope") == "screen" and status == "completed":
            review = state.get("screenReview") or {}
            if review.get("revision") != state["revision"]:
                if review.get("status") == "approved":
                    # Older records may only contain the current receipt.
                    prior = state.setdefault("versionHistory", {}).setdefault(str(review["revision"]), {})
                    prior["reviewedAt"] = review["time"]
                state["screenReview"] = {"revision": state["revision"], "status": "pending"}
                # Direct PNG replacement can open a review without an asset job.
                visual_start = job is None
        self.update_summary(state, status, message)
        db.execute("""INSERT INTO gameui_runs VALUES (%s,%s,%s)
                      ON CONFLICT (id) DO UPDATE SET state=excluded.state""",
                   (state["id"], state["project"], Jsonb(state)))
        if state.get("scope") == "screen":
            if visual_start:
                screen_graph.advance(db, state, start="visual")
            elif status in {"analyzing", "producing", "regenerating", "awaiting_confirmation",
                          "cancelled", "uncertain", "failed"}:
                start = {"analyzing": "analysis", "regenerating": "redo"}.get(status)
                screen_graph.advance(db, state, start)
        else:
            self.dispatch_legacy(db, state, status)
        if job:
            if any(row["state"] == "submitted" and row.get("job") == job["id"] for row in state["attempts"]):
                db.execute("UPDATE gameui_jobs SET touched_provider=true WHERE id=%s", (job["id"],))
            if job["kind"] == "analysis" and status in {"awaiting_confirmation","producing","failed","uncertain","cancelled"}:
                db.execute("UPDATE gameui_jobs SET applied=true WHERE id=%s", (job["id"],))

    @staticmethod
    def dispatch_legacy(db, state, status):
        if status == "analyzing":
            tasks = [("analysis", "", "")]
        elif status == "producing":
            tasks = [("asset", asset["id"], "") for asset in state["plan"]["assets"]]
        elif status == "regenerating":
            tasks = screen_graph.redo_jobs(state)
        else:
            tasks = []
        for kind, asset, notes in tasks:
            db.execute("""INSERT INTO gameui_jobs(run_id,batch,kind,asset,notes) VALUES (%s,%s,%s,%s,%s)
                          ON CONFLICT DO NOTHING""", (state["id"], state["batch"], kind, asset, notes))

    def resume_options(self, state):
        cancelled = state["status"] == "cancelled"
        options = {"resumable": 0, "canRestorePlan": False}
        if (state.get("scope") != "screen" or not state.get("plan")
                or not (cancelled or state["status"] == "uncertain" and not state["cancel"])):
            return options
        with self.connection() as db:
            jobs = db.execute("""SELECT count(*) FILTER (WHERE kind IN ('asset','atlas')) AS assets,
                                  count(*) FILTER (WHERE status='working' AND (kind IN ('asset','atlas') OR NOT applied)) AS active,
                                  count(*) FILTER (WHERE kind IN ('asset','atlas') AND NOT touched_provider
                                    AND (status='stopped' OR (%s AND status='cancelled'))) AS unsent
                                  FROM gameui_jobs WHERE run_id=%s AND batch=%s""",
                              (cancelled, state["id"], state["batch"])).fetchone()
        if not jobs["active"]:
            options.update(resumable=jobs["unsent"], canRestorePlan=cancelled and not jobs["assets"])
        return options

    def quota_jobs(self, state):
        if not state.get("plan") or not state.get("batch"):
            return []
        historical = [key for key, detail in state["failures"].items() if detail == QuotaUnavailable.message]
        with self.connection() as db:
            rows = db.execute("""SELECT id,asset,kind,touched_provider FROM gameui_jobs
                                 WHERE run_id=%s AND batch=%s AND kind IN ('asset','atlas')
                                   AND (status='quota_paused' OR
                                        (status='failed' AND NOT touched_provider AND asset=ANY(%s)))
                                 ORDER BY id""", (state["id"], state["batch"], historical)).fetchall()
        handoffs = state.get("reviewHandoffs", {})
        return [row for row in rows if not row["touched_provider"] or
                any(item.get("job") == row["id"] for item in handoffs.values())]

    def quota_running(self, state):
        with self.connection() as db:
            return db.execute("""SELECT 1 FROM gameui_jobs WHERE run_id=%s AND batch=%s
                                 AND status IN ('queued','working') LIMIT 1""",
                              (state["id"], state["batch"])).fetchone() is not None

    def quota_options(self, state):
        rows = self.quota_jobs(state)
        if not rows:
            return None
        handoffs = state.get("reviewHandoffs") or {}
        unsent, pending = [], []
        for row in rows:
            if row["touched_provider"]:
                matched = [key for key, item in handoffs.items() if item.get("job") == row["id"]]
                pending.extend(matched or [row["asset"]])
            elif row.get("kind") == "atlas":
                sheet = find_sheet(state.get("plan"), row["asset"])
                if sheet is None:
                    unsent.append(row["asset"])
                else:
                    unsent.extend(cell["id"] for cell in sheet["cells"])
            else:
                unsent.append(row["asset"])
        return {"unsent": unsent, "reviewPending": pending, "canResume": not self.quota_running(state)}

    def resume(self, run):
        with self.guard(run):
            state = self.get(run)
            db = self.context.db
            quota = self.quota_jobs(state)
            if quota:
                return self.resume_quota(state, quota)
            options = self.resume_options(state)
            count = options["resumable"]
            if not (options["canRestorePlan"] or count):
                raise Conflict("当前没有可恢复的资产计划或未发送资产。")
            cancelled = state["status"] == "cancelled"
            state["cancel"] = False
            state.pop("closedAfterUnknown", None)
            if options["canRestorePlan"]:
                self.put(state, "awaiting_confirmation", "已重新打开原资产计划，请确认后开始生产。")
                screen_graph.advance(db, state, start="plan")
                return 0
            count = db.execute("""UPDATE gameui_jobs SET status='queued',owner=NULL,lease_until=NULL
                                  WHERE run_id=%s AND batch=%s AND kind IN ('asset','atlas') AND NOT touched_provider
                                    AND (status='stopped' OR (%s AND status='cancelled'))""",
                               (run, state["batch"], cancelled)).rowcount
            state["status"] = "producing"
            self.put(state, message=f"已恢复 {count} 项未发送资产，既有调用保留原记录。")
            screen_graph.advance(db, state, start="resume")
            return count

    def resume_quota(self, state, jobs):
        if self.quota_running(state):
            raise Conflict("请等待已开始的请求结束，再恢复额度暂停的资产。")
        needs_review = any(row["touched_provider"] for row in jobs)
        minimum = self.provider.review_cost + (0 if needs_review else self.provider.image_cost)
        db = self.context.db
        check_project_available(db, state, minimum)
        db.execute("""UPDATE gameui_jobs SET status='queued',owner=NULL,lease_until=NULL
                      WHERE id=ANY(%s)""", ([row["id"] for row in jobs],))
        for row in jobs:
            if state["failures"].get(row["asset"]) == QuotaUnavailable.message:
                state["failures"].pop(row["asset"])
        state.update(cancel=False, status="producing")
        state.pop("closedAfterUnknown", None)
        self.put(state, message=f"已恢复 {len(jobs)} 项额度暂停资产，已有候选图将从审核继续。")
        if state.get("scope") == "screen":
            screen_graph.advance(db, state, start="resume")
        return len(jobs)

    def approve_screen(self, run, revision, reviewer):
        with self.guard(run):
            state = self.get(run)
            review = state.get("screenReview") or {}
            if (state["status"] != "completed" or state["failures"] or state["revision"] != revision
                    or review.get("revision") != revision):
                raise Conflict("请刷新并核对当前完整版本。")
            if review["status"] == "approved":
                return review
            review.update(status="approved", reviewer=reviewer, time=datetime.now(timezone.utc).isoformat())
            state.setdefault("versionHistory", {}).setdefault(str(revision), {})["reviewedAt"] = review["time"]
            self.put(state, message=f"整屏版本 {revision} 已通过人工复核。")
            screen_graph.advance(self.context.db, state)
            return review

    def can_finish_review(self, state, asset):
        job = getattr(self.context, "job", None)
        return bool(job and any(row.get("job") == job["id"] and row["asset"] == asset
                                and row["kind"] == "generation" and row["state"] == "returned"
                                for row in state["attempts"]))

    def reserve_attempt(self, state, attempt):
        job = getattr(self.context, "job", None)
        review_buffer = self.provider.review_cost if job and attempt["kind"] == "generation" else 0
        reserve(self.context.db, state, attempt, self.provider, review_buffer)
        super().reserve_attempt(state, attempt)

    def save_attempt_result(self, state, attempt):
        self.context.db.execute("UPDATE gameui_costs SET outcome=%s,provider_request=%s WHERE attempt_id=%s",
                                (attempt["state"], attempt.get("requestId"), attempt["id"]))
        super().save_attempt_result(state, attempt)

    def update_summary(self, state, status=None, message=None):
        job = getattr(self.context, "job", None)
        if job:
            for row in state["attempts"]:
                if row["state"] == "submitted" and "job" not in row:
                    row["job"] = job["id"]
        super().update_summary(state, status, message)

    def keep_candidate(self, run, key, image, similarity, atlas=False):
        state = self.get(run)
        if not self.object_store(state):
            return super().keep_candidate(run, key, image, similarity, atlas)
        relative = image.relative_to(self.directory(run)).as_posix()
        record = self.stage_file(state, relative, image, self.known_objects(run))
        with self.guard(run):
            self.record_files([record])
            super().keep_candidate(run, key, image, similarity, atlas)

    def defer_review(self, run, asset, reference, image, scope, size, generation):
        job = getattr(self.context, "job", None)
        if not job:
            return
        state = self.get(run)
        key = asset["id"]
        if state.get("reviewHandoffs", {}).get(key, {}).get("job") == job["id"]:
            return
        directory = self.directory(run)
        reference_path, image_path = (path.relative_to(directory).as_posix() for path in (reference, image))
        records = []
        if self.object_store(state):
            known = self.known_objects(run)
            records = [self.stage_file(state, path, file, known) for path, file in
                       ((reference_path, reference), (image_path, image))]
        with self.guard(run):
            state = self.get(run)
            if records:
                self.record_files(records)
            state.setdefault("reviewHandoffs", {})[key] = {
                "job": job["id"], "file": image_path, "reference": reference_path,
                "scope": scope, "region": asset["sourceRegion"], "size": size, "generation": generation,
            }
            state.setdefault("reviewCandidates", {})[key] = {
                "id": image.parent.name, "file": image_path, "similarity": None,
                "atlas": bool((generation or {}).get("atlas")),
            }
            self.put(state)

    def continue_asset_review(self, state, job):
        if job.get("kind") == "atlas":
            keys = [key for key, handoff in (state.get("reviewHandoffs") or {}).items()
                    if handoff.get("job") == job["id"]]
            if not keys:
                return False
            for key in keys:
                self._finish_handoff(state, job, key, review_for_asset=True)
            # The sheet is settled once every deferred cell has been reviewed. Record that
            # before the worker returns, so a crash cannot turn a finished sheet into a failure.
            self.mark_sheet_applied()
            return True
        return self._finish_handoff(state, job, job["asset"], review_for_asset=False)

    def _finish_handoff(self, state, job, key, *, review_for_asset):
        handoff = (state.get("reviewHandoffs") or {}).get(key)
        if not handoff or handoff["job"] != job["id"]:
            return False
        if any(attempt["kind"] == "review" and attempt.get("job") == job["id"]
               and (not review_for_asset or attempt.get("asset") == key)
               for attempt in state["attempts"]):
            return False
        run = state["id"]
        asset = next(item for item in state["plan"]["assets"] if item["id"] == key)
        reference, image = (self.artifact(run, handoff[field]) for field in ("reference", "file"))
        if self.object_store(state):
            # S3 materializes reads in its cache. Publication and rejected candidates
            # need paths in the job's own work directory.
            working = self.directory(run) / "attempt_files" / uuid4().hex
            working.mkdir(parents=True)
            reference, image = (Path(shutil.copyfile(source, working / source.name)) for source in (reference, image))
        generation = handoff["generation"]
        self.review_and_publish(run, {**asset, "sourceRegion": handoff["region"]}, reference, image,
                                handoff["scope"], handoff["size"], generation,
                                bool((generation or {}).get("atlas")))
        return True

    def stage_revision(self, state, assets, revision, known, candidate=None):
        with TemporaryDirectory(dir=self.work_root) as tmp:
            staging = Path(tmp)
            self.build_revision(state, assets, revision, staging, candidate)
            return [self.stage_file(state, f"revisions/{revision}/{path.relative_to(staging).as_posix()}", path, known)
                    for path in staging.rglob("*") if path.is_file()]

    @staticmethod
    def can_defer_revision(state, key, generation):
        return (state.get("progressivePublish") and generation is not None
                and state["status"] != "regenerating" and key not in state["assets"]
                and len(state["assets"]) + 1 < state["planned"])

    def publish_intermediate_asset(self, state, asset, image, shape, generation):
        run, key = state["id"], asset["id"]
        item = self.updated_asset(state, asset, image, shape, generation)
        layers = [layer for layer in state["plan"]["layers"] if layer.get("asset") == key]
        row = self.delivery_asset(item, image.name, layers)
        ui_pack.validate({"schemaVersion": 2, "sourceSize": state["size"], "assets": [row], "layers": layers},
                         image.parent, prepare=True, independent=True)
        record = self.stage_file(state, item["master"], image, {})
        item["contentSha256"] = record[3]
        with self.guard(run):
            current = self.get(run)
            if not self.can_defer_revision(current, key, generation):
                return False
            if any(existing["contentSha256"] == item["contentSha256"] for existing in current["assets"].values()):
                raise ValueError(f"Duplicate PNG content: {key}. Reuse the original asset ID.")
            assets = {**current["assets"], key: item}
            self.record_files([record])
            self.commit_asset(current, assets, asset, current["revision"] + 1, generation, deferred=True)
            self.mark_applied()
            return True

    def activate(self, run, asset, image, shape, generation):
        state = self.get(run)
        if not self.object_store(state):
            with self.guard(run):
                self.check_manual_activation(self.get(run), generation)
                super().activate(run, asset, image, shape, generation)
                self.mark_applied()
            return
        if self.can_defer_revision(state, asset["id"], generation):
            if self.publish_intermediate_asset(state, asset, image, shape, generation):
                return
            state = self.get(run)
        known = self.known_objects(run)
        while True:
            assets = self.updated_assets(state, asset, image, shape, generation)
            revision = state["revision"] + 1
            master = assets[asset["id"]]["master"]
            master_record = self.stage_file(state, master, image, known)
            if state.get("progressivePublish"):
                assets[asset["id"]]["contentSha256"] = master_record[3]
            records = [master_record, *self.stage_revision(state, assets, revision, known, (asset["id"], image))]
            # Network I/O and rendering are complete. Recheck the lease and base revision.
            with self.guard(run):
                current = self.get(run)
                self.check_manual_activation(current, generation)
                if current["revision"] == state["revision"]:
                    self.record_files(records)
                    self.commit_asset(current, assets, asset, revision, generation)
                    self.mark_applied()
                    return
                state = current

    def check_manual_activation(self, state, generation):
        if generation is None and (state["status"] in BUSY or
                                    state["status"] == "quota_paused" and self.quota_running(state)):
            raise Conflict("请等待当前生产结束。")

    def commit_asset(self, state, assets, asset, revision, generation, *, deferred=False):
        if generation is None:
            waiting = self.quota_jobs(state)
            handoffs = state.get("reviewHandoffs") or {}
            covered = [row for row in waiting if row["asset"] == asset["id"] or (
                row.get("kind") == "atlas" and handoffs.get(asset["id"], {}).get("job") == row["id"])]
            handoffs.pop(asset["id"], None)
            replaced = [row["id"] for row in covered if row.get("kind") != "atlas" or not any(
                item.get("job") == row["id"] for item in handoffs.values())]
            if replaced:
                self.context.db.execute("UPDATE gameui_jobs SET status='done',applied=true WHERE id=ANY(%s)",
                                        (replaced,))
            if waiting and not state["cancel"] and state["status"] != "uncertain":
                state["status"] = "quota_paused" if len(waiting) > len(replaced) else "partial"
        super().commit_asset(state, assets, asset, revision, generation, deferred=deferred)

    def mark_applied(self):
        job = getattr(self.context, "job", None)
        # One published cell is not the whole sheet. applied is set only after every cell is settled.
        if job and job["kind"] != "atlas":
            self.context.db.execute("UPDATE gameui_jobs SET applied=true WHERE id=%s", (job["id"],))

    def mark_sheet_applied(self):
        job = getattr(self.context, "job", None)
        if not job or job["kind"] != "atlas":
            return
        with self.guard(job["run_id"]):
            self.context.db.execute("UPDATE gameui_jobs SET applied=true WHERE id=%s", (job["id"],))

    def claim(self, owner, lease_seconds):
        with self.connect() as db:
            return db.execute("""
                WITH pick AS (
                    SELECT j.id FROM gameui_jobs j JOIN gameui_runs r ON r.id=j.run_id
                    WHERE (j.status='queued' OR (j.status='working' AND j.lease_until<=clock_timestamp()))
                    AND (r.state->>'fixture')::boolean=%s
                    ORDER BY ((COALESCE(r.state->'reviewHandoffs','{}'::jsonb) ? j.asset) OR EXISTS (
                        SELECT 1 FROM jsonb_each(COALESCE(r.state->'reviewHandoffs','{}'::jsonb)) AS handoff(key, value)
                        WHERE handoff.value->>'job' = j.id::text)) DESC, j.id
                    FOR UPDATE OF j SKIP LOCKED LIMIT 1
                )
                UPDATE gameui_jobs j SET status='working', owner=%s, fence=j.fence+1,
                       lease_until=clock_timestamp()+%s*interval '1 second'
                FROM pick WHERE j.id=pick.id RETURNING j.*
            """, (bool(self.provider.fixture), owner, lease_seconds)).fetchone()

    def heartbeat(self, job, lease_seconds):
        with self.connect() as db:
            return db.execute("""UPDATE gameui_jobs SET lease_until=clock_timestamp()+%s*interval '1 second'
                    WHERE id=%s AND fence=%s AND status='working' AND lease_until>clock_timestamp()""",
                              (lease_seconds,job["id"],job["fence"])).rowcount == 1

    def finish(self, job, outcome, detail=""):
        run = job["run_id"]
        with self.guard(run):
            db = self.context.db
            state = self.get(run)
            unresolved = any(
                row.get("job") == job["id"] and row["state"] in {"submitted", "uncertain"}
                for row in state["attempts"]
            )
            if unresolved:
                outcome = "uncertain"
                detail = detail or "供应商请求结果待核实。"
            current_job = db.execute("SELECT applied,touched_provider FROM gameui_jobs WHERE id=%s", (job["id"],)).fetchone()
            if production_kind(job["kind"]) and not current_job["touched_provider"]:
                if state["cancel"]:
                    outcome, detail = "cancelled", ""
                elif state["status"] == "uncertain":
                    outcome, detail = "stopped", ""
            applied = current_job["applied"]
            if applied and production_kind(job["kind"]) and not unresolved:
                # Publication committed before the Worker lost its finalization transaction.
                outcome, detail = "done", ""
            db.execute("UPDATE gameui_jobs SET status=%s,lease_until=NULL WHERE id=%s", (outcome, job["id"]))
            if state.get("scope") == "screen" and outcome != "quota_paused":
                db.execute("""INSERT INTO gameui_job_events(job_id,run_id,batch,outcome)
                              VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                           (job["id"], run, job["batch"], outcome))
            if job["kind"] == "analysis" and applied:
                # The analysis transition and any asset jobs were committed together.
                return
            if outcome == "uncertain":
                for row in state["attempts"]:
                    if row.get("job") == job["id"] and row["state"] == "submitted":
                        row["state"] = "uncertain"
                        db.execute("UPDATE gameui_costs SET outcome='uncertain' WHERE attempt_id=%s",(row["id"],))
                db.execute("UPDATE gameui_jobs SET status='stopped' WHERE run_id=%s AND batch=%s AND status='queued'",
                           (run,job["batch"]))
            if outcome == "quota_paused":
                handoffs = state.get("reviewHandoffs") or {}
                paused_jobs = [item["job"] for item in handoffs.values() if isinstance(item.get("job"), int)]
                job_match = " OR id=ANY(%s)" if paused_jobs else ""
                params = [run, job["batch"], list(handoffs)]
                if paused_jobs:
                    params.append(paused_jobs)
                db.execute(f"""UPDATE gameui_jobs SET status='quota_paused' WHERE run_id=%s AND batch=%s
                              AND kind IN ('asset','atlas') AND status='queued'
                              AND (NOT touched_provider OR asset=ANY(%s){job_match})""", params)
                detail = ""
            if job["asset"]:
                state.setdefault("assetPhases", {}).pop(job["asset"], None)
                state.setdefault("assetPhaseStarted", {}).pop(job["asset"], None)
                handoffs = state.get("reviewHandoffs")
                if outcome != "quota_paused" and handoffs is not None:
                    if job.get("kind") == "atlas":
                        if outcome == "done":
                            for key, item in list(handoffs.items()):
                                if item.get("job") == job["id"]:
                                    handoffs.pop(key, None)
                    else:
                        handoffs.pop(job["asset"], None)
                planned = {asset["id"] for asset in (state.get("plan") or {}).get("assets", [])}
                if detail and job["asset"] in planned:
                    state["failures"][job["asset"]] = detail
                    label = next(asset["label"] for asset in state["plan"]["assets"] if asset["id"] == job["asset"])
                    detail = f"{label} · {detail}"
            if job["kind"] == "analysis":
                if outcome in {"uncertain","failed","cancelled"}:
                    self.put(state, outcome, detail or "分析已停止。")
                return
            if state.get("scope") == "screen":
                decision = screen_graph.advance(db, state)
                messages = {"completed": "计划资产已就绪，请并排复核整屏。",
                            "partial": "部分资产可交付，请检查缺件或返工项。",
                            "failed": "本轮生产失败。", "cancelled": "当前生产已停止。",
                            "uncertain": "供应商请求结果待核实。"}
                if outcome == "uncertain" and decision is None:
                    decision = "uncertain"
                if outcome == "quota_paused" and not state["cancel"] and state["status"] != "uncertain":
                    decision = "quota_paused"
                    if state["status"] != "quota_paused":
                        detail = "账号额度不足，本任务已暂停派发。已开始的调用可以完成。"
                self.put(state, decision, detail or messages.get(decision))
                return
            statuses = {row["status"] for row in db.execute(
                "SELECT status FROM gameui_jobs WHERE run_id=%s AND batch=%s", (run,job["batch"]))}
            if "uncertain" in statuses:
                status = "uncertain"
            elif "quota_paused" in statuses and not state["cancel"]:
                status = "quota_paused"
            elif statuses & {"working","queued"}:
                status = None
            elif state["cancel"]:
                status = "cancelled"
            elif "failed" in statuses:
                status = "partial" if state["assets"] else "failed"
            else:
                status = "completed" if len(state["assets"]) == state["planned"] else "partial"
            self.put(state, status, detail or ("当前计划已完成。" if status == "completed" else None))
