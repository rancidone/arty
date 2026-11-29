"use strict";

const byId = id => document.getElementById(id);
const viewport = byId("viewport");
const stage = byId("stage");
const sceneImage = byId("scene");
const overlayStack = byId("overlays");
const spritePixels = byId("sprite-pixels");
const spriteContext = spritePixels.getContext("2d");
const scratch = document.createElement("canvas");
const scratchContext = scratch.getContext("2d");
const cursor = byId("cursor");
const brush = byId("brush");
const zoomLevels = [0.0625, 0.125, 0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64];
const colors = [[83, 222, 210], [255, 172, 93], [192, 149, 255], [131, 207, 111]];
const selections = new Map();
const layers = new Map();
const spriteImages = new Map();
const tools = ["move", "paint", "erase", "pan"];
const directions = {arrowleft: [-1, 0], arrowright: [1, 0], arrowup: [0, -1], arrowdown: [0, 1]};
const offsetLimit = 16_000_000;
let state, scene, mask, sprite, pending, gesture;
let x = 0, y = 0, zoom = 1;
let tool = "paint";
let space = false;
let busy = false;
let closed = false;
let preview = false;
let compositeFrame;

async function api(resource, payload) {
  const options = payload === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload),
  };
  const response = await fetch(resource, options);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.error || `Request failed (${response.status})`);
  }
  return response;
}

function showStatus(message, kind = "") {
  byId("status").textContent = message;
  byId("status").dataset.kind = kind;
}

function saved() {
  const time = new Date(state.updated).toLocaleTimeString();
  showStatus(`Saved · ${time}`, "saved");
  byId("reload").hidden = true;
}

function controls() {
  const locked = busy || !!pending || closed;
  const editing = locked || !!gesture;
  byId("undo").disabled = editing || !state?.can_undo;
  byId("redo").disabled = editing || !state?.can_redo;
  byId("close").disabled = editing || !state;
  byId("stop").disabled = editing || !state;
  byId("retry").hidden = !pending || busy;
  byId("reload").disabled = busy;
  for (const item of document.querySelectorAll(".asset-list button, .asset-list input")) {
    item.disabled = editing;
  }
  for (const name of tools) {
    byId(name).setAttribute("aria-pressed", String(tool === name));
    byId(name).disabled = !!gesture;
  }
  byId("move").disabled ||= !sprite;
  byId("paint").disabled ||= !mask || preview;
  byId("erase").disabled ||= !mask || preview;
  byId("preview").disabled = !scene || !!gesture;
  byId("preview").setAttribute("aria-pressed", String(preview));
  brush.disabled = !!gesture || !mask || preview;
  const editingMode = tool === "move" ? (sprite ? "move" : "") : (mask && !preview ? "paint" : "");
  viewport.dataset.mode = gesture?.pan ? "panning" : space || tool === "pan" ? "pan" : locked ? "" : editingMode;
  overlayStack.hidden = preview;
  byId("sprite-bounds").hidden = preview || tool !== "move" || !sprite;
}

function selectButton(name, selected, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = name;
  button.title = name;
  if (selected) button.setAttribute("aria-current", "true");
  button.addEventListener("click", action);
  return button;
}

function renderLists() {
  byId("scenes").replaceChildren(...state.scenes.map(item =>
    selectButton(item.label, item.id === scene.id, () => changeView(item.id))));
  byId("sprite-section").hidden = !scene.sprites.length;
  byId("sprites").replaceChildren(...scene.sprites.map(item =>
    selectButton(item.label, item.id === sprite?.id, () => {
      setTool("move");
      changeView(scene.id, undefined, item.id);
    })));
  showSpritePosition();
  byId("masks").replaceChildren(...scene.masks.map(item => {
    const row = document.createElement("div");
    row.className = "asset-row";
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = selections.get(scene.id).visible.has(item.id);
    toggle.setAttribute("aria-label", `Show ${item.label} overlay`);
    toggle.title = `Show ${item.label} overlay`;
    toggle.addEventListener("change", () => {
      const {visible} = selections.get(scene.id);
      if (toggle.checked) visible.add(item.id);
      else visible.delete(item.id);
      refreshView();
    });
    row.append(selectButton(item.label, item.id === mask?.id, () => {
      selections.get(scene.id).visible.add(item.id);
      changeView(scene.id, item.id);
    }), toggle);
    return row;
  }));
  byId("mask-info").textContent = mask
    ? (mask.format === "alpha" ? "Paint makes pixels transparent." : "Paint selects white pixels.")
    : "No masks for this scene.";
  controls();
}

