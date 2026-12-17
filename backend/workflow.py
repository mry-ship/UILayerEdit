from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import shutil
from threading import RLock
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image
from pydantic import ValidationError

from .atlas import crop_box, find_sheet, mix_plan
from .contract import (
    PlanProblem, SKILL, plan_response_shape, prepare_model_plan, validate_delivery_plan,
    asset_delivery_scope, asset_reference_region, prompt_for_asset, prompt_for_atlas, prompt_for_plan, review_image, snapshot_digest, ui_pack, verify_candidate,
)
from .delivery_layout import LAYOUT_PROFILE, apply_delivery_layout, measured_visible_bounds, uses_measured_box
from .plan_edits import MergeAssets, merge_assets, split_asset
from .providers import (
    MIN_VISUAL_SIMILARITY, OutcomeUnknown, ProviderError, VisionJsonError, VisionOutputLimit, VisualReview,
    provider_image_progress, provider_metrics, provider_progress, provider_request_id,
)

BUSY = {"analyzing", "producing", "reviewing", "regenerating"}
FONT = os.environ.get("GAMEUI_PREVIEW_FONT") or next(
    (str(path) for path in (Path("C:/Windows/Fonts/msyh.ttc"),
                           Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")) if path.is_file()), None)


def unity_export_tools(include_guides=True):
    root = SKILL / "assets" / "unity"
    for path in sorted((root / "Editor").rglob("*")):
        if path.is_file() and path.suffix in {".cs", ".asmdef"}:
            yield path, "Unity/Assets/" + path.relative_to(root).as_posix()
    for name in ("NotoSerifSC-Regular.otf", "OFL-NotoSerifSC.txt"):
        yield root / "Fonts" / name, "Unity/Assets/LayeredUgui/Fonts/" + name
    if include_guides:
        yield SKILL / "references" / "unity.md", "Unity/导入说明.md"
        yield SKILL / "references" / "ugui-hierarchy-standard.md", "Unity/ugui-hierarchy-standard.md"


def export_zip_name(kind, rules=None):
    if kind != "unity":
        return f"{kind}.zip"
    signature = hashlib.sha256()
    signature.update(LAYOUT_PROFILE.encode("ascii"))
    if rules:
        signature.update(json.dumps(rules, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for path, name in unity_export_tools():
        signature.update(name.encode("utf-8"))
        signature.update(b"\0")
        signature.update(hashlib.sha256(path.read_bytes()).digest())
    return f"unity-{signature.hexdigest()[:16]}.zip"


class Conflict(Exception):
    pass


class QuotaUnavailable(Conflict):
    message = "账号可用额度不足，请在个人中心查看额度或联系管理员。"

    def __init__(self):
        super().__init__(self.message)


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def read_json(path):
    return json.loads(path.read_text("utf-8"))


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class Workflow:
    def __init__(self, root, provider, *, recover=True):
        self.root = root
        self.provider = provider
        self.lock = RLock()
        for name in ("projects", "runs"):
            (root / name).mkdir(parents=True, exist_ok=True)
        if recover:
            self.recover_interrupted()

    def recover_interrupted(self):
        for file in (self.root / "runs").glob("*/state.json"):
            state = read_json(file)
            if state["status"] in BUSY:
                pending = any(item["state"] == "submitted" for item in state["attempts"])
                for item in state["attempts"]:
                    if item["state"] == "submitted":
                        item["state"] = "uncertain"
                self.put(state, "uncertain" if pending else "interrupted",
                         "本地服务中断。原图与可用资源已保留；待核实请求不会自动重发。")

    def guard(self, run):
        return self.lock

    def runs_for_project(self, project):
        return [row for file in (self.root / "runs").glob("*/state.json")
                if (row := read_json(file))["project"] == project]

    def project(self, key):
        return read_json(self.root / "projects" / f"{key}.json")

    def projects(self):
        return [read_json(path) for path in sorted((self.root / "projects").glob("*.json"))]

    def recent_projects(self):
        newest = {}
        for file in (self.root / "runs").glob("*/state.json"):
            state = read_json(file)
            events = state.get("events") or []
            time = events[-1]["time"] if events else ""
            candidate = (time, state["id"])
            if candidate > newest.get(state["project"], ("", "")):
                newest[state["project"]] = candidate
        rows = sorted(self.projects(), key=lambda project: (project["name"].casefold(), project["id"]))
        rows.sort(key=lambda project: newest.get(project["id"], ("", "")), reverse=True)
        return [{**project, "sourceRun": newest[project["id"]][1] if project["id"] in newest else None}
                for project in rows[:3]]

    def create_project(self, name):
        entry = {"id": uuid4().hex, "name": name}
        write_json(self.root / "projects" / f"{entry['id']}.json", entry)
        return entry

    def directory(self, run):
        return self.root / "runs" / run

    def new_directory(self, run):
        return self.directory(run)

    def artifact(self, run, relative):
        return self.directory(run) / relative

    def revision_directory(self, run, revision):
        return self.directory(run) / "revisions" / str(revision)

    def preview_artifact(self, run, revision):
        return self.artifact(run, f"revisions/{revision}/preview.png")

    def get(self, run):
        with self.guard(run):
            return read_json(self.directory(run) / "state.json")

    @staticmethod
    def append_event(state, message):
        state["events"].append({"id": len(state["events"]) + 1, "status": state["status"], "message": message,
                                "time": datetime.now(timezone.utc).isoformat()})

    def update_summary(self, state, status=None, message=None):
        if status:
            state["status"] = status
        if message:
            self.append_event(state, message)
        state["completed"] = len(state["assets"])
        state["planned"] = len(state["plan"]["assets"]) if state.get("plan") else 0
        state["estimated"] = state["planned"] * (self.provider.image_cost + self.provider.review_cost) if self.provider else None

    def put(self, state, status=None, message=None):
        self.update_summary(state, status, message)
        write_json(self.directory(state["id"]) / "state.json", state)

    def create(self, project, name, notes, mode, budget, raw, size, *, screen=None):
        run = uuid4().hex
        directory = self.new_directory(run)
        directory.mkdir()
        (directory / "source.png").write_bytes(raw)
        state = {"id": run, "project": project, "screenId": screen or run, "name": name, "size": size, "mode": mode, "notes": notes,
                 "reserved": 0, "attempts": [], "assets": {}, "failures": {},
                 "plan": None, "assetPhases": {}, "revision": 0, "fixture": bool(self.provider and self.provider.fixture),
                 "cancel": False, "scope": "screen", "events": []}
        self.save_new(state, directory / "source.png")
        return run

    def save_new(self, state, source):
        with self.guard(state["id"]):
            self.put(state, "analyzing" if self.provider else "unavailable",
                     "等待分析界面。" if self.provider else "源图已保存，真实模型服务尚未配置。")

    def can_finish_review(self, state, asset):
        return False

    def paid(self, run, kind, cap, callback, *args, asset=None, notice=None):
        with self.guard(run):
            state = self.get(run)
            finishing_review = kind == "review" and self.can_finish_review(state, asset)
            if state["cancel"] or (state["status"] == "uncertain" and not finishing_review):
                raise Conflict("已停止新请求。")
            if state["status"] == "quota_paused" and not finishing_review:
                raise QuotaUnavailable()
            request = uuid4().hex
            self.reserve_attempt(state, {"id": request, "kind": kind, "asset": asset, "state": "submitted", "maxFen": cap}, notice)
        token = provider_request_id.set(None)
        progress = provider_progress.set((lambda: self.receive_analysis(run, request)) if kind == "analysis" else None)
        image_progress = provider_image_progress.set(
            (lambda: self.record_asset_progress(run, asset, "downloading", "模型已返回素材链接，正在下载 PNG。"))
            if kind == "generation" and asset else None
        )
        metrics = provider_metrics.set({"started": perf_counter()} if kind == "analysis" else None)
        try:
            try:
                result = callback(*args)
            except OutcomeUnknown as error:
                self.finish_attempt(run, request, "uncertain", detail=str(error))
                raise
            except (ProviderError, ValueError):
                self.finish_attempt(run, request, "failed")
                raise
            except Exception as error:
                self.finish_attempt(run, request, "uncertain")
                raise OutcomeUnknown("模型调用异常，结果待核实。") from error
            self.finish_attempt(run, request, "returned", result)
            return result
        finally:
            provider_metrics.reset(metrics)
            provider_image_progress.reset(image_progress)
            provider_progress.reset(progress)
            provider_request_id.reset(token)

    def receive_analysis(self, run, request):
        with self.guard(run):
            state = self.get(run)
            attempt = state["attempts"][-1]
            metrics = provider_metrics.get()
            if metrics is not None:
                metrics["firstBodyMs"] = round((perf_counter() - metrics["started"]) * 1000)
            if (state["status"] == "analyzing" and not state["cancel"] and
                    attempt["id"] == request and attempt["state"] == "submitted"):
                state["analysisPhase"] = "receiving"
                self.put(state, message="已收到模型正文，正在接收完整的资产计划。")

    def asset_progress(self, state, asset, stage, message):
        plan = state.get("plan")
        if not asset or not plan or state["cancel"]:
            return
        entry = next((item for item in plan["assets"] if item["id"] == asset), None)
        if entry:
            state.setdefault("assetPhases", {})[asset] = stage
            state.setdefault("assetPhaseStarted", {})[asset] = datetime.now(timezone.utc).isoformat()
            self.append_event(state, f"{entry['label']} · {message}")

    def note(self, run, message):
        with self.guard(run):
            state = self.get(run)
            if state["cancel"]:
                return
            self.append_event(state, message)
            self.put(state)

    def record_asset_progress(self, run, asset, stage, message):
        with self.guard(run):
            state = self.get(run)
            if state["cancel"]:
                return
            self.asset_progress(state, asset, stage, message)
            self.put(state)

    def reserve_attempt(self, state, attempt, notice=None):
        state["reserved"] += attempt["maxFen"]
        state["attempts"].append(attempt)
        kind = attempt["kind"]
        if kind == "analysis":
            state["analysisPhase"] = "requesting"
            self.append_event(state, "已发起截图分析，等待模型输出。")
        elif kind == "generation" and notice:
            self.append_event(state, notice)
        elif kind == "generation":
            self.asset_progress(state, attempt["asset"], "generating", "正在独立生图。")
        elif kind == "review":
            self.asset_progress(state, attempt["asset"], "reviewing", "正在视觉审核候选图。")
        self.put(state)

    def finish_attempt(self, run, request, status, result=None, *, detail=None):
        with self.guard(run):
            state = self.get(run)
            attempt = next(row for row in state["attempts"] if row["id"] == request)
            attempt["state"] = status
            if detail:
                attempt["detail"] = detail
                if "超时" in detail:
                    attempt["timeout"] = True
            if hasattr(result, "reference"):
                attempt.update(outputRef=result.reference, requestId=result.request_id, usage=result.usage)
            if provider_request_id.get():
                attempt["requestId"] = provider_request_id.get()
            if attempt["kind"] == "analysis" and (metrics := provider_metrics.get()) is not None:
                attempt["response"] = {key: value for key, value in metrics.items() if key != "started"}
                attempt["response"]["elapsedMs"] = round((perf_counter() - metrics["started"]) * 1000)
                if result is not None:
                    attempt["response"]["shape"] = plan_response_shape(result)
            if attempt["kind"] == "review" and isinstance(result, VisualReview):
                attempt["visualReview"] = {"similarity": result.similarity, "reason": result.reason}
            if status == "returned" and not state["cancel"]:
                if attempt["kind"] == "analysis":
                    state["analysisPhase"] = "validating"
                    if attempt.get("response", {}).get("jsonRepairs"):
                        self.append_event(state, "已整理模型返回的清单格式。")
                    self.append_event(state, "模型已返回分析结果，正在校验资产计划。")
                elif attempt["kind"] == "generation":
                    self.asset_progress(state, attempt["asset"], "checking", "候选图已返回，正在检查 PNG。")
                elif attempt["kind"] == "review" and isinstance(result, VisualReview) and result.approved:
                    self.asset_progress(state, attempt["asset"], "publishing",
                                        f"已通过视觉审核（相似度 {result.similarity}%），正在准备发布。")
            self.save_attempt_result(state, attempt)

    def save_attempt_result(self, state, attempt):
        self.put(state)

    def analyze(self, run):
        state = self.get(run)
        try:
            screen = state.get("scope") == "screen"
            analyze = getattr(self.provider, "analyze_screen", self.provider.analyze) if screen else self.provider.analyze
            normalized = getattr(self.provider, "uses_normalized_grounding", False)
            prompt = prompt_for_plan(state["size"], state["notes"], state.get("skillRules", {}).get("splitting"),
                                     screen=screen, normalized=normalized)
            result = self.paid(run, "analysis", self.provider.analysis_cost, analyze,
                               self.artifact(run, "source.png"), prompt)
            result, repairs, warnings = prepare_model_plan(result)
            plan = validate_delivery_plan(result, state["size"], screen=screen, normalized=normalized)
        except (ProviderError, ValueError, Conflict) as error:
            with self.guard(run):
                state = self.get(run)
                if isinstance(error, OutcomeUnknown):
                    self.put(state, "uncertain", f"分析未取得可用结果。{error}")
                else:
                    issue = self.analysis_issue(error)
                    state["analysisIssue"] = issue
                    attempt = next((row for row in reversed(state["attempts"]) if row["kind"] == "analysis"), {})
                    logging.warning("Plan rejected run=%s request=%s code=%s field=%s response=%s",
                                    run, attempt.get("requestId"), issue["code"], issue.get("field"), attempt.get("response"))
                    self.put(state, "cancelled" if state["cancel"] else "failed", issue["message"])
            return
        with self.guard(run):
            state = self.get(run)
            state["plan"] = plan.model_dump(mode="json", exclude_none=True)
            if repairs:
                state["analysisRepairs"] = repairs
                if count := repairs.get("nonImageOptionLayers"):
                    self.append_event(state, f"已整理 {count} 条文字或绘制图层的多余图片参数。")
                if count := repairs.get("compactAssetRows"):
                    self.append_event(state, f"已整理 {count} 项资产的精简格式。")
            if warnings:
                state["analysisWarnings"] = warnings
            review_note = f"有 {len(warnings)} 处计划内容需核对后确认生产。" if warnings else "请核对后确认生产。"
            self.put(state, "cancelled" if state["cancel"] else "awaiting_confirmation",
                     f"已生成资产计划：{len(plan.assets)} 项资产、{len(plan.layers)} 条图层。{review_note}")
            if state["mode"] == "quick" and not state["cancel"] and not warnings:
                self.put(state, "producing", "一键智能拆分已进入生产。")
            else:
                return
        self.start_auto_production(run)

    @staticmethod
    def analysis_issue(error):
        if isinstance(error, VisionJsonError):
            return {"code": "analysis_json_invalid",
                    "message": "模型返回的识别清单无法完整读取。原图已保留，可使用原图重新分析。"}
        if isinstance(error, VisionOutputLimit):
            return {"code": "analysis_output_limit",
                    "message": "截图分析清单被模型长度上限截断。原图已保留，可使用原图重新分析。"}
        if isinstance(error, PlanProblem):
            return {"code": error.code, "message": str(error)}
        if isinstance(error, ValidationError):
            invalid = error.errors(include_input=False, include_context=False, include_url=False)[0]
            field = ".".join(str(part) for part in invalid["loc"]) or "plan"
            code = invalid["type"]
            if field in {"assets", "layers"} and code == "missing":
                message = "模型已响应，但未返回完整的资产和图层清单。原图已保留，可以使用原图重新分析。"
            elif code in {"duplicate_asset_id", "unknown_asset_reference", "unused_assets", "duplicate_instance_id",
                          "invalid_asset_category", "invalid_slice_insets", "invalid_layer_type", "incomplete_text",
                          "incomplete_meter_fill"}:
                message = invalid["msg"]
            else:
                message = f"资产计划字段 {field[:80]} 无效（{code}）。原图已保留。"
            return {"code": code, "field": field[:80], "message": message}
        return {"code": "analysis_failed", "message": str(error)}

    @staticmethod
    def checked_plan(state, data):
        try:
            return validate_delivery_plan(data, state["size"], screen=state.get("scope") == "screen")
        except ValueError as error:
            raise Conflict(Workflow.analysis_issue(error)["message"]) from None

    def start_auto_production(self, run):
        self.produce(run)

    def edit_plan(self, run, edit):
        with self.guard(run):
            state = self.get(run)
            if state["status"] != "awaiting_confirmation":
                raise Conflict("计划已离开待确认状态。")
            version = state.get("planVersion", 0)
            if edit.version != version:
                raise Conflict("计划已更新，请刷新后再编辑。")
            try:
                update = merge_assets if isinstance(edit, MergeAssets) else split_asset
                changed = update(state["plan"], edit)
                plan = self.checked_plan(state, changed)
            except ValueError as error:
                raise Conflict(str(error)) from None
            state["plan"] = plan.model_dump(mode="json", exclude_none=True)
            state["planVersion"] = version + 1
            action = "合并" if isinstance(edit, MergeAssets) else "拆分"
            self.put(state, message=f"已保存资产{action}，计划版本 {state['planVersion']}。")

    def approve(self, run, budget=None, excluded=(), plan_version=None, *, excluded_layers=()):
        with self.guard(run):
            state = self.get(run)
            if state["status"] != "awaiting_confirmation":
                raise Conflict("任务当前无法确认计划。")
            if (0 if plan_version is None else plan_version) != state.get("planVersion", 0):
                raise Conflict("计划已更新，请刷新并核对后再确认。")
            plan = state["plan"]
            planned_ids = {asset["id"] for asset in plan["assets"]}
            if not set(excluded) <= planned_ids:
                raise Conflict("排除项不在计划中。")
            review_ids = {layer_id for warning in state.get("analysisWarnings", ())
                          for layer_id in warning.get("reviewLayers", ())}
            excluded_layer_ids = set(excluded_layers)
            if not excluded_layer_ids <= {layer["instanceId"] for layer in plan["layers"]
                                          if not layer.get("asset") and layer["instanceId"] in review_ids}:
                raise Conflict("只能排除分析时拆出的待核对补充图层。")
            kept = [asset for asset in plan["assets"] if asset["id"] not in excluded]
            if not kept:
                raise Conflict("请至少保留一项资产。")
            if excluded:
                state["deliveryScopes"] = {asset["id"]: asset_delivery_scope(asset, plan) for asset in kept}
            remaining = {**plan, "assets": kept,
                         "layers": [layer for layer in plan["layers"] if layer.get("asset") not in excluded
                                    and layer["instanceId"] not in excluded_layer_ids]}
            state["plan"] = self.checked_plan(state, remaining).model_dump(mode="json", exclude_none=True)
            self.put(state, "producing", "已确认资产计划，开始生产。")

    def begin_atlas(self, run, atlas_id):
        with self.guard(run):
            state = self.get(run)
            allowed = state["status"] in {"completed", "partial", "failed", "cancelled"} or self._generation_retry(state)
            if not allowed or not state.get("plan") or not self.provider:
                raise Conflict("当前状态不允许生成图集。")
            sheet = find_sheet(state["plan"], atlas_id)
            if sheet is None:
                raise FileNotFoundError(atlas_id)
            busy = {row.get("asset") for row in state["attempts"] if row["state"] == "submitted"}
            if busy.intersection(cell["id"] for cell in sheet["cells"]):
                raise Conflict("图集里仍有进行中的调用，不能重复发送。")
            state.pop("redo", None)
            state["mix"] = {"sheets": [atlas_id], "singles": []}
            state["cancel"] = False
            self.put(state, "regenerating", f"正在一次生成 {sheet['canvas']} 图集，共 {len(sheet['cells'])} 张，返回后再拆开。")

    def begin_mix(self, run):
        with self.guard(run):
            state = self.get(run)
            allowed = state["status"] in {"completed", "partial", "failed", "cancelled"} or self._generation_retry(state)
            if not allowed or not state.get("plan") or not self.provider:
                raise Conflict("当前状态不允许按图集混合生成。")
            retrying = state["status"] == "uncertain"
            sheets, singles = self._mix_batch(state)
            if not sheets and not singles:
                raise Conflict("没有可生成的图，或这些图仍有进行中的调用。")
            if retrying:
                for key, message in list(state.get("failures", {}).items()):
                    if message in {"供应商请求结果待核实", "图集请求超时"}:
                        state["failures"].pop(key, None)
            state.pop("redo", None)
            state["mix"] = {"sheets": [sheet["id"] for sheet in sheets], "singles": [item["id"] for item in singles]}
            state["cancel"] = False
            verb = "正在重试图集混合生成" if retrying else "正在按图集混合生成"
            self.put(state, "regenerating", f"{verb} {len(sheets)} 张图集、{len(singles)} 张单图。每张图集一次生图，返回后再拆开。")

    def _generation_retry(self, state):
        if state["status"] != "uncertain" or not state.get("plan"):
            return False
        if any(row["state"] == "submitted" for row in state["attempts"]):
            return False
        return any(row["kind"] == "generation" and row["state"] == "uncertain" for row in state["attempts"])

    def _mix_batch(self, state):
        layout = mix_plan(state["plan"])
        busy = {row.get("asset") for row in state["attempts"] if row["state"] == "submitted"}
        sheets = [sheet for sheet in layout["sheets"] if not busy.intersection(cell["id"] for cell in sheet["cells"])]
        singles = [item for item in layout["singles"] if item["id"] not in busy]
        return sheets, singles

    def produce_mix(self, run):
        sheets, singles = self._mix_batch(self.get(run))
        touched = []
        for sheet in sheets:
            current = self.get(run)
            if current["cancel"] or current["status"] == "uncertain":
                break
            touched.extend(cell["id"] for cell in sheet["cells"])
            if self.produce_atlas(run, sheet["id"], finish=False) == "stop":
                return
        by_id = {item["id"]: item for item in self.get(run)["plan"]["assets"]}
        for item in singles:
            current = self.get(run)
            if current["cancel"] or current["status"] == "uncertain":
                break
            asset = by_id.get(item["id"])
            if asset is None:
                continue
            touched.append(item["id"])
            try:
                self.make_asset(run, asset, "")
            except OutcomeUnknown:
                with self.guard(run):
                    state = self.get(run)
                    state["failures"][item["id"]] = "供应商请求结果待核实"
                    self.put(state, "uncertain", f"{asset['label']} 请求结果待核实。")
                return
            except (ProviderError, ValueError, Conflict, OSError) as error:
                with self.guard(run):
                    state = self.get(run)
                    state["failures"][item["id"]] = str(error)
                    self.put(state, message=f"{asset['label']} 未通过：{error}")
        self._finish_produce(run, touched)

    def atlas_folder(self, run, atlas_id):
        root = self.directory(run) / "attempt_files"
        if not root.is_dir():
            return None
        found = None
        rank = None
        for folder in root.iterdir():
            marker = folder / "sheet.json"
            if not marker.is_file():
                continue
            try:
                meta = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if meta.get("id") != atlas_id:
                continue
            output = folder / "model.png"
            if not output.is_file():
                output = folder / "generated.png"
            stamp = output.stat().st_mtime if output.is_file() else marker.stat().st_mtime
            score = (1 if output.is_file() else 0, stamp)
            if rank is None or score >= rank:
                found, rank = folder, score
        return found

    def atlas_preview(self, run, atlas_id):
        state = self.get(run)
        sheet = find_sheet(state.get("plan"), atlas_id)
        if sheet is None:
            raise FileNotFoundError(atlas_id)
        folder = self.atlas_folder(run, atlas_id)
        saved = folder / "atlas.png" if folder else None
        if saved and saved.is_file():
            return saved.read_bytes()
        with Image.open(self.artifact(run, "source.png")) as source:
            canvas = Image.new("RGBA", (sheet["canvas"], sheet["canvas"]), (0, 0, 0, 0))
            for cell in sheet["cells"]:
                left, top, width, height = cell["sourceRegion"]
                crop = source.crop((left, top, left + width, top + height)).convert("RGBA")
                if crop.size != (cell["width"], cell["height"]):
                    crop = crop.resize((cell["width"], cell["height"]), Image.Resampling.LANCZOS)
                canvas.paste(crop, (cell["x"], cell["y"]), crop)
            raw = BytesIO()
            canvas.save(raw, "PNG")
            return raw.getvalue()

    def atlas_result(self, run, atlas_id):
        state = self.get(run)
        sheet = find_sheet(state.get("plan"), atlas_id)
        if sheet is None:
            raise FileNotFoundError(atlas_id)
        folder = self.atlas_folder(run, atlas_id)
        if folder:
            for name in ("model.png", "generated.png"):
                path = folder / name
                if path.is_file():
                    return path.read_bytes()
        fill = (255, 255, 255, 255) if sheet["opaque"] else (0, 0, 0, 0)
        canvas = Image.new("RGBA", (sheet["canvas"], sheet["canvas"]), fill)
        directory = self.directory(run)
        for cell in sheet["cells"]:
            path = self._atlas_cell_image(state, directory, cell["id"])
            if path is None:
                continue
            with Image.open(path) as crop:
                image = crop.convert("RGBA")
                if image.size != (cell["width"], cell["height"]):
                    image = image.resize((cell["width"], cell["height"]), Image.Resampling.LANCZOS)
                canvas.paste(image, (cell["x"], cell["y"]), image)
        raw = BytesIO()
        canvas.save(raw, "PNG")
        return raw.getvalue()

    @staticmethod
    def _atlas_file(item):
        art = item.get("atlasArt") or {}
        if art.get("file"):
            return art["file"]
        if item.get("provenance") == "atlas" and item.get("master"):
            return item["master"]
        return None

    @staticmethod
    def _atlas_cell_image(state, directory, key):
        asset = state.get("assets", {}).get(key) or {}
        relative = Workflow._atlas_file(asset)
        if relative:
            path = directory / relative
            if path.is_file():
                return path
        candidate = (state.get("reviewCandidates") or {}).get(key) or {}
        if candidate.get("atlas") and candidate.get("file"):
            path = directory / candidate["file"]
            if path.is_file():
                return path
        return None

    def atlas_screen(self, run):
        state = self.get(run)
        plan = state.get("plan")
        if plan is None:
            raise FileNotFoundError(run)
        width, height = state["size"]
        directory = self.directory(run)
        files = {}
        for key, item in state.get("assets", {}).items():
            relative = self._atlas_file(item)
            if not relative:
                continue
            path = directory / relative
            if path.is_file():
                files[key] = path
        for key, item in (state.get("reviewCandidates") or {}).items():
            if key in files or not item.get("atlas") or not item.get("file"):
                continue
            path = directory / item["file"]
            if path.is_file():
                files[key] = path
        if not state.get("revision") or not files:
            raw = BytesIO()
            Image.new("RGBA", (width, height), (0, 0, 0, 0)).save(raw, "PNG")
            return raw.getvalue()
        folder = self.revision_directory(run, state["revision"])
        manifest = read_json(folder / "manifest.json")
        by_id = {item["id"]: item for item in manifest["assets"]}
        with TemporaryDirectory() as work:
            root = Path(work).resolve()
            for key, path in files.items():
                if key not in by_id:
                    continue
                dest = root / "assets" / f"{key}.png"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
                with Image.open(dest) as image:
                    width, height = image.size
                spec = by_id[key]
                spec["file"] = f"assets/{key}.png"
                spec["size"] = [width, height]
                spec["visibleBounds"] = [0, 0, width, height]
                spec.pop("sliceInsetsPx", None)
                spec.pop("displaySize", None)
            for layer in manifest["layers"]:
                asset = layer.get("asset")
                if not asset or asset not in files or asset not in by_id:
                    layer["hidden"] = True
            output = root / "screen.png"
            ui_pack.draw_preview(manifest, by_id, root, output, FONT)
            return output.read_bytes()

    def produce_atlas(self, run, atlas_id, *, finish=True):
        state = self.get(run)
        sheet = find_sheet(state["plan"], atlas_id)
        if sheet is None:
            return
        count = len(sheet["cells"])
        directory = self.directory(run)
        working = directory / "attempt_files" / uuid4().hex
        working.mkdir(parents=True)
        (working / "sheet.json").write_text(json.dumps({"id": atlas_id}, ensure_ascii=False), encoding="utf-8")
        reference = working / "atlas.png"
        source_path = self.artifact(run, "source.png")
        scale = 1
        side = sheet["canvas"] * scale
        with Image.open(source_path) as source:
            fill = (255, 255, 255, 255) if sheet["opaque"] else (0, 0, 0, 0)
            canvas = Image.new("RGBA", (side, side), fill)
            for cell in sheet["cells"]:
                left, top, width, height = cell["sourceRegion"]
                crop = source.crop((left, top, left + width, top + height)).convert("RGBA")
                crop = crop.resize((cell["width"] * scale, cell["height"] * scale), Image.Resampling.LANCZOS)
                canvas.paste(crop, (cell["x"] * scale, cell["y"] * scale), crop)
            canvas.save(reference)
        prompt = prompt_for_atlas(sheet, state["plan"], state.get("deliveryScopes"), scale)
        notice = (f"正在一次生成整张 {sheet['canvas']} 图集，共 {count} 张。"
                  "每格只重绘框内的原图，不补全框外内容，返回后再拆开。")
        try:
            result = self.paid(run, "generation", self.provider.image_cost, self.provider.generate,
                               reference, prompt, sheet["opaque"], notice=notice)
        except OutcomeUnknown as error:
            with self.guard(run):
                current = self.get(run)
                timed_out = "超时" in str(error)
                for cell in sheet["cells"]:
                    current["failures"][cell["id"]] = "图集请求超时" if timed_out else "供应商请求结果待核实"
                self.put(current, "uncertain", "图集请求超时，可点重试。" if timed_out else "图集请求结果待核实。")
            return "stop"
        except QuotaUnavailable:
            raise
        except (ProviderError, ValueError, Conflict, OSError) as error:
            with self.guard(run):
                current = self.get(run)
                for cell in sheet["cells"]:
                    current["failures"][cell["id"]] = str(error)
                self.put(current, message=f"图集未通过：{error}")
            if finish:
                self._finish_produce(run)
            return "continue"
        (working / "model.png").write_bytes(result.data)
        with Image.open(BytesIO(result.data)) as generated:
            image = generated.convert("RGBA")
            if image.size != (side, side):
                image = image.resize((side, side), Image.Resampling.LANCZOS)
            image.save(working / "generated.png")
            plates = [image.crop(crop_box(image, cell, scale, sheet["opaque"])).copy()
                      for cell in sheet["cells"]]
        self.note(run, f"图集已返回，正在拆成 {count} 张。")
        by_id = {item["id"]: item for item in state["plan"]["assets"]}
        pairs = list(zip(sheet["cells"], plates))
        finished = True
        for index, (cell, crop) in enumerate(pairs):
            if self.get(run)["cancel"]:
                finished = False
                break
            try:
                asset, cell_ref, cell_path, scope, size, generation = self._atlas_cell_files(
                    run, state, by_id, cell, crop, source_path, prompt, result, working, scale)
                self.review_and_publish(run, asset, cell_ref, cell_path, scope, size, generation, True)
            except OutcomeUnknown as error:
                self._record_atlas_cell_failure(run, cell, error, uncertain=True)
            except QuotaUnavailable:
                self._defer_atlas_remainder(
                    run, state, by_id, source_path, prompt, result, working, scale,
                    asset, cell_ref, cell_path, scope, size, generation, pairs[index + 1:])
                raise
            except (ProviderError, ValueError, Conflict, OSError) as error:
                self._record_atlas_cell_failure(run, cell, error)
        if finished:
            mark_sheet = getattr(self, "mark_sheet_applied", None)
            if mark_sheet:
                mark_sheet()
        if finish:
            self._finish_produce(run, [cell["id"] for cell in sheet["cells"]])
        return "continue"

    def _atlas_cell_files(self, run, state, by_id, cell, crop, source_path, prompt, result, working, scale):
        asset = {**by_id[cell["id"]], "sourceRegion": cell["sourceRegion"]}
        raw = BytesIO()
        crop.save(raw, "PNG")
        data = raw.getvalue()
        size = verify_candidate(data, asset["opaque"])
        cell_path = working / f"{cell['id']}.png"
        cell_ref = working / f"{cell['id']}-reference.png"
        cell_path.write_bytes(data)
        with Image.open(source_path) as source:
            left, top, width, height = cell["sourceRegion"]
            origin = source.crop((left, top, left + width, top + height))
            if min(origin.size) < 128 and max(origin.size) < 2048:
                zoom = min(128 / min(origin.size), 2048 / max(origin.size), 6)
                origin = origin.resize(tuple(round(value * zoom) for value in origin.size), Image.Resampling.LANCZOS)
            origin.save(cell_ref)
        if digest(data) == snapshot_digest(source_path):
            raise ValueError("参考图不能作为正式资产。")
        generation = {"provider": self.provider.name, "model": self.provider.image_model,
                      "outputRef": result.reference, "outputSha256": digest(data), "prompt": prompt,
                      "atlas": True}
        if result.request_id:
            generation["jobId"] = result.request_id
        scope = self.get(run).get("deliveryScopes", {}).get(cell["id"]) or asset_delivery_scope(asset, state["plan"])
        return asset, cell_ref, cell_path, scope, size, generation

    def _defer_atlas_remainder(self, run, state, by_id, source_path, prompt, result, working, scale,
                               asset, cell_ref, cell_path, scope, size, generation, rest):
        """Save every crop that still needs review. The cell that hit the quota is included."""
        self.defer_review(run, asset, cell_ref, cell_path, scope, size, generation)
        for cell, crop in rest:
            try:
                later, later_ref, later_path, later_scope, later_size, later_generation = self._atlas_cell_files(
                    run, state, by_id, cell, crop, source_path, prompt, result, working, scale)
                self.defer_review(run, later, later_ref, later_path, later_scope, later_size, later_generation)
            except QuotaUnavailable:
                raise
            except (ProviderError, ValueError, Conflict, OSError) as error:
                self._record_atlas_cell_failure(run, cell, error)

    def _record_atlas_cell_failure(self, run, cell, error, *, uncertain=False):
        with self.guard(run):
            current = self.get(run)
            current["failures"][cell["id"]] = "供应商请求结果待核实" if uncertain else str(error)
            message = (f"{cell['label']} 请求结果待核实，其余格子继续拆分。" if uncertain
                       else f"{cell['label']} 未通过：{error}")
            self.put(current, message=message)

    def _finish_produce(self, run, failed_keys=()):
        with self.guard(run):
            state = self.get(run)
            unfinished = len(state["assets"]) < state["planned"] or any(key in state["failures"] for key in failed_keys)
            pending = any(row["state"] == "uncertain" for row in state["attempts"])
            if state["cancel"]:
                status = "cancelled"
            elif pending:
                status = "uncertain"
            elif not state["assets"]:
                status = "failed"
            elif unfinished:
                status = "partial"
            else:
                status = "completed"
            self.put(state, status, {"cancelled": "已停止新生产请求。", "uncertain": "供应商请求结果待核实。",
                                     "failed": "没有可导出的合格资产。",
                                     "partial": "部分资产可导出，资源包附有缺件清单。",
                                     "completed": "整屏计划的资产已交付。" if state.get("scope") == "screen" else "当前子区计划的资产已交付。"}[status])

    def begin_regenerate(self, run, key, notes="", atlas=False):
        with self.guard(run):
            state = self.get(run)
            if state["status"] not in {"completed", "partial", "failed", "uncertain"} or not state.get("plan") or not self.provider:
                raise Conflict("当前状态不允许发起重做。")
            if key not in {asset["id"] for asset in state["plan"]["assets"]}:
                raise FileNotFoundError(key)
            if any(row.get("asset") == key and row["state"] in {"submitted", "uncertain"} for row in state["attempts"]):
                raise Conflict("该资产仍有待核实调用，不能重复发送。")
            state["failures"].pop(key, None)
            state.pop("mix", None)
            state["plan"] = self.checked_plan(state, state["plan"]).model_dump(mode="json", exclude_none=True)
            label = next(item["label"] for item in state["plan"]["assets"] if item["id"] == key)
            state["redo"] = {"asset": key, "notes": notes, "atlas": bool(atlas)}
            state.setdefault("assetPhases", {}).pop(key, None)
            message = (f"正在重做图集·{label}，单独生成的版本保留。" if atlas
                       else f"正在重做 {key}，保留已有版本。")
            self.put(state, "regenerating", message)

    def produce(self, run, only=None, notes=""):
        state = self.get(run)
        for asset in state["plan"]["assets"]:
            key = asset["id"]
            if only and key != only:
                continue
            if self.get(run)["cancel"]:
                break
            try:
                redo = self.get(run).get("redo") or {}
                self.make_asset(run, asset, notes, atlas=bool(only and redo.get("atlas") and redo.get("asset") == key))
            except OutcomeUnknown:
                with self.guard(run):
                    state = self.get(run)
                    state["failures"][key] = "供应商请求结果待核实"
                    self.put(state, "uncertain", f"{asset['label']} 请求结果待核实。")
                return
            except (ProviderError, ValueError, Conflict, OSError) as error:
                with self.guard(run):
                    state = self.get(run)
                    state["failures"][key] = str(error)
                    self.put(state, message=f"{asset['label']} 未通过：{error}")
        with self.guard(run):
            state = self.get(run)
            pending = any(row["state"] == "uncertain" for row in state["attempts"])
            status = ("cancelled" if state["cancel"] else "uncertain" if pending else
                      "failed" if not state["assets"] else
                      "partial" if len(state["assets"]) < state["planned"] else "completed")
            self.put(state, status, {"cancelled": "已停止新生产请求。", "uncertain": "单图已重做。图集请求仍待核实。",
                                     "failed": "没有可导出的合格资产。",
                                     "partial": "部分资产可导出，资源包附有缺件清单。",
                                     "completed": "整屏计划的资产已交付。" if state.get("scope") == "screen" else "当前子区计划的资产已交付。"}[status])

    def make_asset(self, run, asset, notes, atlas=False):
        key = asset["id"]
        self.record_asset_progress(run, key, "preparing", "正在准备参考图。")
        directory = self.directory(run)
        state = self.get(run)
        candidate_id = uuid4().hex
        working = directory / "attempt_files" / candidate_id
        working.mkdir(parents=True)
        reference = working / "reference.png"
        box = asset_reference_region(asset, state["plan"])
        asset = {**asset, "sourceRegion": box}
        source = self.artifact(run, "source.png")
        with Image.open(source) as image:
            crop = image.crop((box[0], box[1], box[0] + box[2], box[1] + box[3]))
            if min(crop.size) < 128 and max(crop.size) < 2048:
                scale = min(128 / min(crop.size), 2048 / max(crop.size), 6)
                crop = crop.resize(tuple(round(value * scale) for value in crop.size), Image.Resampling.LANCZOS)
            crop.save(reference)
        scope = state.get("deliveryScopes", {}).get(key) or asset_delivery_scope(asset, state["plan"])
        prior = state["failures"].get(key, "") if state["status"] == "regenerating" else ""
        prompt = prompt_for_asset(asset, " ".join((state["notes"], notes)).strip(),
                                  state.get("skillRules", {}).get("generation"), scope=scope, prior_reason=prior)
        notice = f"正在重做图集·{asset['label']}，单独生成的版本保留。" if atlas else None
        result = self.paid(run, "generation", self.provider.image_cost, self.provider.generate,
                           reference, prompt, asset["opaque"], asset=key, notice=notice)
        size = verify_candidate(result.data, asset["opaque"])
        image = working / "master.png"
        image.write_bytes(result.data)
        if image.read_bytes() == reference.read_bytes() or digest(result.data) == snapshot_digest(source):
            raise ValueError("参考图不能作为正式资产。")
        generation = {"provider": self.provider.name, "model": self.provider.image_model,
                      "outputRef": result.reference, "outputSha256": digest(result.data), "prompt": prompt}
        if result.request_id:
            generation["jobId"] = result.request_id
        if atlas:
            generation["atlas"] = True
        self.review_and_publish(run, asset, reference, image, scope, size, generation, atlas)

    def review_and_publish(self, run, asset, reference, image, scope, size, generation, atlas=False):
        try:
            review = self.review_asset(run, asset, reference, image, scope, atlas)
        except QuotaUnavailable:
            self.defer_review(run, asset, reference, image, scope, size, generation)
            raise
        self.activate(run, {**asset, "similarity": review.similarity}, image, size, generation)

    def defer_review(self, run, asset, reference, image, scope, size, generation):
        pass

    def review_asset(self, run, asset, reference, image, scope, atlas=False):
        preview = review_image(image, image.with_name("review.png"))
        try:
            review = self.paid(run, "review", self.provider.review_cost, self.provider.review,
                               reference, preview, scope, asset["opaque"], asset=asset["id"])
        except ProviderError:
            self.keep_candidate(run, asset["id"], image, None, atlas)
            raise
        if not review.approved:
            self.keep_candidate(run, asset["id"], image, review.similarity, atlas)
            reason = f"相似度 {review.similarity}%，低于 {MIN_VISUAL_SIMILARITY}% 通过线。"
            raise ValueError(reason + review.reason)
        return review

    def keep_candidate(self, run, key, image, similarity, atlas=False):
        with self.guard(run):
            state = self.get(run)
            relative = image.relative_to(self.directory(run)).as_posix()
            state.setdefault("reviewCandidates", {})[key] = {
                "id": image.parent.name, "file": relative, "similarity": similarity, "atlas": bool(atlas),
            }
            self.put(state)

    def replace(self, run, key, raw):
        state = self.get(run)
        if state["status"] in BUSY or not state.get("plan"):
            raise Conflict("请等待当前生产结束。")
        asset = next((item for item in state["plan"]["assets"] if item["id"] == key), None)
        if asset is None:
            raise FileNotFoundError(key)
        if digest(raw) == snapshot_digest(self.artifact(run, "source.png")):
            raise ValueError("整张原图不能作为替换素材。")
        shape = verify_candidate(raw, asset["opaque"])
        working = self.directory(run) / "attempt_files" / uuid4().hex
        working.mkdir(parents=True)
        image = working / "uploaded.png"
        image.write_bytes(raw)
        self.activate(run, asset, image, shape, None)

    def activate(self, run, asset, image, shape, generation):
        with self.guard(run):
            state = self.get(run)
            assets = self.updated_assets(state, asset, image, shape, generation)
            revision = state["revision"] + 1
            self.publish(state, assets, revision)
            self.commit_asset(state, assets, asset, revision, generation)

    def updated_assets(self, state, asset, image, shape, generation):
        assets = deepcopy(state["assets"])
        assets[asset["id"]] = self.updated_asset(state, asset, image, shape, generation)
        return assets

    def updated_asset(self, state, asset, image, shape, generation):
        if generation is None and state["status"] in BUSY:
            raise Conflict("请等待当前生产结束。")
        key = asset["id"]
        previous = state["assets"].get(key) or {}
        if generation and generation.get("atlas") and previous.get("master") and previous.get("provenance") != "atlas":
            kept = deepcopy(previous)
            art = previous.get("atlasArt") or {}
            kept["atlasArt"] = {
                "file": image.relative_to(self.directory(state["id"])).as_posix(),
                "size": list(shape),
                "similarity": asset.get("similarity"),
                "version": art.get("version", previous.get("version", 0)) + 1,
            }
            return kept
        result = {**asset, "master": image.relative_to(self.directory(state["id"])).as_posix(),
                  "size": shape, "version": state["assets"].get(key, {}).get("version", 0) + 1,
                  "generation": generation, "provenance": "fixture" if state["fixture"] else
                  ("atlas" if generation and generation.get("atlas") else "independent" if generation else "uploaded")}
        if uses_measured_box(state["plan"]["layers"], key):
            bounds = measured_visible_bounds(asset, image)
            if bounds:
                result["visibleBounds"] = bounds
        return result

    def commit_asset(self, state, assets, asset, revision, generation, *, deferred=False):
        key = asset["id"]
        state["assets"] = assets
        state["revision"] = revision
        history = state.setdefault("versionHistory", {})[str(revision)] = {
            "publishedAt": datetime.now(timezone.utc).isoformat(), "assets": len(assets),
        }
        if state.get("progressivePublish"):
            assets[key]["publishedRevision"] = revision
            history.update(asset=assets[key], deferred=deferred)
        state["failures"].pop(key, None)
        state.get("reviewCandidates", {}).pop(key, None)
        state.setdefault("assetPhases", {}).pop(key, None)
        state.setdefault("assetPhaseStarted", {}).pop(key, None)
        status = None
        if generation is None and not state["cancel"] and state["status"] not in {"uncertain", "quota_paused"}:
            status = "completed" if len(assets) == state["planned"] else "partial"
        if generation and generation.get("atlas") and assets[key].get("provenance") != "atlas":
            message = f"图集·{asset['label']} 已另存，单独生成的版本 {assets[key]['version']} 仍保留。"
        else:
            message = f"{asset['label']} · 版本 {assets[key]['version']} 已发布。"
        self.put(state, status, message)

    def publish(self, state, assets, revision):
        directory = self.directory(state["id"])
        revisions = directory / "revisions"
        revisions.mkdir(parents=True, exist_ok=True)
        staging = revisions / (".building-" + uuid4().hex)
        staging.mkdir()
        try:
            self.build_revision(state, assets, revision, staging)
            target = revisions / str(revision)
            if target.exists():
                shutil.rmtree(target)
            staging.replace(target)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    @staticmethod
    def delivery_asset(item, filename, layers):
        row = {key: item[key] for key in ("id", "category", "splitLevel", "opaque", "sourceRegion")}
        row.update(group=item["category"].lower(), file=filename,
                   hiddenContentInferred=item.get("hiddenContentInferred", False))
        if item.get("sliceInsetsPx"):
            row["sliceInsetsPx"] = item["sliceInsetsPx"]
        if item.get("visibleBounds") and uses_measured_box(layers, item["id"]):
            row["visibleBounds"] = item["visibleBounds"]
        if item["generation"]:
            row.update(productionBatch="new", generation=item["generation"])
            if item.get("similarity") is not None:
                row["quality"] = {"status": "approved", "similarity": item["similarity"]}
        else:
            row.update(productionBatch="uploaded", method="用户上传替换")
        return row

    def build_revision(self, state, assets, revision, staging, candidate=None):
        source = staging / "source.png"
        shutil.copyfile(self.artifact(state["id"], "source.png"), source)
        screen = state.get("screenId") or state["id"]
        manifest = {"schemaVersion": 2, "screenId": "screen_" + screen[:12],
                    "source": "source.png", "sourceSize": state["size"], "assets": [],
                    "layers": [dict(layer) for layer in state["plan"]["layers"] if
                               not layer.get("asset") or layer["asset"] in assets]}
        for item in assets.values():
            filename = f"assets/{item['category'].lower()}/{item['id']}.png"
            dest = staging / filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            if candidate and item["id"] == candidate[0]:
                master = candidate[1]
            else:
                master = self.artifact(state["id"], item["master"])
            shutil.copyfile(master, dest)
            manifest["assets"].append(self.delivery_asset(item, filename, manifest["layers"]))
        apply_delivery_layout(manifest, source)
        _, source_hash = ui_pack.verify_source(manifest, staging, prepare=True)
        independent = all(item["generation"] for item in assets.values())
        checked = ui_pack.validate(manifest, staging, prepare=True, independent=independent, reference_hash=source_hash)
        for row in checked.values():
            if row.get("generation") and not independent:
                ui_pack.check_generation(row, staging, row["sha256"])
        ui_pack.validate(manifest, staging, independent=independent, reference_hash=source_hash)
        plan_path = staging / "delivery-plan.json"
        write_json(plan_path, {"expectedAssets": list(assets),
                               "expectedInstances": [layer["instanceId"] for layer in manifest["layers"]]})
        ui_pack.check_plan(plan_path, checked, manifest["layers"])
        write_json(staging / "manifest.json", manifest)
        ui_pack.draw_preview(manifest, checked, staging, staging / "preview.png", FONT)
        missing = [item["id"] for item in state["plan"]["assets"] if item["id"] not in assets]
        write_json(staging / "report.json", {"scope": state.get("scope", "slice"), "fixture": state["fixture"], "revision": revision,
                                              "coverage": "partial" if missing else (
                                                  "approved_screen_plan" if state.get("scope") == "screen" else "planned_slice"),
                                              "missingAssets": missing, "approvedPlan": state["plan"],
                                              "fileValidation": "passed", "unityEditor": "pending",
                                              "assetProvenance": {key: value["provenance"] for key, value in assets.items()}})

    def export_rules(self, kind):
        return {}

    def export(self, run, kind, revision=None):
        with self.guard(run):
            state = self.get(run)
            revision = state["revision"] if revision is None else revision
            if not revision:
                raise Conflict("尚无可导出的资产。")
            directory = self.revision_directory(run, revision)
        if kind == "manifest":
            return directory / "manifest.json"
        rules = self.export_rules(kind)
        path = directory / export_zip_name(kind, rules)
        with self.guard(run):
            if path.is_file():
                return path
            temporary = path.with_suffix(".tmp")
            self.write_export(directory, kind, temporary, rules)
            temporary.replace(path)
        return path


    def write_export(self, directory, kind, temporary, rules=None):
        settings = rules or {}
        structure = settings.get("structure")
        export = settings.get("export", {})
        include_preview = export.get("includePreview", True)
        with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
            for image in sorted((directory / "assets").rglob("*.png")):
                archive.write(image, image.relative_to(directory).as_posix())
            archive.write(directory / "report.json", "report.json")
            if kind in {"standard", "unity"}:
                for name in ("source.png", "delivery-plan.json"):
                    archive.write(directory / name, name)
                layout_updated = (
                    kind == "unity" and read_json(directory / "report.json").get("coverage") == "partial"
                    and self.write_updated_unity_layout(archive, directory, structure, include_preview)
                )
                if not layout_updated:
                    if structure:
                        manifest = read_json(directory / "manifest.json")
                        self.write_unity_manifest(archive, manifest, structure)
                    else:
                        archive.write(directory / "manifest.json", "manifest.json")
                    if include_preview:
                        archive.write(directory / "preview.png", "preview.png")
            if kind == "unity":
                for path, name in unity_export_tools(export.get("includeGuides", True)):
                    archive.write(path, name)

    @staticmethod
    def write_unity_manifest(archive, manifest, structure):
        if structure:
            manifest = {**manifest, "ugui": structure}
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    def write_updated_unity_layout(self, archive, directory, structure, include_preview):
        manifest = read_json(directory / "manifest.json")
        if manifest.get("layoutProfile") == LAYOUT_PROFILE:
            return False
        updated = apply_delivery_layout(manifest, directory / "source.png")
        for asset in manifest["assets"]:
            if uses_measured_box(manifest["layers"], asset["id"]):
                bounds = measured_visible_bounds(asset, directory / asset["file"])
                if bounds:
                    asset["visibleBounds"] = bounds
                    updated = True
        if not updated:
            return False
        _, source_hash = ui_pack.verify_source(manifest, directory)
        checked = ui_pack.validate(manifest, directory, reference_hash=source_hash)
        ui_pack.check_plan(directory / "delivery-plan.json", checked, manifest["layers"])
        self.write_unity_manifest(archive, manifest, structure)
        if include_preview:
            with TemporaryDirectory() as staging:
                preview = Path(staging) / "preview.png"
                ui_pack.draw_preview(manifest, checked, directory, preview, FONT)
                archive.write(preview, "preview.png")
        return True
