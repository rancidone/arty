"""Persistent composition sessions and immutable PNG edit versions."""
from contextlib import closing, contextmanager
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import uuid

from PIL import ImageDraw, ImageOps

from . import raster, storage
from .cli import _write_files


class Conflict(ValueError):
    """The session or one of its source masks changed since the client read it."""


def mask_format(image, requested):
    if image.mode not in {"1", "L", "LA", "RGB", "RGBA"}:
        raise ValueError(f"Unsupported mask PNG mode {image.mode}; use 1, L, LA, RGB, or RGBA")
    # PNG color keys are different from an explicit alpha channel.
    if "transparency" in image.info:
        raise ValueError("Masks with PNG color-key transparency require an explicit alpha channel")
    rgba = image.convert("RGBA")
    red, green, blue, alpha = rgba.split()
    binary = (alpha.getextrema() == (255, 255) and red == green == blue
              and sum(red.histogram()[1:255]) == 0)
    if requested in {"auto", "binary"} and binary:
        return "binary"
    if requested in {"auto", "alpha"} and "A" in image.getbands():
        return "alpha"
    raise ValueError("Expected an opaque black/white mask or a PNG with an alpha channel")


def overlay(image, mask_kind):
    if mask_kind == "alpha":
        return ImageOps.invert(image.getchannel("A")).tobytes()
    return image.convert("L").tobytes()


def paint(image, mask_kind, runs, painting):
    if type(painting) is not bool or not isinstance(runs, list) or not runs:
        raise ValueError("A stroke needs a paint or erase action and at least one pixel run")
    target = image.getchannel("A") if mask_kind == "alpha" else image
    value = 255 * (not painting if mask_kind == "alpha" else painting)
    color = {
        "1": value, "L": value, "LA": (value, 255),
        "RGB": (value,) * 3, "RGBA": (value, value, value, 255),
    }[target.mode]
    width, height = image.size
    previous_end = 0
    draw = ImageDraw.Draw(target)
    for run in runs:
        if not isinstance(run, list) or len(run) != 2 or any(type(n) is not int for n in run):
            raise ValueError("Invalid pixel run")
        start, length = run
        end = start + length
        if start < previous_end or length < 1 or end > width * height:
            raise ValueError("Pixel runs must be sorted, disjoint, and inside the mask")
        previous_end = end
        while start < end:
            y, x = divmod(start, width)
            count = min(end - start, width - x)
            draw.line((x, y, x + count - 1, y), fill=color)
            start += count
    if mask_kind == "alpha":
        image.putalpha(target)


def pixel_offset(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(n) is not int or abs(n) > raster.MAX_PIXELS for n in value)):
        raise ValueError("Sprite offset must contain two integer pixel coordinates within ±16,000,000")
    return list(value)