async function view(sceneId, maskId, spriteId) {
  const previousId = scene?.id;
  scene = state.scenes.find(item => item.id === sceneId) || state.scenes[0];
  if (!selections.has(scene.id)) {
    const first = scene.masks[0]?.id;
    selections.set(scene.id, {selected: first, sprite: scene.sprites[0]?.id,
                             visible: new Set(first === undefined ? [] : [first])});
  }
  const selection = selections.get(scene.id);
  mask = scene.masks.find(item => item.id === (maskId ?? selection.selected));
  selection.selected = mask?.id;
  if (maskId !== undefined && mask) selection.visible.add(mask.id);
  sprite = scene.sprites.find(item => item.id === (spriteId ?? selection.sprite));
  selection.sprite = sprite?.id;
  if (tool === "move" && !sprite) tool = mask && !preview ? "paint" : "pan";
  if (!mask && (tool === "paint" || tool === "erase")) tool = sprite ? "move" : "pan";

  const [width, height] = scene.size;
  const url = `scene/${scene.id}`;
  if (sceneImage.getAttribute("src") !== url) {
    sceneImage.src = url;
    sceneImage.alt = scene.label;
  }
  stage.style.width = `${width}px`;
  stage.style.height = `${height}px`;
  byId("dimensions").textContent = `${width} × ${height} px`;
  if (previousId !== scene.id) {
    layers.clear();
    spriteImages.clear();
    overlayStack.replaceChildren();
    spritePixels.width = width;
    spritePixels.height = height;
    fit();
  }
  spritePixels.hidden = !scene.sprites.length;
  renderLists();
  const linked = new Set(scene.sprites.map(item => item.mask_id));
  const needed = scene.masks.filter(item => linked.has(item.id) || selection.visible.has(item.id) || item.id === mask?.id);
  for (const [id, layer] of layers) {
    if (!needed.some(item => item.id === id && item.sha256 === layer.hash)) {
      layer.canvas.remove();
      layers.delete(id);
    }
  }
  await Promise.all(needed.map(async item => {
    if (!layers.has(item.id)) {
      const response = await api(`mask/${item.id}/${state.version}`);
      const values = new Uint8Array(await response.arrayBuffer());
      if (values.length !== width * height) throw new Error("Mask dimensions do not match the scene");
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      const context = canvas.getContext("2d");
      const color = colors[scene.masks.indexOf(item) % colors.length];
      const image = context.createImageData(width, height);
      const coverage = linked.has(item.id) ? document.createElement("canvas") : null;
      if (coverage) {
        coverage.width = width;
        coverage.height = height;
      }
      const coverageContext = coverage?.getContext("2d");
      const coverageImage = coverageContext?.createImageData(width, height);
      for (let i = 0; i < values.length; i++) {
        if (values[i]) {
          const offset = i * 4;
          image.data.set(color, offset);
          image.data[offset + 3] = Math.round(values[i] * 0.42);
          if (coverageImage) coverageImage.data[offset + 3] = values[i];
        }
      }
      context.putImageData(image, 0, 0);
      if (coverageImage) coverageContext.putImageData(coverageImage, 0, 0);
      layers.set(item.id, {canvas, context, coverage, coverageContext, values, color, hash: item.sha256});
    }
  }));
  overlayStack.replaceChildren(...needed.map(item => {
    const {canvas} = layers.get(item.id);
    canvas.hidden = !selection.visible.has(item.id);
    return canvas;
  }));
  await Promise.all(scene.sprites.map(async item => {
    if (!spriteImages.has(item.id)) {
      const image = new Image();
      image.src = `sprite/${scene.id}/${item.id}`;
      await image.decode();
      spriteImages.set(item.id, image);
    }
  }));
  drawComposite();
}

