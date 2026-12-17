"""Prepare and validate screenshot-to-UGUI data. PNG masters are always read-only."""

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import sys

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont
except ImportError:
    raise SystemExit("This helper requires Pillow. Install it in the Python environment or use the Unity importer directly.")

DRAWING_RULES = ("selection", "cooldown", "xpTicks")
CATEGORIES = frozenset(("Background", "Panel", "Button", "UI_Icon", "Item", "Skill", "Portrait",
                        "Avatar_Frame", "Slot", "Bar", "Tab", "Popup", "Card", "Decoration", "Effect", "HUD"))

def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def numeric_list(value, length):
    return isinstance(value, list) and len(value) == length and all(number(x) for x in value)


def identifier(value):
    return (isinstance(value, str) and 0 < len(value) <= 80 and value[0].isalnum() and
            value[-1].isalnum() and all(c.isalnum() or c in "_-" for c in value))


def hex_color(value, lengths=(3, 4, 6, 8)):
    if not isinstance(value, str):
        return None
    color = value.removeprefix("#")
    if len(color) in lengths and all(c in "0123456789abcdefABCDEF" for c in color):
        return "#" + color
    return None


def path_for(base, name):
    require(isinstance(name, str) and name and ":" not in name, f"Unsafe PNG path: {name!r}")
    parts = name.replace("\\", "/").split("/")
    require(all(part not in ("", ".", "..") for part in parts), f"Unsafe PNG path: {name}")
    root = Path(base).resolve()
    path = root.joinpath(*parts).resolve()
    require(path.is_relative_to(root) and path.suffix.lower() == ".png" and path.is_file(),
            f"Missing or unsafe PNG: {name}")
    return path


def keep_canvas(item):
    return item.get("keepCanvas", False) or item.get("productionBatch") == "runtime" or \
        item.get("method", "").startswith(("运行时", "原像素"))


def extent(item):
    if keep_canvas(item):
        return [0, 0, *item["size"]]
    return item.get("visibleBounds", [0, 0, *item["size"]])


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_source(data, base, prepare=False):
    if not data.get("source"):
        return None, None
    source = (base / data["source"]).resolve()
    require(source.is_file(), f"Missing source screenshot: {source}")
    with Image.open(source) as reference:
        reference.load()
        actual_size = list(reference.size)
    if prepare:
        data.setdefault("sourceSize", actual_size)
    require(data.get("sourceSize") == actual_size, "sourceSize does not match the screenshot")
    digest = fingerprint(source)
    if data.get("sourceSha256") or (not prepare and data.get("schemaVersion", 0) >= 2):
        require(data.get("sourceSha256", "").lower() == digest, "Source SHA-256 mismatch; remeasure if intentionally changing the reference")
    elif not prepare:
        print("Legacy source has no hash; dimensions only were checked.", file=sys.stderr)
    if prepare:
        data["sourceSha256"] = digest
    return source, digest


def check_generation(item, base, digest):
    key = item["id"]
    generation = item.get("generation")
    require(isinstance(generation, dict) and generation.get("provider") and
            (generation.get("jobId") or generation.get("outputRef")),
            f"Missing generation record: {key}")
    require(generation.get("outputSha256", "").lower() == digest, f"Generation output SHA-256 mismatch: {key}")
    if item["productionBatch"] == "new" and not (item.get("prompt") or generation.get("prompt")):
        ref = generation.get("promptFile")
        require(bool(ref), f"Missing generation prompt: {key}")
        path = (base / ref).resolve()
        require(path.is_relative_to(base) and path.is_file() and path.read_text(encoding="utf-8-sig").strip(),
                f"Missing or invalid generation prompt file: {key}")


