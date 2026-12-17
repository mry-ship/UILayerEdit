import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Annotated, Literal
from zipfile import ZipFile

from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi import APIRouter, Depends, FastAPI, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from PIL import Image

from .auth import auth_router, authorized_events, project_access
from .admin import management_router, runtime_flow
from .admin_auth import admin_auth_router
from .billing import account_report, check_available
from .artifacts import ArtifactUnavailable
from .atlas import mix_plan
from .contract import SCREEN_ASSET_LIMIT, SCREEN_LAYER_LIMIT, IMAGE_LIMIT, ROOT, marked_similarity_preview, normalized_image, ui_pack
from .integration import PREFIX as INTEGRATION_PREFIX, integration_router
from .plan_edits import PlanEdit
from .providers import ArkProvider
from .workflow import BUSY, FONT, Conflict, QuotaUnavailable, Workflow, read_json

Identifier = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
AtlasID = Annotated[str, Field(pattern=r"^atlas_[0-9a-f]{8}$")]
AssetID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Name = Annotated[str, Field(min_length=1, max_length=100)]
Revision = Annotated[int, Field(gt=0)]
ExportFormat = Literal["png", "standard", "unity", "manifest"]


class ProjectBody(BaseModel):
    name: Name


class Approval(BaseModel):
    excluded: list[AssetID] = Field(default_factory=list, max_length=SCREEN_ASSET_LIMIT)
    excludedLayers: list[AssetID] = Field(default_factory=list, max_length=SCREEN_LAYER_LIMIT)
    planVersion: int | None = Field(default=None, ge=0)


class ScreenReview(BaseModel):
    revision: int = Field(gt=0)


class ProjectAssetChoice(BaseModel):
    run: Identifier
    asset: AssetID
    version: int = Field(gt=0)


class ProjectAssetExport(BaseModel):
    assets: list[ProjectAssetChoice] = Field(min_length=1)


class Regeneration(BaseModel):
    notes: str = Field(default="", max_length=200)
    atlas: bool = False