class CompositionStore:
    def __init__(self, root=None):
        data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        self.root = Path(root or data_home / "art-pipeline/composition").resolve()

    @contextmanager
    def transaction(self, *, writing=False):
        if writing:
            self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        elif not (self.root / "sessions.sqlite3").is_file():
            raise FileNotFoundError("No composition sessions have been saved")
        with closing(sqlite3.connect(self.root / "sessions.sqlite3", timeout=10)) as db, db:
            if writing:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS mask_heads (asset TEXT PRIMARY KEY, version INTEGER NOT NULL)")
            yield db

    @staticmethod
    def head(db, asset):
        row = db.execute("SELECT version FROM mask_heads WHERE asset = ?", (asset,)).fetchone()
        return row[0] if row else 0

    def create(self, scenes):
        if not scenes:
            raise ValueError("Supply at least one scene")
        if not any(scene["masks"] or scene.get("sprites") for scene in scenes):
            raise ValueError("Supply at least one mask or sprite")
        session_id = uuid.uuid4().hex
        state = {"session_id": session_id, "version": 0, "cursor": 0,
                 "scenes": [], "masks": {}, "history": [], "updated": storage.now()}
        with self.transaction(writing=True) as db, storage.revision(self.root / session_id) as root:
            sources = {}

            def capture(path, prefix=None):
                directory = root / prefix if prefix else root
                record = storage.snapshot(path, directory)
                image = raster.load_native(storage.local(directory, record["file"]))
                if prefix:
                    record["file"] = f"{prefix}/{record['file']}"
                return {"source": str(path), "size": list(image.size), **record}, image

            mask_ids = {}
            for index, scene in enumerate(scenes):
                source = scene["path"]
                if source not in sources:
                    sources[source], _ = capture(source)
                record = sources[source]
                scene_masks = []
                seen = set()
                for spec in scene["masks"]:
                    source = spec["path"]
                    if source in seen:
                        raise ValueError(f"Mask listed twice for the same scene: {source}")
                    seen.add(source)
                    if source not in mask_ids:
                        mask_id = str(len(mask_ids))
                        mask, image = capture(source, f"mask-inputs/{mask_id}")
                        kind = mask_format(image, spec["format"])
                        asset = self.lineage(db, source) or str(source)
                        mask_ids[source] = mask_id
                        state["masks"][mask_id] = {
                            **mask, "format": kind, "origin_sha256": mask["sha256"],
                            "asset": asset, "head": self.head(db, asset),
                        }
                    else:
                        mask_id = mask_ids[source]
                        mask = state["masks"][mask_id]
                        if spec["format"] != mask["format"]:
                            image = raster.load_native(storage.local(root, mask["file"]))
                            if mask_format(image, spec["format"]) != mask["format"]:
                                raise ValueError(f"Conflicting formats for shared mask: {source}")
                    if record["size"] != mask["size"]:
                        raise ValueError(f"Mask dimensions must match {scene['path']}: {source}")
                    scene_masks.append({"id": mask_id, "label": spec["label"] or source.name})
                sprites = []
                for sprite in scene.get("sprites", []):
                    source = sprite["path"]
                    if source not in sources:
                        sources[source], _ = capture(source)
                    linked_mask = sprite.get("mask")
                    if linked_mask is not None and linked_mask not in seen:
                        raise ValueError(f"Sprite mask must be mapped to its scene: {linked_mask}")
                    sprites.append({
                        **sources[source], "id": str(len(sprites)), "label": sprite.get("label") or source.name,
                        "offset": pixel_offset(sprite.get("offset", (0, 0))), "mask_id": mask_ids.get(linked_mask),
                    })
                state["scenes"].append({"id": str(index), **record, "masks": scene_masks, "sprites": sprites,
                                        "label": scene["label"] or scene["path"].name})
            assets = [m["asset"] for m in state["masks"].values()]
            if len(set(assets)) != len(assets):
                raise ValueError("Supply only one version of each mask in a session")
            db.execute("INSERT INTO sessions VALUES (?, ?)", (session_id, json.dumps(state)))
        return self.public(state)

    def lineage(self, db, source):
        # A returned reference may be an edited version or the initial snapshot.
        if not source.is_relative_to(self.root):
            return None
        parts = source.relative_to(self.root).parts
        if not ((len(parts) == 4 and parts[1] == "masks")
                or (len(parts) == 6 and parts[1] == "mask-inputs")):
            return None
        row = db.execute("SELECT state FROM sessions WHERE id = ?", (parts[0],)).fetchone()
        if row:
            mask = json.loads(row[0])["masks"].get(parts[2])
            if mask:
                return mask["asset"]
        return None

    @staticmethod
    def get(db, session_id):
        row = db.execute("SELECT state FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise FileNotFoundError(f"Unknown composition session: {session_id}")
        return json.loads(row[0])

    def reference(self, state, record):
        return {
            "path": str(storage.local(self.root / state["session_id"], record["file"])),
            "input": record["source"], "sha256": record["sha256"], "size": record["size"],
        }

    def public(self, state):
        scenes = []
        for scene in state["scenes"]:
            masks = []
            for item in scene["masks"]:
                mask = state["masks"][item["id"]]
                masks.append({**item, **self.reference(state, mask), "format": mask["format"]})
            sprites = [{
                **self.reference(state, sprite), "id": sprite["id"], "label": sprite["label"],
                "offset": sprite["offset"], "mask_id": sprite["mask_id"],
            } for sprite in scene.get("sprites", [])]
            scenes.append({**self.reference(state, scene), "id": scene["id"],
                           "label": scene["label"], "masks": masks, "sprites": sprites})
        return {"session_id": state["session_id"], "scenes": scenes, "version": state["version"],
                "can_undo": state["cursor"] > 0, "can_redo": state["cursor"] < len(state["history"]),
                "updated": state["updated"], "last_edit": state.get("last_edit")}

    def status(self, session_id):
        with self.transaction() as db:
            return self.public(self.get(db, session_id))

    def asset(self, session_id, kind, asset_id, version=None):
        with self.transaction() as db:
            state = self.get(db, session_id)
        if kind in {"scene", "sprite"}:
            record = next(item for item in state["scenes"] if item["id"] == asset_id)
            if kind == "sprite":
                record = next(item for item in record.get("sprites", []) if item["id"] == version)
            return "image/png", Path(self.reference(state, record)["path"]).read_bytes()
        if version != str(state["version"]):
            raise Conflict("This session changed in another editor. Reload the saved state.")
        mask = state["masks"][asset_id]
        image = raster.load_native(self.reference(state, mask)["path"])
        return "application/octet-stream", overlay(image, mask["format"])

    def edit(self, session_id, edit):
        with self.transaction(writing=True) as db:
            state = self.get(db, session_id)
            operation_id = edit["operation_id"]
            if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 64:
                raise ValueError("Invalid operation ID")
            if operation_id == state.get("last_operation"):
                return self.public(state)
            if type(edit["version"]) is not int or edit["version"] != state["version"]:
                raise Conflict("This session changed in another editor. Reload the saved state.")
            kind = edit["action"]
            cursor = state["cursor"]
            history = state["history"]
            if kind in {"stroke", "move"}:
                target = "mask_id" if kind == "stroke" else "sprite_id"
                entry = {"scene_id": edit["scene_id"], target: edit[target]}
            elif kind == "undo" and cursor > 0:
                entry = history[cursor - 1]
            elif kind == "redo" and cursor < len(history):
                entry = history[cursor]
            else:
                raise ValueError("No such composition action is available")

            scene = next((s for s in state["scenes"] if s["id"] == entry["scene_id"]), None)
            if scene is None:
                raise ValueError("Scene is outside the session")
            if "sprite_id" in entry:
                sprite = next((s for s in scene.get("sprites", []) if s["id"] == entry["sprite_id"]), None)
                if sprite is None:
                    raise ValueError("Sprite is outside the selected scene")
                if kind == "move":
                    position = pixel_offset(edit["offset"])
                    if position == sprite["offset"]:
                        return self.public(state)
                    entry.update(before=sprite["offset"], after=position)
                sprite["offset"] = entry["before" if kind == "undo" else "after"]
            else:
                self.edit_mask(db, state, scene, entry, edit)

            if kind in {"stroke", "move"}:
                state["history"] = history[:cursor] + [entry]
            cursor += -1 if kind == "undo" else 1
            last_edit = {key: entry[key] for key in ("scene_id", "mask_id", "sprite_id") if key in entry}
            state.update(cursor=cursor, version=state["version"] + 1, updated=storage.now(),
                         last_operation=operation_id, last_edit=last_edit)
            db.execute("UPDATE sessions SET state = ? WHERE id = ?", (json.dumps(state), session_id))
            return self.public(state)

    def edit_mask(self, db, state, scene, entry, edit):
        mask_id = entry["mask_id"]
        if not any(mask["id"] == mask_id for mask in scene["masks"]):
            raise ValueError("Mask is outside the selected scene")
        mask = state["masks"][mask_id]
        try:
            matches_source = storage.sha(mask["source"]) == mask["origin_sha256"]
        except FileNotFoundError:
            matches_source = False
        if not matches_source or self.head(db, mask["asset"]) != mask["head"]:
            raise Conflict("This mask changed outside the session. Start a fresh session with the current mask.")

        kind = edit["action"]
        if kind == "stroke":
            before = {key: mask[key] for key in ("file", "sha256")}
            source = Path(self.reference(state, mask)["path"])
            image = raster.load_native(source)
            paint(image, mask["format"], edit["runs"], edit["paint"])
            stream = BytesIO()
            image.save(stream, format="PNG")
            content = stream.getvalue()
            digest = hashlib.sha256(content).hexdigest()
            relative = f"masks/{mask_id}/{digest}.png"
            destination = storage.local(self.root / state["session_id"], relative)
            if not destination.exists():
                _write_files([(destination, content)], source, overwrite=False)
            elif storage.sha(destination) != digest:
                raise OSError("Existing mask version has changed on disk")
            entry.update(before=before, after={"file": relative, "sha256": digest})

        mask.update(entry["before" if kind == "undo" else "after"], head=mask["head"] + 1)
        db.execute("INSERT OR REPLACE INTO mask_heads VALUES (?, ?)", (mask["asset"], mask["head"]))
