"""Composition storage, stroke history, and concurrent edit protection."""
from pathlib import Path

from PIL import Image
import pytest

from art_pipeline import composition, raster, storage


def spec(scene, *masks):
    return {"path": scene, "label": None, "masks": [
        {"path": path, "format": kind, "label": None} for path, kind in masks
    ]}


def mask_ref(state):
    return state["scenes"][0]["masks"][0]


def test_failed_write_retry_and_persistent_history(tmp_path, monkeypatch):
    scene = tmp_path / "scene.png"
    mask = tmp_path / "mask.png"
    Image.new("RGBA", (3, 2), "navy").save(scene)
    Image.new("RGBA", (3, 2), (70, 80, 90, 123)).save(mask)
    source_hash = storage.sha(mask)
    root = tmp_path / "data"
    store = composition.CompositionStore(root)
    initial = store.create([spec(scene, (mask, "alpha"))])
    session = initial["session_id"]
    stroke = {"action": "stroke", "scene_id": "0", "mask_id": "0", "runs": [[2, 2]],
              "paint": True, "version": 0, "operation_id": "first-stroke"}
    with monkeypatch.context() as mp:
        def fail(*args, **kwargs):
            raise OSError("test write failure")
        mp.setattr(composition, "_write_files", fail)
        with pytest.raises(OSError, match="test write failure"):
            store.edit(session, stroke)
        assert store.status(session) == initial

    painted = store.edit(session, stroke)
    assert painted["can_undo"] and not painted["can_redo"]
    assert store.edit(session, stroke) == painted  # An acknowledged retry is safe.
    after_path = Path(mask_ref(painted)["path"])
    assert after_path.is_file()
    after = raster.load_native(after_path)
    assert after.mode == "RGBA" and after.size == (3, 2)
    assert after.getpixel((2, 0)) == after.getpixel((0, 1)) == (70, 80, 90, 0)
    assert after.getpixel((1, 1)) == (70, 80, 90, 123)

    store = composition.CompositionStore(root)
    assert store.status(session) == painted
    undone = store.edit(session, {"action": "undo", "version": 1, "operation_id": "undo"})
    assert mask_ref(undone)["sha256"] == source_hash and undone["can_redo"]
    assert not undone["can_undo"]
    redone = store.edit(session, {"action": "redo", "version": 2, "operation_id": "redo"})
    assert mask_ref(redone) == mask_ref(painted)
    assert storage.sha(mask) == source_hash
    with pytest.raises(composition.Conflict, match="another editor"):
        store.edit(session, stroke)


@pytest.mark.parametrize("mode", ["1", "L", "LA", "RGB", "RGBA"])
def test_binary_png_mode_preserved(tmp_path, mode):
    scene = tmp_path / "scene.png"
    mask = tmp_path / "mask.png"
    Image.new("RGB", (2, 1), "red").save(scene)
    Image.new("RGB", (2, 1), "black").convert(mode).save(mask)
    store = composition.CompositionStore(tmp_path / "data")
    state = store.create([spec(scene, (mask, "auto"))])
    assert mask_ref(state)["format"] == "binary"
    state = store.edit(state["session_id"], {
        "action": "stroke", "scene_id": "0", "mask_id": "0", "paint": True,
        "runs": [[1, 1]], "version": 0, "operation_id": "stroke",
    })
    output = raster.load_native(mask_ref(state)["path"])
    assert output.mode == mode
    assert output.convert("L").tobytes() == bytes([0, 255])