def validate(data, base, *, prepare=False, independent=False, reference_hash=None):
    version = data.get("schemaVersion", 0)
    require(type(version) is int and version in (0, 1, 2), "Unsupported schemaVersion")
    source = data.get("sourceSize")
    require(numeric_list(source, 2) and all(type(x) is int and x > 0 for x in source),
            "sourceSize must be [positive integer width, height]")
    if data.get("screenId"):
        require(identifier(data["screenId"]), "Invalid screenId")
    records = data.get("assets")
    require(isinstance(records, list), "assets must be a list")
    by_id, hashes, sprite_paths = {}, set(), set()
    for item in records:
        key, group = item.get("id"), item.get("group", "common")
        require(identifier(key) and identifier(group), f"Invalid id/group: {key!r}/{group!r}")
        require(version < 2 or item.get("category") in CATEGORIES,
                f"Invalid category: {key}")
        require(version < 2 or item.get("splitLevel") in ("L0", "L1", "L2"),
                f"Invalid splitLevel: {key}")
        require(key not in by_id, f"Duplicate ID: {key}")
        dest = f"{group}/{key}".casefold()
        require(dest not in sprite_paths, f"Case-insensitive output collision: {key}")
        sprite_paths.add(dest)
        path = path_for(base, item.get("file"))
        digest = fingerprint(path)
        if independent:
            require(item.get("productionBatch") in ("new", "prior", "runtime") and
                    not item.get("method", "").startswith("原像素"), f"Missing independent provenance: {key}")
            recorded = reference_hash or (data.get("sourceSha256") or "").lower()
            require(digest != recorded, f"Screenshot used as a sprite: {key}")
            if version >= 2 and item.get("productionBatch") != "runtime":
                check_generation(item, base, digest)
        require(digest not in hashes, f"Duplicate PNG content: {key}. Reuse the original asset ID.")
        hashes.add(digest)
        with Image.open(path) as png:
            require(png.format == "PNG", f"Invalid PNG: {key}")
            png.load()
            width, height = png.size
            alpha = png.convert("RGBA").getchannel("A")
            low, high = alpha.getextrema()
            require(high > 0, f"PNG is fully transparent: {key}")
            if item.get("opaque") is False:
                require(low == 0 and high > 0, f"Expected real transparent pixels: {key}")
            if item.get("opaque") is True:
                require(low == 255, f"Expected an opaque texture: {key}")
            visible = alpha.getbbox()
            if version < 2:
                visible = alpha.point(lambda a: 255 if a > 40 else 0).getbbox() or visible
        if prepare:
            item["size"] = [width, height]
            item["sha256"] = digest
            item.setdefault("visibleBounds", list(visible))
        else:
            require(item.get("size") == [width, height], f"Incorrect size metadata: {key}")
            require(item.get("sha256", "").lower() == digest, f"SHA-256 mismatch: {key}")
        b = item.get("visibleBounds", [0, 0, width, height])
        require(numeric_list(b, 4) and all(type(x) is int for x in b) and
                0 <= b[0] < b[2] <= width and 0 <= b[1] < b[3] <= height,
                f"Bad visibleBounds: {key}")
        if version >= 2 and not keep_canvas(item):
            require(alpha.crop(tuple(b)).getbbox(), f"visibleBounds contains no artwork: {key}")
        left, top, right, bottom = extent(item)
        edges = item.get("sliceInsetsPx", [0, 0, 0, 0])
        require(numeric_list(edges, 4) and all(type(e) is int and e >= 0 for e in edges)
                and edges[0] + edges[2] < right-left and edges[1] + edges[3] < bottom-top,
                f"Bad sliceInsetsPx: {key}")
        if "pivot" in item:
            require(numeric_list(item["pivot"], 2) and all(0 <= v <= 1 for v in item["pivot"]), f"Bad pivot: {key}")
        if "displaySize" in item:
            require(numeric_list(item["displaySize"], 2) and all(v > 0 for v in item["displaySize"]), f"Bad displaySize: {key}")
        if "sourceRegion" in item:
            box = item["sourceRegion"]
            require(numeric_list(box, 4) and 0 <= box[0] < box[0]+box[2] <= source[0] and
                    0 <= box[1] < box[1]+box[3] <= source[1], f"Bad sourceRegion: {key}")
        by_id[key] = item

    placed = validate_layers(data.get("layers"), by_id, version)
    unplaced = sorted(set(by_id) - placed)
    if unplaced:
        print(f"Review {len(unplaced)} unplaced asset(s): {', '.join(unplaced)}", file=sys.stderr)
    return by_id


