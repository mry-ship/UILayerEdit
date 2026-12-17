"""Atlas packing, version retention, and the jobs a database worker must run."""
import ctypes
from io import BytesIO
import inspect
from pathlib import Path
from threading import local

import pytest
from PIL import Image
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.atlas import PADDING, pack_atlases
from backend.contract import ui_pack
from backend.providers import Output, VisualReview
from backend.pg_workflow import PgWorkflow
from backend.screen_graph import redo_jobs
from backend.tests.test_w01 import create
from backend.worker import perform_production
from backend.workflow import QuotaUnavailable, Workflow, write_json


def _plan(sizes):
    assets, layers = [], []
    for index, (width, height) in enumerate(sizes):
        key = f"part_{index}"
        assets.append({"id": key, "label": key, "opaque": False, "sourceRegion": [0, 0, width, height]})
        layers.append({"asset": key, "section": "分区", "box": [0, 0, width, height]})
    return {"assets": assets, "layers": layers}


def test_packed_cells_keep_padding():
    sizes = [(500, 500), (400, 800), (800, 400), (300, 300), (200, 600), (600, 200),
             (100, 900), (350, 350), (250, 700), (180, 180), (512, 512), (640, 200)]
    for sheet in pack_atlases(_plan(sizes)):
        cells = sheet["cells"]
        assert len(cells) >= 2
        for index, left in enumerate(cells):
            assert left["x"] >= 0 and left["y"] >= 0
            assert left["x"] + left["width"] <= sheet["canvas"]
            assert left["y"] + left["height"] <= sheet["canvas"]
            for right in cells[index + 1:]:
                separated = (left["x"] + left["width"] + PADDING <= right["x"]
                             or right["x"] + right["width"] + PADDING <= left["x"]
                             or left["y"] + left["height"] + PADDING <= right["y"]
                             or right["y"] + right["height"] + PADDING <= left["y"])
                assert separated, (left, right)


def test_mix_jobs_do_not_require_a_single_asset_redo():
    state = {"mix": {"sheets": ["atlas_abc12345"], "singles": ["coin"]}}
    assert redo_jobs(state) == [("atlas", "atlas_abc12345", ""), ("asset", "coin", "")]
    assert redo_jobs({"redo": {"asset": "gem", "notes": "更亮", "atlas": True}}) == [("asset", "gem", "更亮")]


def test_worker_runs_an_atlas_sheet_and_keeps_an_atlas_redo():
    class Flow:
        def __init__(self):
            self.calls = []

        def produce_atlas(self, run, atlas_id, *, finish=True):
            self.calls.append(("atlas", run, atlas_id, finish))
            return "continue"

        def make_asset(self, run, asset, notes, atlas=False):
            self.calls.append(("asset", asset["id"], notes, atlas))

    flow = Flow()
    state = {"plan": {"assets": [{"id": "gem"}]}, "redo": {"asset": "gem", "notes": "更亮", "atlas": True}}
    assert perform_production(flow, {"kind": "asset", "run_id": "run", "asset": "gem", "notes": "更亮"}, state) == "continue"
    assert perform_production(flow, {"kind": "atlas", "run_id": "run", "asset": "atlas_abc12345", "notes": ""}, state) == "continue"
    assert flow.calls == [
        ("asset", "gem", "更亮", True),
        ("atlas", "run", "atlas_abc12345", False),
    ]


def test_repeat_atlas_split_keeps_the_independent_version(tmp_path):
    flow = Workflow(tmp_path, None, recover=False)
    run = "a" * 32
    image = tmp_path / "runs" / run / "attempt_files" / "cand" / "cell.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"png")
    state = {"id": run, "status": "regenerating", "plan": {"layers": []}, "assets": {
        "gem": {"master": "independent.png", "version": 2, "provenance": "independent",
                "atlasArt": {"version": 4, "file": "previous.png"}},
    }}
    updated = flow.updated_asset(state, {"id": "gem", "similarity": 66}, image, (12, 12), {"atlas": True})
    assert updated["version"] == 2
    assert updated["provenance"] == "independent"
    assert updated["master"] == "independent.png"
    assert updated["atlasArt"]["version"] == 5
    assert updated["atlasArt"]["similarity"] == 66
    assert updated["atlasArt"]["file"] == "attempt_files/cand/cell.png"


