"""Paste an image into a console words box. The box gets one "Image: <path>" line, so the image goes with the words."""
from __future__ import annotations

import json

from scripts.review_links import new_item_dialog

PATH = "/console/pasted-image"
ATTRIBUTE = "data-paste-image"
LINE_PREFIX = "Image: "

STYLE = "<style>" + new_item_dialog.PASTE_IMAGE_PREVIEW_STYLE + """
.paste-image-previews{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.paste-image-previews[hidden]{display:none}
.paste-image-preview a{display:block}
.paste-image-preview a img{display:block;height:56px;max-width:120px;object-fit:cover;
 border:1px solid var(--line,#555);border-radius:6px}
.paste-image-status{margin:4px 0;font-size:13px;color:var(--ink-2,inherit)}
.paste-image-status:empty{display:none}
.paste-image-error{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin:4px 0}
</style>"""

_SCRIPT = r"""<script>(() => {
if (window.pasteImageReady) return;
window.pasteImageReady = true;
const {path: PATH, prefix: PREFIX, imageBytes: LIMIT, types: TYPES} = __SETTINGS__;
const NAME = /\/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$/;
const BOX = 'textarea[__ATTRIBUTE__]';
const PASTE_UPLOAD = {
 append: false,
 failureText: pasteFailureText,
 discardLabel: 'Delete image',
 sizeRefusal: limit => `Paste an image of at most ${limit} bytes.`,
};
const parts = new WeakMap();
const shown = new Set();
const uploadsByBox = new WeakMap();
let pendingUploads = 0;
function unresolvedUpload(box) {
 const upload = uploadsByBox.get(box);
 return Boolean(upload && (upload.active || upload.failed.length));
}
document.hasUnresolvedImagePaste = box => box ? unresolvedUpload(box) :
 pendingUploads > 0 || [...document.querySelectorAll(BOX)].some(unresolvedUpload);
function partsOf(box) {
 let found = parts.get(box);
 if (found?.previews.isConnected) return found;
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
 found = {previews, status, errors, names: ''};
 parts.set(box, found);
 return found;
}
function pastedNames(box) {
 return box.value.split('\n').filter(line => line.startsWith(PREFIX))
  .map(line => NAME.exec(line.slice(PREFIX.length).trim())?.[1]).filter(Boolean);
}
function preview(box) {
 const names = pastedNames(box);
 if (!names.length && !parts.has(box)) return;
 const found = partsOf(box), editable = !box.readOnly && !box.disabled;
 const key = editable + ':' + names.join(',');
 if (found.names === key) return;
 found.names = key;
 found.previews.replaceChildren(...names.map(name => {
  const url = PATH + '?name=' + encodeURIComponent(name);
  const preview = document.createElement('span');
  preview.className = 'paste-image-preview';
  preview.dataset.pasteImageName = name;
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
  if (!editable) return preview;
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'paste-image-remove';
  remove.textContent = '×';
  remove.setAttribute('aria-label', 'Delete image');
  remove.title = 'Delete image';
  remove.addEventListener('click', () => deleteImage(box, name));
  preview.append(remove);
  return preview;
 }));
 found.previews.hidden = !names.length;
 if (names.length) shown.add(box); else shown.delete(box);
}
document.restorePastedImagePreviews = (root, previous) => {
 // Copies of the previews have no event listeners.
 root.querySelectorAll('.paste-image-previews, .paste-image-status, .paste-image-errors').forEach(node => node.remove());
 const replaced = new Map();
 for (const box of previous?.querySelectorAll(BOX) ?? []) {
  if (box.id && unresolvedUpload(box)) replaced.set(box.id, box);
 }
 for (const box of root.querySelectorAll(BOX)) {
  const old = replaced.get(box.id);
  if (old && !box.readOnly) {
   const upload = uploadsByBox.get(old);
   replaced.delete(box.id);
   uploadsByBox.delete(old);
   uploadsByBox.set(box, upload);
   upload.box = box;
   showUploads(upload);
  }
  preview(box);
 }
 const hadPending = pendingUploads > 0;
 for (const old of replaced.values()) {
  const upload = uploadsByBox.get(old);
  uploadsByBox.delete(old);
  pendingUploads -= upload.active;
  upload.controller.abort();
 }
 if (hadPending && !pendingUploads) document.dispatchEvent(new Event('paste-image-idle'));
};
function pasteFailureText(file, reason) {
 return file.name + ': ' + reason;
}
function showUploads(upload) {
 const {box, active, failed} = upload;
 const {status, errors} = partsOf(box);
 const firstFailure = failed[0];
 const sharedRefusal = !active && firstFailure &&
  failed.every(failure => !failure.canRetry && failure.reason === firstFailure.reason)
  ? firstFailure.reason : '';
 status.textContent = active ? 'Saving the image…' : sharedRefusal;
 errors.replaceChildren(...failed.map(failure => {
  const row = document.createElement('div');
  row.className = 'paste-image-error';
  const detail = document.createElement('span');
  detail.setAttribute('role', 'status');
  detail.textContent = sharedRefusal ? failure.file.name : failure.text;
  row.append(detail);
  if (box.readOnly || box.disabled) return row;
  const remove = document.createElement('button');
  remove.type = 'button';
  remove.textContent = failure.options.discardLabel;
  const discard = () => { upload.failed = upload.failed.filter(entry => entry !== failure); };
  remove.addEventListener('click', () => {
   discard();
   showUploads(upload);
   box.focus();
  });
  if (failure.canRetry) {
   const retry = document.createElement('button');
   retry.type = 'button';
   retry.textContent = 'Retry';
   retry.addEventListener('click', () => {
    discard();
    void uploadImages(upload, [failure.file], failure.options);
    box.focus();
   });
   row.append(retry);
  }
  row.append(remove);
  return row;
 }));
}
function deleteImage(box, name) {
 const kept = box.value.split('\n').filter(line =>
  !(line.startsWith(PREFIX) && NAME.exec(line.slice(PREFIX.length).trim())?.[1] === name));
 box.value = kept.join('\n');
 box.dispatchEvent(new Event('input', {bubbles: true}));
 box.focus();
}
// A page can clear a box without an input event after a send, so the previews follow the box while they show.
setInterval(() => { for (const box of shown) box.isConnected ? preview(box) : shown.delete(box); }, 1000);
function insert(box, text, append) {
 const start = append ? box.value.length : box.selectionStart ?? box.value.length;
 const end = append ? start : box.selectionEnd ?? start;
 const before = box.value.slice(0, start), after = box.value.slice(end);
 const lead = before && !before.endsWith('\n') ? '\n' : '', tail = after.startsWith('\n') ? '' : '\n';
 box.setRangeText(lead + text + tail, start, end, 'end');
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
function imageRefusal(file, options) {
 if (!TYPES.includes(file.type)) return 'Paste PNG, JPEG, GIF or WebP images.';
 if (!file.size || file.size > LIMIT) return options.sizeRefusal(LIMIT);
 return '';
}
async function uploadImages(upload, files, options) {
 const {signal} = upload.controller;
 let succeeded = true;
 upload.active++;
 pendingUploads++;
 showUploads(upload);
 try {
  for (const file of files) {
   const reason = imageRefusal(file, options);
   if (reason) {
    upload.failed.push({file, reason, text: pasteFailureText(file, reason), canRetry: false, options});
    succeeded = false;
    continue;
   }
   try {
    const data = await readImage(file);
    signal.throwIfAborted();
    const response = await fetch(PATH, {method: 'POST', signal, headers: {'Content-Type': 'application/json'},
                                        body: JSON.stringify({media_type: file.type, base64_data: data})});
    const reply = await response.json().catch(() => null);
    signal.throwIfAborted();
    if (!response.ok || typeof reply?.path !== 'string') throw new Error(reply?.error || 'The image was not saved.');
    insert(upload.box, PREFIX + reply.path, options.append);
   } catch (error) {
    if (signal.aborted) return false;
    upload.failed.push({file, text: options.failureText(file, error.message), canRetry: true, options});
    succeeded = false;
   }
  }
  return succeeded;
 } finally {
  upload.active--;
  if (!signal.aborted) {
   pendingUploads--;
   showUploads(upload);
   preview(upload.box);
   if (!pendingUploads) document.dispatchEvent(new Event('paste-image-idle'));
  }
 }
}
function accepts(box) {
 return box instanceof HTMLTextAreaElement && box.matches(BOX) && !box.matches(':disabled,[readonly]');
}
function attach(box, files, options = PASTE_UPLOAD) {
 if (!accepts(box)) return Promise.resolve(false);
 const upload = uploadsByBox.get(box) ?? {box, active: 0, failed: [], controller: new AbortController()};
 uploadsByBox.set(box, upload);
 return uploadImages(upload, files, options);
}
document.pastedImageAttachments = {accepts, attach, preview};
document.addEventListener('input', event => {
 const box = event.target.closest?.(BOX);
 if (box) preview(box);
});
document.addEventListener('paste', event => {
 const box = event.target.closest?.(BOX);
 if (!accepts(box)) return;
 const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
 if (!files.length) return;
 event.preventDefault();
 void attach(box, files);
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