def validate_layers(layers, by_id, version):
    """Validate placement metadata without opening PNGs."""
    require(isinstance(layers, list) and layers, "layers must be a nonempty list")
    placed, instances = set(), set()
    for i, layer in enumerate(layers):
        asset, key, rule = (layer.get(k) for k in ("asset", "key", "rule"))
        require(sum(bool(x) for x in (asset, key, rule)) == 1, f"Layer {i} requires one asset, key, or rule")
        instance = layer.get("instanceId")
        if version >= 2 or instance is not None:
            require(identifier(instance), f"Invalid instanceId at {i}")
            require(instance not in instances, f"Duplicate instanceId: {instance}")
            instances.add(instance)
        box = layer.get("box")
        require(numeric_list(box, 4) and box[2] > 0 and box[3] > 0, f"Bad layer box at {i}")
        if asset:
            require(asset in by_id, f"Unknown asset: {asset}")
            placed.add(asset)
        elif key:
            require(isinstance(layer.get("text"), str) and type(layer.get("fontSize")) is int and layer["fontSize"] > 0,
                    f"Invalid text or fontSize at {i}")
        else:
            require(rule in DRAWING_RULES, f"Unsupported drawing rule at {i}")
        require(layer.get("fit") in (None, "", "contain", "cover", "stretch"), f"Bad fit at {i}")
        require(layer.get("boxSpace") in (None, "", "canvas", "sprite"), f"Bad boxSpace at {i}")
        if version >= 2 and layer.get("color"):
            require(hex_color(layer["color"], (6, 8)), f"Invalid color at {i}")
        require(layer.get("mask") in (None, "", "circle"), f"Bad mask at {i}")
        require(layer.get("control") in (None, "", "button"), f"Bad control at {i}")
        require(asset or not any(layer.get(field) for field in ("fit", "mask", "control", "boxSpace")), f"Image options require an asset at {i}")
        if layer.get("disabled"):
            require(asset and (layer.get("control") == "button" or
                    layer.get("role") in ("inventorySlot", "categoryBg", "actionBg")), f"Disabled requires a button at {i}")
        if layer.get("role") == "meterFill" or rule == "cooldown":
            value = layer.get("fraction", 0)
            require(number(value) and 0 <= value <= 1, f"Bad fraction at {i}")
    return placed


def image_geometry(spec, layer, version):
    _, _, width, height = layer["box"]
    bounds = extent(spec)
    l, t, r, b = bounds
    canvas = (layer.get("boxSpace") or ("canvas" if version >= 2 else "sprite")) == "canvas"
    units_w, units_h = spec["size"] if canvas else (r-l, b-t)
    sx, sy = width/units_w, height/units_h
    fit = layer.get("fit") or ("contain" if version >= 2 else "stretch")
    if fit != "stretch":
        sx = sy = (min if fit == "contain" else max)(sx, sy)
    x, y = (width-units_w*sx)/2, (height-units_h*sy)/2
    fill_edge = x + units_w*sx*layer.get("fraction", 0)
    if canvas:
        x, y = x+l*sx, y+t*sy
    return bounds, (x, y, (r-l)*sx, (b-t)*sy), fill_edge


def sliced(png, size, borders, display):
    l, t, r, b = borders
    scale = 1 / max(.01, min(png.width/display[0], png.height/display[1]))
    width, height = size

    def edges(first, last, length):
        factor = min(scale, length/(first+last)) if first+last else scale
        return (0, round(first*factor), length-round(last*factor), length)

    px, py = (0, l, png.width-r, png.width), (0, t, png.height-b, png.height)
    dx, dy = edges(l, r, width), edges(t, b, height)
    result = Image.new("RGBA", size)
    for y in range(3):
        for x in range(3):
            w, h = dx[x+1]-dx[x], dy[y+1]-dy[y]
            if w > 0 and h > 0 and px[x+1] > px[x] and py[y+1] > py[y]:
                patch = png.crop((px[x], py[y], px[x+1], py[y+1]))
                result.paste(patch.resize((w, h), Image.Resampling.LANCZOS), (dx[x], dy[y]))
    return result


def paint_sprite(tile, base, spec, layer, version):
    bounds, (x, y, w, h), fill_edge = image_geometry(spec, layer, version)
    with Image.open(path_for(base, spec["file"])) as original:
        png = original.convert("RGBA").crop(bounds)
    width, height = tile.size
    resize = (max(1, round(x+w)-round(x)), max(1, round(y+h)-round(y)))
    borders = spec.get("sliceInsetsPx", [])
    if any(borders) and layer.get("role") != "meterFill":
        art = sliced(png, resize, borders, spec.get("displaySize", png.size))
    else:
        art = png.resize(resize, Image.Resampling.LANCZOS)
    value = hex_color(layer.get("color"))
    if value:
        art = ImageChops.multiply(art, Image.new("RGBA", resize, value))
    tile.alpha_composite(art, (round(x), round(y)))
    if layer.get("mask") == "circle":
        mask = Image.new("L", tile.size)
        ImageDraw.Draw(mask).ellipse((0, 0, width-1, height-1), fill=255)
        tile.putalpha(ImageChops.multiply(tile.getchannel("A"), mask))
    if layer.get("role") == "meterFill":
        mask = Image.new("L", tile.size)
        filled = min(width, round(fill_edge))
        if filled > 0:
            ImageDraw.Draw(mask).rectangle((0, 0, filled-1, height-1), fill=255)
        tile.putalpha(ImageChops.multiply(tile.getchannel("A"), mask))