def test_windows_short_path_can_still_open_a_sprite(tmp_path):
    sprite = tmp_path / "assets" / "item" / "gem.png"
    sprite.parent.mkdir(parents=True)
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(sprite)
    if not hasattr(ctypes, "windll"):
        return
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetShortPathNameW(str(tmp_path), buffer, len(buffer))
    if not length or "~" not in buffer.value:
        return
    found = ui_pack.path_for(Path(buffer.value), "assets/item/gem.png")
    assert found == sprite.resolve()


def test_postgres_review_can_record_an_atlas_candidate():
    assert "atlas" in inspect.signature(PgWorkflow.keep_candidate).parameters


class _AtlasFixture:
    name = "atlas fixture"
    image_model = "fixture model"
    analysis_cost = 2
    image_cost = 3
    review_cost = 1
    fixture = True
    score = 80

    def __init__(self):
        self.calls = 0

    def analyze(self, path, prompt):
        assert path.is_file()
        return {"assets": [
            {"id": "gem", "label": "蓝色宝石", "category": "Item", "splitLevel": "L1",
             "sourceRegion": [900, 400, 80, 80], "description": "蓝色水晶", "opaque": False},
            {"id": "coin", "label": "金币", "category": "Item", "splitLevel": "L1",
             "sourceRegion": [1000, 400, 70, 70], "description": "金色硬币", "opaque": False},
        ], "layers": [
            {"instanceId": "gem_one", "asset": "gem", "box": [900, 400, 80, 80], "section": "道具栏"},
            {"instanceId": "coin_one", "asset": "coin", "box": [1000, 400, 70, 70], "section": "货币栏"},
        ]}

    def generate(self, image, prompt, opaque):
        self.calls += 1
        with Image.open(image) as reference:
            size = reference.size
        canvas = Image.new("RGBA", size, (0, 0, 0, 0))
        color = (30 + self.calls, 70, 150, 255)
        pixels = canvas.load()
        for y in range(size[1]):
            for x in range(0, size[0], 2):
                pixels[x, y] = color
        raw = BytesIO()
        canvas.save(raw, "PNG")
        return Output(raw.getvalue(), f"fixture/{self.calls}")

    def review(self, reference, candidate, description, opaque):
        return VisualReview(self.score, "测试素材")


def test_atlas_mix_keeps_independent_art_and_marks_a_rejected_split(tmp_path):
    provider = _AtlasFixture()
    with TestClient(create_app(tmp_path, provider, synchronous=True)) as client:
        project = client.post("/api/projects", json={"name": "图集"}).json()["id"]
        run = create(client, project, budget="40").json()["id"]
        assert client.post(f"/api/runs/{run}/approve", json={"budget": 40}).status_code == 202
        ready = client.get(f"/api/runs/{run}").json()
        assert ready["status"] == "completed", (ready["failures"], [event["message"] for event in ready["events"]])
        assert set(ready["assets"]) == {"gem", "coin"}
        assert ready["assets"]["gem"]["version"] == 1
        assert "mix" not in ready
        provider.score = 10
        assert client.post(f"/api/runs/{run}/atlases/generate").status_code == 202
        rejected = client.get(f"/api/runs/{run}").json()
        assert rejected["assets"]["gem"]["version"] == 1
        assert "atlasArt" not in rejected["assets"]["gem"]
        assert rejected["reviewCandidates"]["gem"]["atlas"] is True
        assert rejected["reviewCandidates"]["coin"]["atlas"] is True
        provider.score = 80
        assert client.post(f"/api/runs/{run}/atlases/generate").status_code == 202
        mixed = client.get(f"/api/runs/{run}").json()
        assert mixed["assets"]["gem"]["version"] == 1
        assert mixed["assets"]["gem"]["provenance"] == "fixture"
        assert mixed["assets"]["gem"]["atlasArt"]["version"] == 2
        assert client.post(f"/api/runs/{run}/atlases/generate").status_code == 202
        again = client.get(f"/api/runs/{run}").json()
        assert again["assets"]["gem"]["version"] == 1
        assert again["assets"]["gem"]["atlasArt"]["version"] == 3
        assert again["assets"]["coin"]["atlasArt"]["version"] == 3


class _SheetProvider:
    name = "sheet"
    image_model = "sheet-model"
    image_cost = 1
    review_cost = 1

    def generate(self, image, prompt, opaque):
        with Image.open(image) as reference:
            size = reference.size
        canvas = Image.new("RGBA", size, (0, 0, 0, 0))
        stripe = Image.new("RGBA", (1, size[1]), (40, 90, 160, 255))
        for x in range(0, size[0], 2):
            canvas.paste(stripe, (x, 0))
        raw = BytesIO()
        canvas.save(raw, "PNG")
        return Output(raw.getvalue(), "sheet/1")