def create_app(root: Path, provider=None, *, synchronous=False, database_url=None, headless=False):
    if headless and not database_url:
        raise ValueError("GAMEUI_DATABASE_URL is required for the integration service.")
    if database_url:
        from .pg_workflow import PgWorkflow
        workflow = PgWorkflow(root, provider, database_url)
    else:
        workflow = Workflow(root, provider, recover=False)
    pool = None if synchronous or database_url else ThreadPoolExecutor(max_workers=2, thread_name_prefix="w01")

    @asynccontextmanager
    async def lifespan(app):
        if not database_url:
            workflow.recover_interrupted()
        yield
        if pool:
            pool.shutdown(wait=True, cancel_futures=False)

    app = FastAPI(title="Game UI Split Integration" if headless else "Game UI Studio", lifespan=lifespan)

    if database_url and not headless:
        app.include_router(admin_auth_router(workflow))
        app.include_router(management_router(workflow))
        app.include_router(auth_router(workflow))
    elif not headless:
        @app.get("/api/auth/session")
        def local_session():
            return {"required": False, "user": None}

    def access(request: Request):
        if database_url:
            return project_access(workflow, request)

    business = APIRouter(dependencies=[Depends(access)])

    def active_flow():
        with runtime_flow(workflow) as scoped:
            yield scoped

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        if request.url.path.startswith(INTEGRATION_PREFIX + "/"):
            return integration_failure(422, "invalid_request", "请检查请求字段和取值范围。")
        if request.url.path.startswith(("/api/admin/", "/api/auth/")):
            return JSONResponse({"detail": "请检查输入字段和取值范围。"}, status_code=422)
        return await request_validation_exception_handler(request, error)

    @app.middleware("http")
    async def local_only(request, call_next):
        host = request.url.hostname
        origin = request.headers.get("origin")
        if not headless and host not in {"localhost", "127.0.0.1", "::1", "testserver"}:
            return JSONResponse({"detail": "此开发实例仅允许本机访问。"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin and origin not in {
            str(request.base_url).rstrip("/"), "http://localhost:5173", "http://127.0.0.1:5173"
        }:
            return JSONResponse({"detail": "不允许跨站提交生产任务。"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith(("/api/", INTEGRATION_PREFIX + "/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    def submit(function, *values):
        if database_url:
            return  # The same transaction that updates the run enqueues work.
        if pool:
            pool.submit(function, *values)
        else:
            function(*values)

    def public_asset(item):
        shown = {k: v for k, v in item.items() if k not in {"master", "generation", "contentSha256"}}
        art = shown.get("atlasArt")
        if isinstance(art, dict):
            shown["atlasArt"] = {k: art.get(k) for k in ("size", "similarity", "version")}
        return shown

    def public(run):
        state = workflow.get(run)
        quota = (workflow.quota_options(state) if database_url and
                 state["status"] in {"partial", "failed", "quota_paused", "uncertain", "cancelled"} else None)
        state["assets"] = {key: public_asset(item) for key, item in state["assets"].items()}
        if "reviewCandidates" in state:
            directory = workflow.directory(run)
            marked = {}
            for key, item in state["reviewCandidates"].items():
                atlas = bool(item.get("atlas"))
                relative = item.get("file")
                if not atlas and relative and (directory / relative).parent.joinpath("atlas.png").is_file():
                    atlas = True
                marked[key] = {k: v for k, v in item.items() if k != "file"}
                marked[key]["atlas"] = atlas
            state["reviewCandidates"] = marked
        state.pop("skillRules", None)
        state.pop("deliveryScopes", None)
        state.pop("artifactBucket", None)
        state.pop("notes", None)
        state.pop("budget", None)
        state.pop("versionHistory", None)
        state.pop("mix", None)
        state.pop("reviewHandoffs", None)
        attempts = state.pop("attempts", [])
        if state["status"] == "analyzing" and not state.get("analysisPhase") and attempts:
            last = attempts[-1]
            if last["kind"] == "analysis" and last["state"] in {"submitted", "returned"}:
                state["analysisPhase"] = "requesting" if last["state"] == "submitted" else "validating"
        state["unknownCalls"] = [
            {**{k: row.get(k) for k in ("id", "kind", "asset", "requestId", "maxFen")},
             "timeout": bool(row.get("timeout"))}
            for row in attempts if row["state"] == "uncertain"
        ]
        if quota:
            state["quotaPause"] = quota
            for key in [*quota["unsent"], *quota["reviewPending"]]:
                state["failures"].pop(key, None)
            if state["status"] in {"partial", "failed"}:
                state["status"] = "quota_paused"
        if database_url and state["status"] in {"uncertain", "cancelled"}:
            state.update(workflow.resume_options(state))
        layout = mix_plan(state.get("plan"))
        for sheet in layout["sheets"]:
            folder = workflow.atlas_folder(run, sheet["id"])
            ready = folder and ((folder / "model.png").is_file() or (folder / "generated.png").is_file())
            sheet["capture"] = folder.name if ready else None
        state["atlases"] = layout["sheets"]
        state["atlasSingles"] = layout["singles"]
        return state

    def integration_failure(status, code, message):
        return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)

    @app.exception_handler(Conflict)
    def blocked(request, error):
        if request.url.path.startswith(INTEGRATION_PREFIX + "/"):
            code = "quota_unavailable" if isinstance(error, QuotaUnavailable) else "state_conflict"
            return integration_failure(409, code, str(error))
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(ArtifactUnavailable)
    def storage_error(request, error):
        if request.url.path.startswith(INTEGRATION_PREFIX + "/"):
            return integration_failure(503, "storage_unavailable", str(error))
        return JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(FileNotFoundError)
    def missing(request, error):
        if request.url.path.startswith(INTEGRATION_PREFIX + "/"):
            return integration_failure(404, "resource_not_found", "未找到该资源。")
        return JSONResponse({"detail": "未找到该资源。"}, status_code=404)

    @app.get("/api/health")
    def health(workflow=Depends(active_flow)):
        provider = workflow.provider
        return {"provider": provider.name if provider else None,
                "fixture": bool(provider and provider.fixture), "scope": "m3-screen" if database_url else "m1",
                "analysisMaxFen": provider.analysis_cost if provider else None}

    @business.post("/api/projects", status_code=201)
    def create_project(body: ProjectBody, user=Depends(access)):
        if not body.name.strip():
            raise HTTPException(422, "请输入项目名。")
        if database_url:
            return workflow.create_project(body.name.strip(), user["id"])
        return workflow.create_project(body.name.strip())

    @business.get("/api/projects")
    def projects(user=Depends(access)):
        if database_url:
            return workflow.projects(user["id"])
        return workflow.projects()

    @business.get("/api/studio/recent-projects")
    def recent_projects(user=Depends(access)):
        if database_url:
            return workflow.recent_projects(user["id"])
        return workflow.recent_projects()

    @business.get("/api/projects/{project}")
    def project_get(project: Identifier):
        return workflow.project(project)

    @business.get("/api/projects/{project}/runs")
    def project_runs(project: Identifier):
        workflow.project(project)
        rows = []
        for state in workflow.runs_for_project(project):
            rows.append({key: state[key] for key in ("id", "name", "status", "revision", "completed")})
        return rows

    def require_screen(project, screen):
        state = workflow.get(screen)
        if state["project"] != project or (state.get("screenId") or state["id"]) != screen:
            raise FileNotFoundError(screen)
        return state

    def run_summary(state):
        events = state.get("events") or []
        return {**{key: state[key] for key in ("id", "name", "status", "revision", "completed", "fixture")},
                "createdAt": events[0]["time"] if events else None}

    def screen_record(origin, runs):
        runs = sorted(runs, key=lambda row: (row["createdAt"] or "", row["id"]), reverse=True)
        return {"id": origin["id"], "name": origin["name"], "originalRun": origin["id"],
                "latest": runs[0], "runCount": len(runs), "runs": runs}

    @business.get("/api/projects/{project}/screens")
    def project_screens(project: Identifier):
        workflow.project(project)
        states = workflow.runs_for_project(project)
        origins = {state["id"]: state for state in states}
        groups = {}
        for state in states:
            screen = state.get("screenId") or state["id"]
            groups.setdefault(screen, []).append(run_summary(state))
        rows = []
        for screen, runs in groups.items():
            record = screen_record(origins[screen], runs)
            del record["runs"]
            rows.append(record)
        return sorted(rows, key=lambda row: (row["latest"]["createdAt"] or "", row["id"]), reverse=True)

    @business.get("/api/projects/{project}/screens/{screen}")
    def screen_detail(project: Identifier, screen: Identifier):
        origin = require_screen(project, screen)
        runs = [run_summary(state) for state in workflow.runs_for_project(project)
                if (state.get("screenId") or state["id"]) == screen]
        return screen_record(origin, runs)

    @business.get("/api/projects/{project}/assets")
    def project_assets(project: Identifier):
        workflow.project(project)
        rows = []
        for state in workflow.runs_for_project(project):
            instances = Counter(layer["asset"] for layer in (state.get("plan") or {}).get("layers", ())
                                if layer.get("asset"))
            for asset in state["assets"].values():
                row = {key: asset.get(key) for key in ("id", "label", "category", "version", "size", "provenance", "similarity")}
                rows.append({**row, "run": state["id"], "screen": state["name"],
                             "instances": instances[asset["id"]], "fixture": state["fixture"]})
        return sorted(rows, key=lambda row: (row["label"].casefold(), row["run"], row["id"]))

    def current_asset(state, asset, version):
        item = state["assets"].get(asset)
        if not item:
            raise HTTPException(404, "该资产尚无可用版本。")
        if version is not None and item["version"] != version:
            raise Conflict("资产版本已更新，请刷新后重新选择。")
        return item

    @business.post("/api/projects/{project}/assets/export")
    def project_asset_export(project: Identifier, selection: ProjectAssetExport):
        workflow.project(project)
        states = {}
        files = {}
        for choice in selection.assets:
            if choice.run not in states:
                state = workflow.get(choice.run)
                if state["project"] != project:
                    raise FileNotFoundError(choice.run)
                states[choice.run] = state
            item = current_asset(states[choice.run], choice.asset, choice.version)
            prefix = "test-fixture/" if states[choice.run]["fixture"] else ""
            entry = f"{prefix}{choice.run}/{choice.asset}-v{choice.version}.png"
            files[entry] = (choice.run, item["master"])
        output = TemporaryFile()
        try:
            with ZipFile(output, "w") as archive:
                for entry, (run, path) in files.items():
                    archive.write(workflow.artifact(run, path), entry)
            output.seek(0)
        except BaseException:
            output.close()
            raise
        return StreamingResponse(iter(lambda: output.read(64 * 1024), b""), media_type="application/zip",
                                 headers={"Content-Disposition": 'attachment; filename="project-assets.zip"'},
                                 background=BackgroundTask(output.close))

    @business.post("/api/projects/{project}/runs", status_code=202)
    def create_run(project: Identifier, image: UploadFile, name: Annotated[str, Form(min_length=1, max_length=100)],
                   mode: Annotated[Literal["quick", "professional"], Form()] = "professional",
                   notes: Annotated[str, Form(max_length=200)] = "",
                   screen: Annotated[str | None, Form(pattern=r"^[0-9a-f]{32}$")] = None,
                   workflow=Depends(active_flow), user=Depends(access)):
        provider = workflow.provider
        workflow.project(project)
        if screen:
            require_screen(project, screen)
        if not name.strip():
            raise HTTPException(422, "请输入界面名。")
        if database_url and provider and not provider.fixture:
            with workflow.connect() as db:
                account = db.execute("SELECT id,quota_fen FROM gameui_users WHERE id=%s",(user["id"],)).fetchone()
                check_available(db, account, provider.analysis_cost)
        data = image.file.read(IMAGE_LIMIT + 1)
        if len(data) > IMAGE_LIMIT:
            raise HTTPException(413, "图片超过 16 MB。")
        try:
            data, size = normalized_image(data)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        run = workflow.create(project, name.strip(), notes, mode, None, data, size, screen=screen)
        if provider:
            submit(workflow.analyze, run)
        return {"id": run}

    @business.get("/api/runs/{run}")
    def state_get(run: Identifier):
        return public(run)

    @business.get("/api/runs/{run}/source")
    def source(run: Identifier):
        workflow.get(run)
        return FileResponse(workflow.artifact(run, "source.png"), media_type="image/png")

    @business.get("/api/runs/{run}/events")
    def events(run: Identifier, request: Request, last_event_id: Annotated[int | None, Header()] = None,
               after: Annotated[int, Query(ge=0)] = 0):
        workflow.get(run)

        async def stream():
            cursor = max(last_event_id or 0, after)
            interval = 0
            while not await request.is_disconnected():
                if database_url:
                    changes = await asyncio.to_thread(authorized_events, workflow, run, request, cursor)
                    if changes is None:
                        yield "event: access-ended\ndata: {}\n\n"
                        return
                else:
                    state = await asyncio.to_thread(workflow.get, run)
                    changes = [row for row in state["events"] if row["id"] > cursor]
                for row in changes:
                    cursor = row["id"]
                    yield f"id: {cursor}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
                interval += 1
                if interval == 15:
                    yield ": heartbeat\n\n"
                    interval = 0
                await asyncio.sleep(1)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @business.post("/api/runs/{run}/plan/edit")
    def edit_plan(run: Identifier, body: PlanEdit, workflow=Depends(active_flow)):
        workflow.edit_plan(run, body)
        return public(run)

    @business.post("/api/runs/{run}/approve", status_code=202)
    def approve(run: Identifier, body: Approval, workflow=Depends(active_flow)):
        if not workflow.provider:
            raise Conflict("模型未配置或已停用。")
        workflow.approve(run, excluded=body.excluded, plan_version=body.planVersion,
                         excluded_layers=body.excludedLayers)
        submit(workflow.produce, run)
        return {"id": run}

    if database_url:
        @business.post("/api/runs/{run}/resume", status_code=202)
        def resume(run: Identifier, workflow=Depends(active_flow)):
            if not workflow.provider:
                raise Conflict("模型未配置或已停用。")
            return {"resumed": workflow.resume(run)}

        @business.post("/api/runs/{run}/screen-review")
        def approve_screen(run: Identifier, body: ScreenReview, user=Depends(access), workflow=Depends(active_flow)):
            return workflow.approve_screen(run, body.revision, user["id"])

    @business.post("/api/runs/{run}/cancel", status_code=202)
    def cancel(run: Identifier, workflow=Depends(active_flow)):
        with workflow.guard(run):
            state = workflow.get(run)
            if state.get("closedAfterUnknown"):
                return {"id": run}
            if state["status"] == "uncertain":
                state["closedAfterUnknown"] = True
                state["cancel"] = True
                workflow.put(state, "cancelled", "已结束本地任务。已发出的调用可在费用台账核对。")
                return {"id": run}
            if state["status"] not in BUSY | {"awaiting_confirmation"}:
                raise Conflict("当前任务已停止或完成。")
            state["cancel"] = True
            workflow.put(state, None if state["status"] in BUSY else "cancelled", "已请求停止新的模型请求。")
        return {"id": run}

    @business.post("/api/runs/{run}/atlases/generate", status_code=202)
    def generate_mix(run: Identifier, workflow=Depends(active_flow)):
        workflow.begin_mix(run)
        submit(workflow.produce_mix, run)
        return {"id": run}

    @business.get("/api/runs/{run}/atlases/{atlas_id}/preview")
    def atlas_preview(run: Identifier, atlas_id: AtlasID, workflow=Depends(active_flow)):
        workflow.get(run)
        return Response(workflow.atlas_preview(run, atlas_id), media_type="image/png",
                        headers={"Cache-Control": "no-cache"})

    @business.get("/api/runs/{run}/atlases/{atlas_id}/result")
    def atlas_result(run: Identifier, atlas_id: AtlasID, workflow=Depends(active_flow)):
        workflow.get(run)
        return Response(workflow.atlas_result(run, atlas_id), media_type="image/png",
                        headers={"Cache-Control": "no-cache"})

    @business.get("/api/runs/{run}/atlas-screen")
    def atlas_screen(run: Identifier, workflow=Depends(active_flow)):
        workflow.get(run)
        return Response(workflow.atlas_screen(run), media_type="image/png",
                        headers={"Cache-Control": "no-cache"})

    @business.post("/api/runs/{run}/atlases/{atlas_id}/generate", status_code=202)
    def generate_atlas(run: Identifier, atlas_id: AtlasID, workflow=Depends(active_flow)):
        workflow.begin_atlas(run, atlas_id)
        submit(workflow.produce_atlas, run, atlas_id)
        return {"id": run, "atlas": atlas_id}

    @business.post("/api/runs/{run}/assets/{asset}/regenerate", status_code=202)
    def regenerate(run: Identifier, asset: AssetID, body: Regeneration, workflow=Depends(active_flow)):
        workflow.begin_regenerate(run, asset, body.notes, body.atlas)
        submit(workflow.produce, run, asset, body.notes)
        return {"id": run, "asset": asset}

    @business.post("/api/runs/{run}/assets/{asset}/replace")
    def replace(run: Identifier, asset: AssetID, image: UploadFile, workflow=Depends(active_flow)):
        data = image.file.read(IMAGE_LIMIT + 1)
        if len(data) > IMAGE_LIMIT:
            raise HTTPException(413, "图片超过 16 MB。")
        try:
            workflow.replace(run, asset, data)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return public(run)

    @business.get("/api/runs/{run}/assets/{asset}/reference")
    def asset_reference(run: Identifier, asset: AssetID):
        state = workflow.get(run)
        plan = state.get("plan") or {"assets": []}
        target = next((item for item in plan["assets"] if item["id"] == asset), None)
        if target is None:
            raise HTTPException(404, "该资产没有参考区域。")
        x, y, width, height = target["sourceRegion"]
        output = BytesIO()
        with Image.open(workflow.artifact(run, "source.png")) as source:
            crop = source.crop((x, y, x + width, y + height))
            crop.thumbnail((480, 480), Image.Resampling.LANCZOS)
            crop.save(output, "PNG")
        return Response(output.getvalue(), media_type="image/png")

    @business.get("/api/runs/{run}/assets/{asset}.png")
    def asset_png(run: Identifier, asset: AssetID, download: bool = False, marked: bool = False,
                  asset_version: Annotated[int | None, Query(gt=0)] = None,
                  candidate: Annotated[str | None, Query(pattern=r"^[0-9a-f]{32}$")] = None,
                  source: Annotated[str | None, Query(pattern=r"^atlas$")] = None):
        state = workflow.get(run)
        if candidate:
            item = state.get("reviewCandidates", {}).get(asset)
            if not item or item["id"] != candidate:
                raise HTTPException(404, "该候选图已更新或不可用。")
            path = workflow.artifact(run, item["file"])
        elif source == "atlas":
            art = (state.get("assets") or {}).get(asset, {}).get("atlasArt") or {}
            if not art.get("file"):
                raise HTTPException(404, "这件没有单独保存的图集裁图。")
            item = {"similarity": art.get("similarity")}
            path = workflow.artifact(run, art["file"])
        else:
            item = current_asset(state, asset, asset_version)
            path = workflow.artifact(run, item["master"])
        headers = {"Cache-Control": "no-cache"}
        if marked:
            if download:
                prefix = "test-fixture-" if state["fixture"] else ""
                headers["Content-Disposition"] = f'attachment; filename="{prefix}{asset}-similarity.png"'
            return Response(marked_similarity_preview(path, item.get("similarity")),
                            media_type="image/png", headers=headers)
        return FileResponse(path, media_type="image/png", filename=f"{asset}.png" if download else None,
                            headers=headers)

    @business.get("/api/runs/{run}/preview")
    def preview(run: Identifier, revision: Revision | None = None,
                hide: Annotated[list[AssetID], Query(max_length=SCREEN_LAYER_LIMIT)] = (),
                mask: Annotated[str, Query(pattern=r"^[0-9a-f]*$", max_length=SCREEN_LAYER_LIMIT // 4)] = ""):
        state = workflow.get(run)
        if revision is not None and revision > state["revision"]:
            raise FileNotFoundError(str(revision))
        if not state["revision"]:
            raise Conflict("重组图尚未生成。")
        revision = revision or state["revision"]
        if not hide and not mask:
            path = workflow.preview_artifact(run, revision)
            return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})
        folder = workflow.revision_directory(run, revision)
        manifest = read_json(folder / "manifest.json")
        hidden = set(hide)
        for index, layer in enumerate(state["plan"]["layers"][:len(mask) * 4]):
            if int(mask[index // 4], 16) & (1 << (index % 4)):
                hidden.add(layer["instanceId"])
        for layer in manifest["layers"]:
            if layer["instanceId"] in hidden:
                layer["hidden"] = True
        with TemporaryDirectory() as work:
            output = Path(work) / "preview.png"
            ui_pack.draw_preview(manifest, {item["id"]: item for item in manifest["assets"]}, folder, output, FONT)
            return Response(output.read_bytes(), media_type="image/png", headers={"Cache-Control": "no-cache"})

    def version_summary(state, revision):
        detail = (state.get("versionHistory") or {}).get(str(revision), {})
        review = state.get("screenReview") or {}
        reviewed_at = detail.get("reviewedAt")
        if review.get("revision") == revision and review.get("status") == "approved":
            reviewed_at = review.get("time")
        return {"revision": revision, "publishedAt": detail.get("publishedAt"), "reviewedAt": reviewed_at,
                "assets": detail.get("assets", state["completed"] if revision == state["revision"] else None)}

    def require_revision(run, revision):
        state = workflow.get(run)
        if revision > state["revision"]:
            raise FileNotFoundError(str(revision))
        return state

    @business.get("/api/runs/{run}/versions")
    def run_versions(run: Identifier):
        state = workflow.get(run)
        return [version_summary(state, revision) for revision in range(state["revision"], 0, -1)]

    @business.get("/api/runs/{run}/versions/{revision}/preview")
    def version_preview(run: Identifier, revision: Revision):
        require_revision(run, revision)
        path = workflow.preview_artifact(run, revision)
        return FileResponse(path, media_type="image/png")

    def export_version(state, revision, format, reviewed):
        run = state["id"]
        path = workflow.export(run, format, revision=revision)
        label = "test-fixture" if state["fixture"] else "game-ui"
        if state.get("scope") == "screen":
            label += "-reviewed" if reviewed else "-draft"
        filename = "manifest.json" if format == "manifest" else f"{format}.zip"
        return FileResponse(path, filename=f"{label}-{run[:8]}-r{revision}-{filename}")

    @business.get("/api/runs/{run}/versions/{revision}/export")
    def version_export(run: Identifier, revision: Revision, format: ExportFormat = "standard"):
        state = require_revision(run, revision)
        return export_version(state, revision, format, bool(version_summary(state, revision)["reviewedAt"]))

    @business.get("/api/runs/{run}/export")
    def export(run: Identifier, format: ExportFormat = "standard",
               reviewed: Annotated[int | None, Query(gt=0)] = None):
        state = workflow.get(run)
        receipt = state.get("screenReview") or {}
        if reviewed and (state["status"] != "completed" or receipt.get("status") != "approved"
                         or receipt.get("revision") != reviewed or state["revision"] != reviewed):
            raise Conflict("所选版本尚未通过整屏复核，请刷新后重试。")
        return export_version(state, state["revision"], format, bool(reviewed))

    if database_url:
        @business.get("/api/account/billing")
        def my_billing(user=Depends(access), before: int | None = Query(default=None, gt=0, le=9223372036854775807)):
            return account_report(workflow, owner=user["id"], before=before)

    if database_url:
        app.include_router(integration_router(workflow, active_flow))
    if not headless:
        app.include_router(business)

    dist = ROOT / "frontend" / "dist"
    if not headless and (dist / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="frontend-assets")

        @app.get("/{client_path:path}", include_in_schema=False)
        def frontend(client_path: str):
            if client_path == "api" or client_path.startswith(("api/", "integration/")):
                raise HTTPException(404, "未找到接口。")
            return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def configured_app():
    dsn = os.environ.get("GAMEUI_DATABASE_URL")
    default_root = ROOT / ("storage-m2" if dsn else "storage")
    return create_app(Path(os.environ.get("GAMEUI_DATA_DIR", default_root)), ArkProvider.from_env(), database_url=dsn,
                      headless=os.environ.get("GAMEUI_HEADLESS") == "1")


app = configured_app()