async function refreshView(sceneId = scene.id, maskId, spriteId) {
  await run(async () => {
    await view(sceneId, maskId, spriteId);
    saved();
  });
}

function changeView(sceneId, maskId, spriteId) {
  sessionStorage.setItem(`arty-composition:${state.session_id}`, sceneId);
  refreshView(sceneId, maskId, spriteId);
}

async function run(action) {
  if (busy || closed) return;
  busy = true;
  controls();
  try {
    await action();
  } catch (error) {
    showStatus(error.message, "error");
    byId("reload").hidden = false;
  } finally {
    busy = false;
    controls();
  }
}

function reload() {
  run(async () => {
    const response = await api("state");
    state = await response.json();
    pending = undefined;
    layers.clear();
    overlayStack.replaceChildren();
    byId("workspace").hidden = false;
    const sceneId = scene?.id ?? sessionStorage.getItem(`arty-composition:${state.session_id}`);
    await view(sceneId);
    saved();
  });
}

function redraw() {
  stage.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px) scale(${zoom})`;
  byId("zoom").value = `${Math.round(zoom * 100)}%`;
  cursor.hidden = true;
  byId("sprite-bounds").style.setProperty("--guide-width", `${1 / zoom}px`);
}

function showSpritePosition(offset = sprite?.offset) {
  if (!sprite) return;
  const [left, top] = offset;
  const [width, height] = sprite.size;
  const linkedMask = scene.masks.find(item => item.id === sprite.mask_id);
  byId("sprite-info").textContent = `X ${left} · Y ${top}${linkedMask ? ` · Mask: ${linkedMask.label}` : ""}`;
  const bounds = byId("sprite-bounds");
  bounds.style.left = `${left}px`;
  bounds.style.top = `${top}px`;
  bounds.style.width = `${width}px`;
  bounds.style.height = `${height}px`;
}

function drawComposite() {
  if (compositeFrame !== undefined) cancelAnimationFrame(compositeFrame);
  compositeFrame = undefined;
  const [width, height] = scene.size;
  spriteContext.clearRect(0, 0, width, height);
  for (const item of scene.sprites) {
    const [left, top] = item.id === sprite?.id
      ? (gesture?.placement?.offset ?? (pending?.action === "move" ? pending.offset : item.offset))
      : item.offset;
    const image = spriteImages.get(item.id);
    if (!image) continue;
    const coverage = layers.get(item.mask_id)?.coverage;
    if (!coverage) {
      if (item.mask_id === null) spriteContext.drawImage(image, left, top);
      continue;
    }
    const dx = Math.max(left, 0);
    const dy = Math.max(top, 0);
    const w = Math.min(left + item.size[0], width) - dx;
    const h = Math.min(top + item.size[1], height) - dy;
    if (w <= 0 || h <= 0) continue;
    if (scratch.width !== w || scratch.height !== h) {
      scratch.width = w;
      scratch.height = h;
    }
    scratchContext.clearRect(0, 0, w, h);
    scratchContext.drawImage(image, dx - left, dy - top, w, h, 0, 0, w, h);
    scratchContext.globalCompositeOperation = "destination-in";
    scratchContext.drawImage(coverage, dx, dy, w, h, 0, 0, w, h);
    scratchContext.globalCompositeOperation = "source-over";
    spriteContext.drawImage(scratch, dx, dy);
  }
}

function fit() {
  if (!scene) return;
  const [width, height] = scene.size;
  const ratio = Math.min((viewport.clientWidth - 24) / width, (viewport.clientHeight - 24) / height, 8);
  zoom = zoomLevels.findLast(level => level <= ratio) || Math.max(ratio, 0.001);
  x = (viewport.clientWidth - width * zoom) / 2;
  y = (viewport.clientHeight - height * zoom) / 2;
  redraw();
}

function zoomAt(direction, px = viewport.clientWidth / 2, py = viewport.clientHeight / 2) {
  if (!scene || gesture) return;
  const next = direction > 0 ? zoomLevels.find(level => level > zoom) : zoomLevels.findLast(level => level < zoom);
  if (next === undefined) return;
  x = px - (px - Math.round(x)) * next / zoom;
  y = py - (py - Math.round(y)) * next / zoom;
  zoom = next;
  redraw();
}

function pointerPosition(event) {
  const rect = viewport.getBoundingClientRect();
  return [event.clientX - rect.left, event.clientY - rect.top];
}

function pixel(event) {
  const [px, py] = pointerPosition(event);
  return [Math.floor((px - Math.round(x)) / zoom), Math.floor((py - Math.round(y)) / zoom)];
}

function inScene([px, py]) {
  return px >= 0 && py >= 0 && px < scene.size[0] && py < scene.size[1];
}

function brushBounds(px, py, size) {
  const offset = Math.floor((size - 1) / 2);
  return [px - offset, py - offset, size];
}

function showPointer(event) {
  const point = pixel(event);
  const inside = inScene(point);
  byId("coords").textContent = inside ? `${point[0]}, ${point[1]}` : "";
  cursor.hidden = !inside || viewport.dataset.mode !== "paint" || zoom < 2;
  if (!cursor.hidden) {
    const [left, top, size] = brushBounds(...point, Number(brush.value));
    cursor.style.left = `${Math.round(x) + left * zoom}px`;
    cursor.style.top = `${Math.round(y) + top * zoom}px`;
    cursor.style.width = cursor.style.height = `${size * zoom}px`;
  }
}

function setPixel(layer, index, value) {
  const width = scene.size[0];
  const px = index % width;
  const py = Math.floor(index / width);
  layer.values[index] = value;
  layer.context.clearRect(px, py, 1, 1);
  if (value) {
    layer.context.fillStyle = `rgba(${layer.color.join(",")},${Math.round(value * 0.42) / 255})`;
    layer.context.fillRect(px, py, 1, 1);
  }
  if (layer.coverageContext) {
    layer.coverageContext.clearRect(px, py, 1, 1);
    if (value) {
      layer.coverageContext.fillStyle = `rgba(0,0,0,${value / 255})`;
      layer.coverageContext.fillRect(px, py, 1, 1);
    }
    if (compositeFrame === undefined) compositeFrame = requestAnimationFrame(drawComposite);
  }
}

function stamp(px, py) {
  const [left, top, size] = brushBounds(px, py, gesture.size);
  const [width, height] = scene.size;
  const {layer, changed, value} = gesture;
  for (let row = Math.max(0, top); row < Math.min(top + size, height); row++) {
    for (let col = Math.max(0, left); col < Math.min(left + size, width); col++) {
      const index = row * width + col;
      if (layer.values[index] === value) continue;
      changed.set(index, layer.values[index]);
      setPixel(layer, index, value);
    }
  }
}

function drawTo(point) {
  if (!inScene(point)) {
    gesture.last = undefined;
    return;
  }
  let [px, py] = gesture.last || point;
  const [nextX, nextY] = point;
  const dx = Math.abs(nextX - px);
  const dy = -Math.abs(nextY - py);
  const sx = px < nextX ? 1 : -1;
  const sy = py < nextY ? 1 : -1;
  let error = dx + dy;
  while (true) {
    stamp(px, py);
    if (px === nextX && py === nextY) break;
    const twice = error * 2;
    if (twice >= dy) { error += dy; px += sx; }
    if (twice <= dx) { error += dx; py += sy; }
  }
  gesture.last = point;
}

function begin(event) {
  if (!scene || gesture || ![0, 1].includes(event.button)) return;
  const pan = event.button === 1 || tool === "pan" || space;
  const point = pixel(event);
  const layer = layers.get(mask?.id);
  const moving = tool === "move";
  if (!pan && (busy || pending || !inScene(point) || (moving ? !sprite : preview || !layer))) return;
  viewport.setPointerCapture(event.pointerId);
  if (pan) {
    const [px, py] = pointerPosition(event);
    gesture = {id: event.pointerId, pan, startX: px - x, startY: py - y};
  } else if (moving) {
    gesture = {id: event.pointerId, placement: {origin: point, offset: sprite.offset}};
  } else {
    const selection = selections.get(scene.id);
    if (!selection.visible.has(mask.id)) {
      selection.visible.add(mask.id);
      layer.canvas.hidden = false;
      renderLists();
    }
    gesture = {id: event.pointerId, pan, layer, changed: new Map(), size: Number(brush.value),
               value: tool === "paint" ? 255 : 0};
    drawTo(point);
  }
  controls();
  event.preventDefault();
}

function move(event) {
  if (!scene) return;
  if (event.pointerId === gesture?.id) {
    if (gesture.pan) {
      const [px, py] = pointerPosition(event);
      x = px - gesture.startX;
      y = py - gesture.startY;
      redraw();
    } else if (gesture.placement) {
      dragSprite(pixel(event));
    } else {
      const samples = event.getCoalescedEvents?.() || [];
      for (const sample of samples.length ? samples : [event]) drawTo(pixel(sample));
    }
  }
  showPointer(event);
}

function finish(event, cancelled = false) {
  if (event.pointerId !== gesture?.id) return;
  if (gesture.placement) {
    if (!cancelled) dragSprite(pixel(event));
    const {offset} = gesture.placement;
    gesture = undefined;
    controls();
    if (cancelled) {
      showSpritePosition();
      drawComposite();
    } else {
      commitPlacement(offset);
    }
    return;
  }
  if (!cancelled && !gesture.pan) drawTo(pixel(event));
  const {pan, value, changed, layer} = gesture;
  gesture = undefined;
  controls();
  if (pan || !changed.size) return;
  if (cancelled) {
    for (const [index, original] of changed) setPixel(layer, index, original);
    return;
  }
  const runs = [];
  for (const index of Array.from(changed.keys()).sort((a, b) => a - b)) {
    const last = runs.at(-1);
    if (last && index === last[0] + last[1]) last[1]++;
    else runs.push([index, 1]);
  }
  queue("stroke", {scene_id: scene.id, mask_id: mask.id, paint: value === 255, runs});
}

function shifted(offset, dx, dy) {
  return [offset[0] + dx, offset[1] + dy].map(n => Math.max(-offsetLimit, Math.min(offsetLimit, n)));
}

function dragSprite([px, py]) {
  const [startX, startY] = gesture.placement.origin;
  gesture.placement.offset = shifted(sprite.offset, px - startX, py - startY);
  showSpritePosition(gesture.placement.offset);
  drawComposite();
}

function commitPlacement(offset) {
  if (offset.every((value, axis) => value === sprite.offset[axis])) return;
  queue("move", {scene_id: scene.id, sprite_id: sprite.id, offset});
  showSpritePosition(offset);
  drawComposite();
}

function queue(action, details = {}) {
  if (busy || pending || !state || closed) return;
  pending = {action, ...details, version: state.version, operation_id: crypto.randomUUID()};
  save();
}

function save() {
  run(async () => {
    showStatus("Saving…");
    let response;
    try {
      response = await api("edit", pending);
      state = await response.json();
    } catch (error) {
      throw new Error(`Save failed · ${error.message}`);
    }
    const action = pending.action;
    pending = undefined;
    if (action === "stroke") {
      const {mask_id} = state.last_edit;
      const updated = state.scenes.find(item => item.id === scene.id).masks.find(item => item.id === mask_id);
      layers.get(mask_id).hash = updated.sha256;
      await view(scene.id);
    } else {
      const {scene_id, mask_id, sprite_id} = state.last_edit;
      await view(scene_id, mask_id, sprite_id);
    }
    saved();
  });
}

function shut(resource) {
  run(async () => {
    await api(resource, {});
    closed = true;
    byId("workspace").hidden = true;
    byId("reload").hidden = true;
    showStatus(resource === "stop" ? "Editor stopped. Saved work is available through Arty."
      : "Session closed. Saved work is available through Arty.", "saved");
  });
}

function setTool(name) {
  if (byId(name).disabled) return;
  tool = name;
  cursor.hidden = true;
  controls();
}

function togglePreview() {
  if (!scene || gesture) return;
  preview = !preview;
  cursor.hidden = true;
  controls();
}

for (const name of tools) byId(name).onclick = () => setTool(name);
byId("preview").onclick = togglePreview;
brush.oninput = () => { byId("brush-size").value = `${brush.value} px`; cursor.hidden = true; };
byId("undo").onclick = () => queue("undo");
byId("redo").onclick = () => queue("redo");
byId("retry").onclick = save;
byId("reload").onclick = reload;
byId("close").onclick = () => shut("close");
byId("stop").onclick = () => shut("stop");
byId("fit").onclick = () => { if (!gesture) fit(); };
byId("zoom-out").onclick = () => zoomAt(-1);
byId("zoom-in").onclick = () => zoomAt(1);
viewport.addEventListener("wheel", event => {
  event.preventDefault();
  if (event.deltaY) zoomAt(-Math.sign(event.deltaY), ...pointerPosition(event));
}, {passive: false});
viewport.addEventListener("pointerdown", begin);
viewport.addEventListener("pointermove", move);
viewport.addEventListener("pointerup", event => finish(event));
viewport.addEventListener("pointercancel", event => finish(event, true));
viewport.addEventListener("lostpointercapture", event => finish(event, true));
viewport.addEventListener("pointerleave", () => { cursor.hidden = true; byId("coords").textContent = ""; });

window.addEventListener("keydown", event => {
  const key = event.key.toLowerCase();
  if ((event.ctrlKey || event.metaKey) && (key === "z" || key === "y")) {
    event.preventDefault();
    const redo = key === "y" || event.shiftKey;
    if (!byId(redo ? "redo" : "undo").disabled) queue(redo ? "redo" : "undo");
  } else if (!event.ctrlKey && !event.metaKey && !event.altKey && !event.target.closest("input")) {
    if (tool === "move" && sprite && !gesture && !busy && !pending && !closed && directions[key]) {
      event.preventDefault();
      const [dx, dy] = directions[key];
      const step = event.shiftKey ? 10 : 1;
      commitPlacement(shifted(sprite.offset, dx * step, dy * step));
    } else if (key === " " && !event.target.closest("button")) {
      event.preventDefault();
      space = true;
      controls();
    } else if (key === "b") setTool("paint");
    else if (key === "e") setTool("erase");
    else if (key === "h") setTool("pan");
    else if (key === "v") setTool("move");
    else if (key === "p") togglePreview();
  }
});
window.addEventListener("keyup", event => {
  if (event.key === " ") { space = false; controls(); }
});
window.addEventListener("blur", () => { space = false; controls(); });
window.addEventListener("beforeunload", event => {
  if (pending || gesture?.changed?.size || gesture?.placement) {
    event.preventDefault();
    event.returnValue = true;
  }
});

reload();