class _QuotaSheet(Workflow):
    def __init__(self, root):
        super().__init__(root, _SheetProvider(), recover=False)
        self.reviewed = []
        self.deferred = []
        self.marked = False
        self.stop_after = 1

    def paid(self, run, kind, cap, callback, *args, asset=None, notice=None):
        return callback(*args)

    def review_and_publish(self, run, asset, reference, image, scope, size, generation, atlas=False):
        self.reviewed.append(asset["id"])
        if len(self.reviewed) > self.stop_after:
            raise QuotaUnavailable()

    def defer_review(self, run, asset, reference, image, scope, size, generation):
        self.deferred.append(asset["id"])

    def mark_sheet_applied(self):
        self.marked = True


def test_quota_mid_sheet_keeps_the_unreviewed_cells(tmp_path):
    flow = _QuotaSheet(tmp_path)
    run = "b" * 32
    assets, layers = [], []
    for index, left in enumerate((0, 60, 120)):
        key = f"part_{index}"
        assets.append({"id": key, "label": key, "category": "Item", "description": key,
                       "opaque": False, "sourceRegion": [left, 0, 40, 40]})
        layers.append({"asset": key, "section": "道具", "box": [left, 0, 40, 40]})
    plan = {"assets": assets, "layers": layers}
    sheet = pack_atlases(plan)[0]
    assert len(sheet["cells"]) == 3
    directory = flow.directory(run)
    directory.mkdir(parents=True)
    Image.new("RGBA", (180, 80), (0, 0, 0, 0)).save(directory / "source.png")
    write_json(directory / "state.json", {
        "id": run, "status": "regenerating", "cancel": False, "attempts": [], "assets": {},
        "failures": {}, "events": [], "plan": plan, "revision": 0, "fixture": True, "reserved": 0,
    })
    with pytest.raises(QuotaUnavailable):
        flow.produce_atlas(run, sheet["id"], finish=False)
    assert flow.marked is False
    assert len(flow.reviewed) == 2
    assert set(flow.deferred) == {cell["id"] for cell in sheet["cells"]} - {flow.reviewed[0]}

    flow.reviewed.clear()
    flow.deferred.clear()
    flow.stop_after = 9
    assert flow.produce_atlas(run, sheet["id"], finish=False) == "continue"
    assert flow.marked is True
    assert len(flow.reviewed) == 3
    assert flow.deferred == []


def test_completed_atlas_review_is_saved_before_the_worker_finishes():
    flow = PgWorkflow.__new__(PgWorkflow)
    flow.marked = False
    flow.reviewed = []

    def finish_handoff(state, job, key, *, review_for_asset):
        flow.reviewed.append(key)
        if key == "coin":
            raise QuotaUnavailable()
        return False

    flow._finish_handoff = finish_handoff
    flow.mark_sheet_applied = lambda: setattr(flow, "marked", True)
    state = {"reviewHandoffs": {"gem": {"job": 4}, "coin": {"job": 4}, "other": {"job": 9}}}
    with pytest.raises(QuotaUnavailable):
        PgWorkflow.continue_asset_review(flow, state, {"kind": "atlas", "id": 4})
    assert flow.reviewed == ["gem", "coin"]
    assert flow.marked is False

    flow.reviewed.clear()
    flow._finish_handoff = lambda state, job, key, *, review_for_asset: flow.reviewed.append(key)
    assert PgWorkflow.continue_asset_review(flow, state, {"kind": "atlas", "id": 4}) is True
    assert flow.reviewed == ["gem", "coin"]
    assert flow.marked is True
    assert PgWorkflow.continue_asset_review(flow, state, {"kind": "atlas", "id": 8}) is False


def test_published_atlas_cell_does_not_mark_the_sheet_job_applied():
    flow = PgWorkflow.__new__(PgWorkflow)
    flow.context = local()

    class Database:
        def __init__(self):
            self.calls = []

        def execute(self, sql, params):
            self.calls.append(params)

    flow.context.db = Database()
    flow.context.job = {"kind": "atlas", "id": 7}
    PgWorkflow.mark_applied(flow)
    assert flow.context.db.calls == []
    flow.context.job = {"kind": "asset", "id": 8}
    PgWorkflow.mark_applied(flow)
    assert flow.context.db.calls == [(8,)]