def paint_text(tile, layer, path):
    draw = ImageDraw.Draw(tile)
    label = layer["text"]
    if not label:
        return
    size = layer["fontSize"]
    while True:
        font = ImageFont.truetype(str(path), size) if path else ImageFont.load_default(size=size)
        x0, y0, x1, y1 = draw.textbbox((0, 0), label, font=font)
        if x1-x0 <= tile.width or size <= max(1, layer["fontSize"]*3//5):
            break
        size -= 1
    align = layer.get("align", "left")
    offsets = {"left": 0, "center": (tile.width-x1+x0)/2, "right": tile.width-x1+x0}
    color = hex_color(layer.get("color")) or {"ink": "#593821", "count": "#fff8e6"}.get(layer.get("style"), "#ffe2a5")
    draw.text((offsets.get(align, 0)-x0, (tile.height-y1+y0)/2-y0), label, fill=color, font=font)


def draw_preview(data, assets, base, output, font):
    canvas = Image.new("RGBA", tuple(data["sourceSize"]))
    for layer in data["layers"]:
        if layer.get("hidden"):
            continue
        x, y, w, h = map(round, layer["box"])
        tile = Image.new("RGBA", (max(w, 1), max(h, 1)))
        rule = layer.get("rule")
        if layer.get("asset"):
            paint_sprite(tile, base, assets[layer["asset"]], layer, data.get("schemaVersion", 0))
        elif layer.get("key"):
            paint_text(tile, layer, font)
        else:
            draw = ImageDraw.Draw(tile)
            if rule == "selection" and layer.get("active"):
                draw.rounded_rectangle((0, 0, tile.width-1, tile.height-1), radius=8, outline="#ffdc8d", width=2)
            if rule == "cooldown" and layer.get("fraction", 0) > 0:
                draw.pieslice((0, 0, tile.width-1, tile.height-1), -90, -90+360*layer["fraction"],
                              fill=(11, 13, 20, 171))
            if rule == "xpTicks":
                for tick in range(1, 7):
                    left = round(tile.width*tick/7)
                    draw.rectangle((left, 0, left+min(3, tile.width//20), tile.height-1), fill="#423b30")
        canvas.alpha_composite(tile, (x, y))
    canvas.save(output)
    return canvas


def check_plan(path, assets, layers):
    plan = json.loads(path.read_text(encoding="utf-8-sig"))
    expected = set(plan["expectedAssets"])
    missing, unexpected = expected - assets.keys(), assets.keys() - expected
    require(not missing and not unexpected,
            f"Asset plan mismatch: missing {', '.join(sorted(missing))}; extra {', '.join(sorted(unexpected))}")
    if "expectedInstances" in plan:
        instances = {layer.get("instanceId") for layer in layers}
        expected_instances = set(plan["expectedInstances"])
        missing, extra = expected_instances - instances, instances - expected_instances
        require(not missing and not extra, f"Instance plan mismatch: missing {sorted(missing, key=str)}, extra {sorted(extra, key=str)}")


def preview_overrides(layers, assets, args):
    selected = {layer.get("instanceId", str(i)): layer for i, layer in enumerate(layers)}
    for selector in args.hide:
        require(selector in selected, f"Unknown layer: {selector}")
        selected[selector]["hidden"] = True
    for field, assignments in (("asset", args.swap), ("fraction", args.fraction)):
        for assignment in assignments:
            selector, separator, value = assignment.partition("=")
            require(separator and selector in selected, f"Invalid {field} assignment: {assignment}")
            layer = selected[selector]
            if field == "asset":
                require("asset" in layer and value in assets, f"Invalid sprite replacement: {assignment}")
            else:
                value = float(value)
                require(0 <= value <= 1 and (layer.get("role") == "meterFill" or layer.get("rule") == "cooldown"),
                        f"Invalid fraction override: {assignment}")
            layer[field] = value


def compare_previews(source, preview, folder):
    with Image.open(source) as reference:
        original = reference.convert("RGB")
    background = Image.new("RGBA", preview.size, (0, 0, 0, 255))
    background.alpha_composite(preview)
    rebuilt = background.convert("RGB")
    side_by_side = Image.new("RGB", (original.width*2, original.height))
    side_by_side.paste(original, (0, 0))
    side_by_side.paste(rebuilt, (original.width, 0))
    delta = ImageChops.difference(original, rebuilt)
    side_by_side.save(folder / "comparison.png")
    delta.save(folder / "difference.png")
    histogram = delta.histogram()
    return sum((i % 256) * count for i, count in enumerate(histogram)) / sum(histogram)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "check", "preview"))
    parser.add_argument("input", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--font", type=Path, help="TrueType font for preview, optionally supporting CJK")
    parser.add_argument("--independent", action="store_true", help="Require per-asset independent production declarations")
    parser.add_argument("--plan", type=Path, help="Compare expectedAssets and optional expectedInstances")
    parser.add_argument("--report", type=Path, help="Write technical and pending review states as JSON")
    parser.add_argument("--compare", type=Path, help="Preview only: write comparison.png and difference.png")
    parser.add_argument("--hide", action="append", default=[], metavar="INSTANCE")
    parser.add_argument("--swap", action="append", default=[], metavar="INSTANCE=ASSET")
    parser.add_argument("--fraction", action="append", default=[], metavar="INSTANCE=FRACTION")
    args = parser.parse_args()
    path = args.input.resolve()
    base = path.parent
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    require(args.mode == "preview" or not (args.compare or args.hide or args.swap or args.fraction),
            "Comparison and layer overrides require preview mode")
    if args.mode == "prepare":
        data.setdefault("schemaVersion", 1)
    source, source_hash = verify_source(data, base, prepare=args.mode == "prepare")
    assets = validate(data, base, prepare=args.mode == "prepare", independent=args.independent,
                      reference_hash=source_hash)
    if args.plan:
        check_plan(args.plan, assets, data["layers"])
    protected = {path_for(base, spec["file"]) for spec in assets.values()} | {path}
    if source:
        protected.add(source)
    if args.plan:
        protected.add(args.plan.resolve())
    output, difference = None, None
    if args.mode == "prepare":
        output = (args.out or base/"manifest.json").resolve()
        require(output.parent == base and output not in protected and output.suffix.lower() == ".json",
                "Put the output JSON manifest next to its draft and assets.")
        output.write_text(json.dumps(data, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        print(output)
    if args.mode == "preview":
        require(args.out is not None and args.out.suffix.lower() == ".png", "preview requires --out <preview.png>")
        output = args.out.resolve()
        require(output not in protected, "Preview output would overwrite a source PNG.")
        if args.compare:
            require(source is not None, "A recorded source screenshot is required for comparison")
            folder = args.compare.resolve()
            for filename in ("comparison.png", "difference.png"):
                require((folder / filename).resolve() not in protected | {output}, "Comparison would overwrite an input or preview PNG")
            folder.mkdir(parents=True, exist_ok=True)
        preview_overrides(data["layers"], assets, args)
        preview = draw_preview(data, assets, base, output, args.font)
        print(output)
        if args.compare:
            difference = compare_previews(source, preview, folder)
    batches = Counter(item.get("productionBatch", "unspecified") for item in assets.values())
    if args.report:
        report = args.report.resolve()
        require(report.suffix.lower() == ".json" and report not in protected | {output},
                "Report must be a separate JSON file")
        status = {
            "fileValidation": "passed", "assetCount": len(assets), "layerCount": len(data["layers"]),
            "batches": dict(batches), "sourceVerification": ("verified" if data.get("sourceSha256") else "dimensions_only") if source else "not_provided",
            "planVerification": "verified" if args.plan else "not_provided",
            "preview": "rendered" if args.mode == "preview" else "pending",
            "meanAbsoluteRgbDifference": difference, "artReview": "pending", "layoutReview": "pending",
            "editabilityReview": "pending", "unityEditor": "pending",
            "assets": [{"id": key, "sha256": item["sha256"],
                        "declaredArtStatus": (item.get("quality") or {}).get("status", "pending")}
                       for key, item in assets.items()],
        }
        report.write_text(json.dumps(status, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(f"PASS: {len(assets)} PNG assets, {len(data['layers'])} ordered layers, {dict(batches)}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        sys.exit(f"ERROR: {error}")
