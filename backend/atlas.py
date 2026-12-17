"""Pack sprites onto square sheets the way a Unity atlas does."""

import hashlib

CANVASES = (1024, 2048, 4096)
PADDING = 30
RENDER_LIMIT = 4096


def render_scale(canvas):
    """Enlarge the sheet sent to the model so each cell keeps the detail a single image gets."""
    return max(1, min(6, RENDER_LIMIT // canvas))


def crop_box(image, cell, scale=1, opaque=False):
    """Keep the sprite edge that spilled into the gutter, and stop halfway to the next cell."""
    rgba = image.convert("RGBA")
    width, height = rgba.size
    pixels = rgba.load()
    x, y = cell["x"] * scale, cell["y"] * scale
    w, h = cell["width"] * scale, cell["height"] * scale
    limit = max(1, (PADDING // 2) * scale)
    band_top, band_bottom = max(0, y - limit), min(height, y + h + limit)
    band_left, band_right = max(0, x - limit), min(width, x + w + limit)

    def ink(col, row):
        red, green, blue, alpha = pixels[col, row]
        if alpha <= 20:
            return False
        return not (opaque and red >= 250 and green >= 250 and blue >= 250)

    def column_has(col):
        return sum(ink(col, row) for row in range(band_top, band_bottom)) >= 3

    def row_has(row):
        return sum(ink(col, row) for col in range(band_left, band_right)) >= 3

    left, top, right, bottom = x, y, x + w, y + h
    for step in range(1, limit + 1):
        if x - step >= 0 and column_has(x - step):
            left = x - step
        if x + w + step <= width and column_has(x + w - 1 + step):
            right = x + w + step
        if y - step >= 0 and row_has(y - step):
            top = y - step
        if y + h + step <= height and row_has(y + h - 1 + step):
            bottom = y + h + step
    return left, top, right, bottom


def pack_atlases(plan):
    if not plan:
        return []
    assets = {item["id"]: item for item in plan.get("assets", [])}
    section_of = {}
    for layer in plan.get("layers", []):
        key = layer.get("asset")
        if key in assets and key not in section_of:
            section_of[key] = layer.get("section") or "未分区"
    groups = {}
    for key, asset in assets.items():
        box = asset.get("sourceRegion") or [0, 0, 0, 0]
        width, height = box[2], box[3]
        if width < 1 or height < 1:
            continue
        groups.setdefault(bool(asset.get("opaque")), []).append({
            "id": key,
            "label": asset["label"],
            "section": section_of.get(key, "未分区"),
            "sourceRegion": list(box),
            "sw": width,
            "sh": height,
            "opaque": bool(asset.get("opaque")),
        })
    sheets = []
    for opaque, sprites in groups.items():
        for page in _pack_group(sprites):
            sheets.append(_sheet(opaque, page["canvas"], page["placed"]))
    return sheets


def mix_plan(plan):
    sheets = pack_atlases(plan)
    used = {cell["id"] for sheet in sheets for cell in sheet["cells"]}
    singles = []
    seen = set()
    assets = {item["id"]: item for item in (plan or {}).get("assets", [])}
    for layer in (plan or {}).get("layers", []):
        key = layer.get("asset")
        if not key or key in used or key in seen or key not in assets:
            continue
        seen.add(key)
        asset = assets[key]
        singles.append({"id": key, "label": asset["label"], "section": layer.get("section") or "未分区",
                        "sourceRegion": list(asset["sourceRegion"])})
    for key, asset in assets.items():
        if key in used or key in seen:
            continue
        singles.append({"id": key, "label": asset["label"], "section": "未分区",
                        "sourceRegion": list(asset.get("sourceRegion") or [0, 0, 0, 0])})
    return {"sheets": sheets, "singles": singles}


def find_sheet(plan, atlas_id):
    return next((sheet for sheet in pack_atlases(plan) if sheet["id"] == atlas_id), None)


def _pack_group(sprites):
    sprites = sorted(sprites, key=lambda item: (max(item["sw"], item["sh"]), item["sw"] * item["sh"], item["id"]), reverse=True)
    pages = []
    alone = []
    for sprite in sprites:
        if not any(sprite["sw"] <= canvas and sprite["sh"] <= canvas for canvas in CANVASES):
            alone.append(sprite)
            continue
        if any(_place(page, sprite) for page in pages):
            continue
        for canvas in CANVASES:
            if sprite["sw"] > canvas or sprite["sh"] > canvas:
                continue
            page = {"canvas": canvas, "free": [(0, 0, canvas + PADDING, canvas + PADDING)], "placed": []}
            _place(page, sprite)
            pages.append(page)
            break
    kept = []
    for page in pages:
        if len(page["placed"]) < 2:
            alone.extend(page["placed"])
        else:
            kept.append(page)
    return kept


def _place(page, sprite):
    packed_w = sprite["sw"] + PADDING
    packed_h = sprite["sh"] + PADDING
    best = None
    for rect in page["free"]:
        x, y, width, height = rect
        if packed_w > width or packed_h > height:
            continue
        if x + sprite["sw"] > page["canvas"] or y + sprite["sh"] > page["canvas"]:
            continue
        score = (min(width - packed_w, height - packed_h), max(width - packed_w, height - packed_h), y, x)
        if best is None or score < best[0]:
            best = (score, x, y)
    if best is None:
        return False
    _, x, y = best
    page["placed"].append({**sprite, "x": x, "y": y, "width": sprite["sw"], "height": sprite["sh"],
                           "center": [x + sprite["sw"] // 2, y + sprite["sh"] // 2]})
    page["free"] = _split(page["free"], (x, y, packed_w, packed_h))
    return True


def _split(free, placed):
    px, py, pw, ph = placed
    pieces = []
    seen = set()
    for rect in free:
        x, y, width, height = rect
        if px >= x + width or px + pw <= x or py >= y + height or py + ph <= y:
            if rect not in seen and width > 0 and height > 0:
                seen.add(rect)
                pieces.append(rect)
            continue
        candidates = []
        if px > x:
            candidates.append((x, y, px - x, height))
        if px + pw < x + width:
            candidates.append((px + pw, y, x + width - (px + pw), height))
        if py > y:
            candidates.append((x, y, width, py - y))
        if py + ph < y + height:
            candidates.append((x, py + ph, width, y + height - (py + ph)))
        for piece in candidates:
            if piece[2] > 0 and piece[3] > 0 and piece not in seen:
                seen.add(piece)
                pieces.append(piece)
    kept = []
    for rect in pieces:
        if any(_contains(other, rect) for other in pieces if other != rect):
            continue
        kept.append(rect)
    return kept


def _contains(outer, inner):
    return (inner[0] >= outer[0] and inner[1] >= outer[1]
            and inner[0] + inner[2] <= outer[0] + outer[2]
            and inner[1] + inner[3] <= outer[1] + outer[3]
            and (inner[2] < outer[2] or inner[3] < outer[3] or inner[0] > outer[0] or inner[1] > outer[1]))


def _sheet(opaque, canvas, placed):
    cells = [{key: item[key] for key in ("id", "label", "section", "sourceRegion", "x", "y", "width", "height", "center")}
             for item in placed]
    identity = "|".join(["mixed", str(canvas), str(opaque), *(cell["id"] for cell in cells)])
    return {"id": "atlas_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8],
            "section": "混合", "canvas": canvas, "scale": 1, "opaque": opaque, "cells": cells}