def test_session_scope_and_shared_mask_heads(tmp_path):
    scene = tmp_path / "scene.png"
    other_scene = tmp_path / "other.png"
    mask = tmp_path / "mask.png"
    other_mask = tmp_path / "other-mask.png"
    for path in [scene, other_scene, mask, other_mask]:
        Image.new("L", (2, 2)).save(path)
    root = tmp_path / "data"
    store = composition.CompositionStore(root)
    first = store.create([spec(scene, (mask, "binary"))])
    second = composition.CompositionStore(root).create([spec(other_scene, (mask, "auto"))])
    fresh = store.create([spec(other_scene, (other_mask, "binary"))])
    assert [s["input"] for s in fresh["scenes"]] == [str(other_scene)]
    assert not fresh["can_undo"] and not fresh["can_redo"]
    stroke = {"action": "stroke", "scene_id": "0", "mask_id": "0", "runs": [[0, 1]],
              "paint": True, "version": 0, "operation_id": "paint"}
    with pytest.raises(ValueError, match="outside the selected scene"):
        store.edit(fresh["session_id"], {**stroke, "mask_id": "1"})
    saved = store.edit(first["session_id"], stroke)
    assert not store.status(second["session_id"])["can_undo"]
    with pytest.raises(composition.Conflict, match="outside the session"):
        store.edit(second["session_id"], stroke)

    derived = store.create([spec(scene, (Path(mask_ref(saved)["path"]), "auto"))])
    store.edit(derived["session_id"], {**stroke, "paint": False})
    with pytest.raises(composition.Conflict, match="outside the session"):
        store.edit(first["session_id"], {"action": "undo", "version": 1, "operation_id": "undo"})


def test_mask_alignment_validated_before_session_is_published(tmp_path):
    scene = tmp_path / "scene.png"
    mask = tmp_path / "mask.png"
    Image.new("RGB", (2, 2)).save(scene)
    Image.new("L", (1, 2)).save(mask)
    store = composition.CompositionStore(tmp_path / "data")
    with pytest.raises(ValueError, match="dimensions must match"):
        store.create([spec(scene, (mask, "binary"))])
    assert not any(path.is_dir() for path in store.root.iterdir())


def test_sprite_placement_shares_mask_history(tmp_path):
    scene, mask, sprite = [tmp_path / name for name in ("scene.png", "mask.png", "sprite.png")]
    Image.new("RGBA", (5, 5), "blue").save(scene)
    Image.new("L", (5, 5)).save(mask)
    Image.new("RGBA", (2, 3), "red").save(sprite)
    root = tmp_path / "data"
    store = composition.CompositionStore(root)
    initial = store.create([{
        **spec(scene, (mask, "binary")),
        "sprites": [{"path": sprite, "mask": mask, "offset": (-1, 2)}],
    }])
    session = initial["session_id"]
    source = initial["scenes"][0]["sprites"][0]
    assert source["size"] == [2, 3] and source["mask_id"] == mask_ref(initial)["id"]
    assert store.asset(session, "sprite", "0", "0") == ("image/png", sprite.read_bytes())

    def edit(action, version, **fields):
        return store.edit(session, {"action": action, "version": version,
                                    "operation_id": f"edit-{version}", **fields})

    move = {"scene_id": "0", "sprite_id": "0", "offset": [2, -1]}
    with pytest.raises(ValueError, match="integer pixel coordinates"):
        edit("move", 0, **{**move, "offset": [1.5, 2]})
    with pytest.raises(ValueError, match="Sprite is outside"):
        edit("move", 0, **{**move, "sprite_id": "1"})
    moved = edit("move", 0, **move)
    assert moved["scenes"][0]["sprites"][0] == {**source, "offset": [2, -1]}
    with pytest.raises(composition.Conflict):
        store.edit(session, {"action": "move", "version": 0, "operation_id": "other-tab", **move})
    painted = edit("stroke", 1, scene_id="0", mask_id="0", paint=True, runs=[[0, 1]])
    assert mask_ref(painted) != mask_ref(initial)
    store = composition.CompositionStore(root)
    assert store.status(session) == painted
    assert mask_ref(edit("undo", 2)) == mask_ref(initial)
    undone = edit("undo", 3)
    assert undone["scenes"][0]["sprites"][0] == source
    assert undone["last_edit"] == {"scene_id": "0", "sprite_id": "0"}
    assert edit("redo", 4)["scenes"][0]["sprites"][0]["offset"] == [2, -1]


def test_sprite_only_scene_and_invalid_mask_link(tmp_path):
    image, other = [tmp_path / name for name in ("scene.png", "other.png")]
    Image.new("RGBA", (2, 2)).save(image)
    Image.new("L", (2, 2)).save(other)
    store = composition.CompositionStore(tmp_path / "data")
    with pytest.raises(ValueError, match="mapped to its scene"):
        store.create([{**spec(image), "sprites": [{"path": image, "mask": other}]}])
    state = store.create([{**spec(image), "sprites": [{"path": image}]}])
    assert state["scenes"][0]["sprites"][0]["mask_id"] is None
