"""Paste an image into a console words box.

The box shows only the typed words and a thumbnail for each image. The box value still ends with one
"Image: <path>" line for each image, so each send button and each saved draft takes the image with the words.
"""
from __future__ import annotations

import json

from scripts.review_links import new_item_dialog

PATH = "/console/pasted-image"
PICTURE_PATH = "/console/save-picture"
ATTRIBUTE = "data-paste-image"
LINE_PREFIX = "Image: "

STYLE = "<style>" + new_item_dialog.PASTE_IMAGE_PREVIEW_STYLE + """
[data-paste-sending]{display:none!important}
.paste-image-previews{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.paste-image-previews[hidden]{display:none}
.paste-image-preview[data-upload=failed]{outline:2px solid var(--error,#ef7372)}
.paste-image-preview a{display:block}
.paste-image-preview a img{display:block;height:56px;max-width:120px;object-fit:cover;
 border:1px solid var(--line,#555);border-radius:6px}
.paste-image-status{margin:4px 0;font-size:13px;color:var(--ink-2,inherit)}
.paste-image-status:empty{display:none}
</style>"""

_SCRIPT = r"""<script>(() => {
if (window.pasteImageReady) return;
window.pasteImageReady = true;
const {path: PATH, prefix: PREFIX, imageBytes: LIMIT, types: TYPES} = __SETTINGS__;
const NAME = /\/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$/;
const BOX = 'textarea[__ATTRIBUTE__]';
const parts = new WeakMap();
const shown = new Set();
// The box keeps its image paths here, out of the words that it shows (List 2553).
// Its value is the shown words and one image line for each path, so the page code reads and writes both.
const images = new WeakMap();
const marked = box => box instanceof HTMLTextAreaElement && box.hasAttribute('__ATTRIBUTE__');
const nativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
function imageLine(line) {
 return line.startsWith(PREFIX) && NAME.test(line.slice(PREFIX.length).trim());
}
function withImages(words, paths) {
 if (!paths.length) return words;
 const lead = words && !words.endsWith('\n') ? '\n' : '';
 return words + lead + paths.map(path => PREFIX + path).join('\n') + '\n';
}
function storeValue(box, text) {
 const lines = String(text).split('\n'), paths = lines.filter(imageLine).map(line => line.slice(PREFIX.length).trim());
 images.set(box, paths);
 // The image lines end the value, so the words lose the line break before them.
 const words = lines.filter(line => !imageLine(line)).join('\n');
 nativeValue.set.call(box, paths.length ? words.replace(/\n+$/, '') : words);
}
Object.defineProperty(HTMLTextAreaElement.prototype, 'value', {
 configurable: true, enumerable: nativeValue.enumerable,
 get() {
  const words = nativeValue.get.call(this);
  return marked(this) ? withImages(words, images.get(this) || []) : words;
 },
 set(text) {
  if (!marked(this)) { nativeValue.set.call(this, text); return; }
  if (text === '') {
   for (const tile of unsaved(this)) uploads.get(tile).discard();
  }
  storeValue(this, text);
  preview(this);
 },
});
// Keep the submitter so the normal form handler sends the same action after the upload.
const uploads = new WeakMap();
function unsaved(box) {
 const found = parts.get(box);
 if (!found) return [];
 return [...found.previews.querySelectorAll('[data-upload]'), ...found.errors.children].filter(tile => uploads.has(tile));
}
document.hasUnresolvedImagePaste = box => box ? unsaved(box).length > 0 :
 [...document.querySelectorAll(BOX)].some(field => unsaved(field).length);
window.deferPasteSend = (form, send) => {
 const tiles = [...form.querySelectorAll('[data-upload]')].filter(tile => uploads.has(tile));
 if (!tiles.length) return false;
 const card = form.closest('[data-list-item]') || form;
 if (card.hasAttribute('data-paste-sending') || tiles.some(tile => tile.dataset.upload === 'failed')) return true;
 card.setAttribute('data-paste-sending', '');
 Promise.all(tiles.map(tile => uploads.get(tile).saved)).then(() => {
  card.removeAttribute('data-paste-sending');
  if (form.isConnected && !window.deferPasteSend(form, send)) send();
 });
 return true;
};
document.addEventListener('submit', event => {
 const form = event.target, button = event.submitter;
 if (!window.deferPasteSend(form, () => {
  if (!button || button.form === form) form.requestSubmit(button);
 })) return;
 event.preventDefault();
 event.stopImmediatePropagation();
}, true);
// A form read takes the box value with its image lines.
document.addEventListener('formdata', event => {
 for (const box of event.target.querySelectorAll('textarea[__ATTRIBUTE__][name]'))
  if (!box.disabled && images.get(box)?.length) event.formData.set(box.name, box.value);
}, true);
// A box that the server drew with image lines shows only its words.
function adopt(root) {
 for (const box of root.querySelectorAll?.('textarea[__ATTRIBUTE__]') || [])
  if (!images.has(box)) { storeValue(box, nativeValue.get.call(box)); preview(box); }
}
new MutationObserver(records => {
 for (const record of records) {
  for (const node of record.removedNodes) {
   if (node.nodeType !== 1 || node.isConnected) continue;
   const tiles = node.matches('[data-upload]') ? [node] : node.querySelectorAll('[data-upload]');
   for (const tile of tiles) {
    if (!tile.isConnected) uploads.get(tile)?.discard();
   }
  }
  for (const node of record.addedNodes) {
   if (marked(node) && node.parentNode) adopt(node.parentNode); else if (node.nodeType === 1) adopt(node);
  }
 }
}).observe(document, {childList: true, subtree: true});
adopt(document);
function partsOf(box) {
 let found = parts.get(box);
 if (found && found.previews.parentNode === box.parentNode) return found;
 const previews = document.createElement('div');
 previews.className = 'paste-image-previews';
 previews.dataset.pasteImagePreviews = '';
 previews.hidden = true;
 const status = document.createElement('p');
 status.className = 'paste-image-status';
 status.setAttribute('role', 'status');
 const errors = document.createElement('div');
 errors.className = 'paste-image-errors';
 box.after(previews, status, errors);
 found = {box, previews, status, errors, names: ''};
 parts.set(box, found);
 return found;
}
// Move the live tiles with their requests and controls. A cloned form has only copies.
document.restorePastedImagePreviews = (root, previous) => {
 const old = new Map();
 for (const box of previous?.querySelectorAll(BOX) || []) {
  if (box.id && unsaved(box).length) old.set(box.id, box);
 }
 root.querySelectorAll('.paste-image-previews,.paste-image-status,.paste-image-errors').forEach(node => node.remove());
 for (const box of root.querySelectorAll(BOX)) {
  const source = old.get(box.id);
  if (source && !box.readOnly && !box.disabled) {
   const found = parts.get(source);
   parts.delete(source);
   found.box = box;
   found.names = null;
   parts.set(box, found);
   box.after(found.previews, found.status, found.errors);
  }
  preview(box);
 }
};
function pastedNames(box) {
 return (images.get(box) || []).map(path => NAME.exec(path)?.[1]).filter(Boolean);
}
function preview(box) {
 const names = pastedNames(box);
 if (!names.length && !parts.has(box)) return;
 const found = partsOf(box), key = (box.readOnly || box.disabled) + ':' + names.join(',');
 if (found.names === key) return;
 found.names = key;
 const local = [...found.previews.querySelectorAll('[data-upload]')];
 found.previews.replaceChildren(...names.map(name => {
  const url = PATH + '?name=' + encodeURIComponent(name);
  const tile = imageTile(url, () => deleteImage(box, name), box.readOnly || box.disabled);
  tile.dataset.pasteImageName = name;
  return tile;
 }), ...local);
 found.previews.hidden = !found.previews.childElementCount;
 if (names.length) shown.add(box); else shown.delete(box);
}
function imageTile(url, discard, readOnly = false) {
 const preview = document.createElement('span');
 preview.className = 'paste-image-preview';
 // A click opens the shared image zoom of the page (page_frame.py).
 const link = document.createElement('a');
 link.href = url;
 link.target = '_blank';
 link.rel = 'noopener';
 link.dataset.imageZoom = '';
 link.title = 'Magnify';
 const photo = document.createElement('img');
 photo.src = url;
 photo.alt = 'Pasted image';
 photo.loading = 'lazy';
 link.append(photo);
 preview.append(link);
 if (readOnly) return preview;
 const remove = document.createElement('button');
 remove.type = 'button';
 remove.className = 'paste-image-remove';
 remove.textContent = '×';
 remove.setAttribute('aria-label', 'Delete image');
 remove.title = 'Delete image';
 remove.addEventListener('click', discard);
 preview.append(remove);
 return preview;
}
function deleteImage(box, name) {
 images.set(box, (images.get(box) || []).filter(path => NAME.exec(path)?.[1] !== name));
 box.dispatchEvent(new Event('input', {bubbles: true}));
 box.focus();
}
// A page can clear a box without an input event after a send, so the previews follow the box while they show.
setInterval(() => { for (const box of shown) box.isConnected ? preview(box) : shown.delete(box); }, 1000);
function insert(box, path) {
 images.set(box, [...(images.get(box) || []), path]);
 box.dispatchEvent(new Event('input', {bubbles: true}));
}
function readImage(file) {
 return new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.addEventListener('load', () => resolve(reader.result.split(',', 2)[1]));
  reader.addEventListener('error', () => reject(new Error('Could not read the pasted image.')));
  reader.readAsDataURL(file);
 });
}
document.addEventListener('input', event => {
 const box = event.target.closest?.('textarea[__ATTRIBUTE__]');
 if (box) preview(box);
});
function imageRefusal(file) {
 if (!TYPES.includes(file.type)) return 'Paste PNG, JPEG, GIF or WebP images.';
 if (!file.size || file.size > LIMIT) return `Paste an image of at most ${LIMIT} bytes.`;
 return '';
}
function uploadImage(found, file, before) {
 const {previews, status, errors} = found;
 const refusal = imageRefusal(file);
 const url = refusal ? '' : URL.createObjectURL(file);
 const controller = new AbortController();
 const {signal} = controller;
 function discard(cancel = true) {
  if (!uploads.delete(tile)) return;
  if (cancel) controller.abort();
  if (url) URL.revokeObjectURL(url);
  tile.remove();
  previews.hidden = !previews.childElementCount;
  updateStatus();
 }
 function updateStatus() {
  status.textContent = errors.firstElementChild?.dataset.reason ||
   (previews.querySelector('[data-upload=pending]') ? 'Saving the image…' : '');
 }
 const tile = refusal ? document.createElement('div') : imageTile(url, discard);
 const note = document.createElement('span');
 note.setAttribute('role', 'status');
 tile.append(note);
 function failed(reason) {
  tile.dataset.upload = 'failed';
  tile.classList.add('paste-image-error');
  note.textContent = refusal ? file.name : file.name + ': ' + reason;
  if (!refusal) {
   const retry = document.createElement('button');
   retry.type = 'button';
   retry.textContent = 'Retry';
   retry.addEventListener('click', () => {
    discard();
    uploadImage(found, file);
    found.box.focus();
   });
   tile.append(retry);
  }
  const remove = tile.querySelector('.paste-image-remove') || document.createElement('button');
  remove.type = 'button';
  remove.textContent = 'Delete image';
  remove.className = '';
  if (refusal) remove.addEventListener('click', discard);
  tile.append(remove);
  updateStatus();
 }
 async function save() {
  await before;
  if (signal.aborted) return;
  try {
   const data = await readImage(file);
   signal.throwIfAborted();
   const response = await fetch(PATH, {method: 'POST', signal, headers: {'Content-Type': 'application/json'},
                                       body: JSON.stringify({media_type: file.type, base64_data: data})});
   const reply = await response.json().catch(() => null);
   if (signal.aborted) return;
   if (!response.ok || typeof reply?.path !== 'string') throw new Error(reply?.error || 'The image was not saved.');
   discard(false);
   insert(found.box, reply.path);
  } catch (error) {
   if (!signal.aborted) failed(error.message || 'The image was not saved.');
  } finally {
   if (!document.querySelector('[data-upload=pending]')) document.dispatchEvent(new Event('paste-image-idle'));
  }
 }
 if (refusal) {
  tile.dataset.reason = refusal;
  errors.append(tile);
  failed(refusal);
 } else {
  tile.dataset.upload = 'pending';
  previews.append(tile);
  previews.hidden = false;
  updateStatus();
 }
 const saved = refusal ? before : save();
 uploads.set(tile, {saved, discard});
 return saved;
}
document.addEventListener('paste', event => {
 const box = event.target.closest?.(BOX);
 if (!box || box.disabled || box.readOnly) return;
 const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
 if (!files.length) return;
 event.preventDefault();
 const found = partsOf(box);
 let previous;
 for (const file of files) previous = uploadImage(found, file, previous);
});
})();</script>"""


def assets() -> str:
    """Return the style and the shared paste script for a console page."""
    limits = new_item_dialog.read_new_item_limits()
    settings = {"path": PATH, "prefix": LINE_PREFIX, "imageBytes": limits.image_bytes,
                "types": list(new_item_dialog.IMAGE_FORMATS)}
    script = _SCRIPT.replace("__SETTINGS__", json.dumps(settings)).replace("__ATTRIBUTE__", ATTRIBUTE)
    return STYLE + script


def with_assets(content: bytes) -> bytes:
    """Add the paste style and script to one served console document."""
    if b"window.pasteImageReady" in content or b"</head>" not in content:
        return content
    return content.replace(b"</head>", assets().encode() + b"</head>", 1)
