"""Show pasted image previews and send their paths with the words."""
from __future__ import annotations

import html
import json
import re
from collections.abc import Callable

from scripts.lib import conf
from scripts.review_links import page_frame

PATH = "/console/pasted-image"
ATTRIBUTE = "data-paste-image"
LINE_PREFIX = "Image: "
SAVED_PATH = re.compile(r"^/(?:[^\r\n]*/)?pasted/([0-9a-f]{20}\.(?:png|jpeg|gif|webp))$")

IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/gif": "gif", "image/webp": "webp"}

PREVIEW_STYLE = '''
.paste-image-preview{display:grid;grid-template-columns:auto auto;align-items:start;gap:5px}
.paste-image-preview .paste-image-remove{display:grid;place-items:center;box-sizing:border-box;
 width:28px;height:28px;min-width:28px;min-height:28px;margin:0;padding:0;
 border:1px solid light-dark(#303030,#747474);border-radius:50%;font:18px/1 system-ui,sans-serif;
 color:#fff;background:light-dark(#505050,#393939);cursor:pointer}
.paste-image-preview .paste-image-remove:is(:hover,:focus-visible){background:light-dark(#303030,#555)}
.paste-image-preview .paste-image-remove:focus-visible{outline:2px solid var(--accent,#5287d1);outline-offset:1px}
'''

STYLE = "<style>" + PREVIEW_STYLE + """
.paste-image-previews{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.paste-image-previews[hidden]{display:none}
.paste-image-preview a{display:block}
.paste-image-preview a img{display:block;height:56px;max-width:120px;object-fit:cover;
 border:1px solid var(--line,#555);border-radius:6px}
.paste-image-status{margin:4px 0;font-size:13px;color:var(--ink-2,inherit)}
.paste-image-status:empty{display:none}
</style>"""

CLIENT_SCRIPT = r'''(() => {
if (window.consolePastedImages) return;
function listen(target, findBox, receive) {
 target.addEventListener('paste', event => {
  const box = findBox(event);
  if (!box || box.disabled || box.readOnly) return;
  const files = [...(event.clipboardData?.files || [])].filter(file => file.type.startsWith('image/'));
  if (!files.length) return;
  event.preventDefault();
  receive(files, box);
 });
}
function acceptsTypes(files, types) {
 return files.every(file => types.includes(file.type));
}
function acceptsSizes(files, bytes) {
 return files.every(file => file.size && file.size <= bytes);
}
function fileData(file, signal) {
 return new Promise((resolve, reject) => {
  signal?.throwIfAborted();
  const reader = new FileReader();
  const abort = () => { reader.abort(); reject(signal.reason); };
  signal?.addEventListener('abort', abort, {once: true});
  reader.addEventListener('loadend', () => signal?.removeEventListener('abort', abort), {once: true});
  reader.addEventListener('load', () => resolve({
   media_type: file.type, base64_data: reader.result.split(',', 2)[1]
  }));
  reader.addEventListener('error', () => reject(new Error('Could not read a pasted image.')));
  reader.readAsDataURL(file);
 });
}
function preview(url, {remove, removeLabel='Delete image'}={}) {
 const container = document.createElement('span');
 container.className = 'paste-image-preview';
 const photo = document.createElement('img');
 photo.src = url;
 photo.alt = 'Pasted image';
 photo.loading = 'lazy';
 const link = document.createElement('a');
 link.href = url;
 link.target = '_blank';
 link.rel = 'noopener';
 link.dataset.imageZoom = '';
 link.title = 'Magnify';
 link.append(photo);
 container.append(link);
 if (remove) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'paste-image-remove';
  button.textContent = '×';
  button.setAttribute('aria-label', removeLabel);
  button.title = removeLabel;
  button.addEventListener('click', remove);
  container.append(button);
 }
 return container;
}
window.consolePastedImages = {listen, acceptsTypes, acceptsSizes, fileData, preview};
})();
'''

_SCRIPT_TAG = "<script data-console-pasted-image>"
_SCRIPT = _SCRIPT_TAG + CLIENT_SCRIPT + r"""(() => {
if (window.pasteImageReady) return;
window.pasteImageReady = true;
const {path: PATH, prefix: PREFIX, imageBytes: LIMIT, types: TYPES, savedPath, codeBlock} = __SETTINGS__;
const FIELD = 'textarea[__ATTRIBUTE__]';
const images = window.consolePastedImages;
const SAVED_PATH = new RegExp(savedPath);
const CODE_BLOCK = new RegExp(codeBlock, 'gm');
const parts = new WeakMap();
const attachments = new WeakMap();
const textareaValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
function savedName(line) {
 return line.startsWith(PREFIX) && SAVED_PATH.exec(line.slice(PREFIX.length).trim())?.[1];
}
function codeBlocks(words) {
 return (words + '\n```').matchAll(CODE_BLOCK);
}
function splitWords(words) {
 if (!words.includes(PREFIX)) return {lines: [], visible: words};
 const blocks = codeBlocks(words), lines = [], visible = [];
 let block = blocks.next().value, start = 0;
 for (const line of words.split('\n')) {
  if (block && start >= block.index + block[0].length) block = blocks.next().value;
  if ((!block || start < block.index) && savedName(line)) lines.push(line);
  else visible.push(line);
  start += line.length + 1;
 }
 return {lines, visible: visible.join('\n')};
}
function savedPreview(name, remove) {
 const preview = images.preview(PATH + '?name=' + encodeURIComponent(name), {remove});
 preview.dataset.pasteImageName = name;
 return preview;
}
function renderWords(words, renderText) {
 const {lines, visible} = splitWords(words);
 if (!lines.length) return renderText(visible);
 const previews = document.createElement('span');
 previews.className = 'paste-image-previews';
 previews.append(...lines.map(line => savedPreview(savedName(line))));
 return renderText(visible) + previews.outerHTML;
}
function hasUnfinishedCode(words) {
 if (!words.includes('```')) return false;
 for (const block of codeBlocks(words)) {
  if (block.index + block[0].length > words.length) return true;
 }
 return false;
}
function messageWords(words, lines) {
 // Put attachments before an unfinished code block.
 if (hasUnfinishedCode(words)) return [...lines, words].join('\n');
 return [words, ...lines].filter(Boolean).join('\n');
}
function readWords(box) {
 const draft = attachments.get(box);
 if (!draft?.lines.length) return box.value;
 if (box.value === draft.visible) return draft.words;
 return messageWords(box.value, draft.lines);
}
function writeWords(box, words) {
 if (!box.matches(FIELD)) { box.value = words; return; }
 invalidateUploads(box);
 const {lines, visible} = splitWords(words);
 showWords(box, words, lines, visible);
}
function showWords(box, words, lines, visible) {
 if (box.value !== visible) textareaValue.set.call(box, visible);
 if (lines.length) attachments.set(box, {lines, visible: box.value, words});
 else attachments.delete(box);
 preview(box);
}
function draftStorage(scope) {
 const prefix = 'console.image-draft:' + scope + ':';
 function restore() {
  try {
   return Object.keys(sessionStorage).filter(key => key.startsWith(prefix))
    .map(key => [key.slice(prefix.length), JSON.parse(sessionStorage.getItem(key))]);
  } catch { return []; }
 }
 function save(key, draft, ...words) {
  if (!words.some(text => text && splitWords(text).lines.length)) {
   remove(key);
   return;
  }
  write(key, draft);
 }
 function write(key, draft) {
  try { sessionStorage.setItem(prefix + key, JSON.stringify(draft)); } catch {}
 }
 function remove(key) {
  try { sessionStorage.removeItem(prefix + key); } catch {}
 }
 return {restore, save, write, remove};
}
window.pasteImageWords = {
 read: readWords, write: writeWords, render: renderWords, hasImages: box => attachments.has(box), draftStorage
};
document.addEventListener('formdata', event => {
 for (const box of event.target.elements) {
  if (box.matches(FIELD) && !box.matches(':disabled') && attachments.has(box) && event.formData.has(box.name))
   event.formData.set(box.name, readWords(box));
 }
}, true);
document.addEventListener('DOMContentLoaded', () => {
 for (const box of document.querySelectorAll(FIELD)) {
  if (!attachments.has(box) && box.value.includes(PREFIX)) writeWords(box, box.value);
 }
});
function partsOf(box) {
 let found = parts.get(box);
 if (found?.previews.previousElementSibling === box) return found;
 if (!found) {
  Object.defineProperty(box, 'value', {
   configurable: true,
   get() { return textareaValue.get.call(this); },
   set(value) {
    textareaValue.set.call(this, value);
    invalidateUploads(this);
    if (!this.value && attachments.delete(this)) preview(this);
   }
  });
 }
 const previous = box.nextElementSibling;
 if (previous?.matches('[data-paste-image-previews]')) {
  if (previous.nextElementSibling?.matches('.paste-image-status')) previous.nextElementSibling.remove();
  previous.remove();
 }
 const previews = document.createElement('div');
 previews.className = 'paste-image-previews';
 previews.dataset.pasteImagePreviews = '';
 previews.hidden = true;
 const status = document.createElement('p');
 status.className = 'paste-image-status';
 status.setAttribute('role', 'status');
 box.after(previews, status);
 found = {previews, status, key: null, uploadRevision: 0};
 parts.set(box, found);
 return found;
}
function invalidateUploads(box) {
 const found = parts.get(box);
 if (!found) return;
 found.uploadRevision++;
 found.status.textContent = '';
}
function preview(box) {
 const names = (attachments.get(box)?.lines ?? []).map(savedName);
 if (!names.length && !parts.has(box) && !box.nextElementSibling?.matches('[data-paste-image-previews]')) return;
 const found = partsOf(box), key = [box.readOnly, ...names].join(',');
 if (found.key === key) return;
 found.key = key;
 found.previews.replaceChildren(...names.map(name => savedPreview(name, box.readOnly ? null : () => deleteImage(box, name))));
 found.previews.hidden = !names.length;
}
function deleteImage(box, name) {
 if (box.readOnly || box.disabled) return;
 const draft = attachments.get(box);
 if (!draft) return;
 const lines = draft.lines.filter(line => savedName(line) !== name);
 if (lines.length) attachments.set(box, {lines});
 else attachments.delete(box);
 preview(box);
 box.dispatchEvent(new Event('input', {bubbles: true}));
 box.focus();
}
document.addEventListener('input', event => {
 const box = event.target.closest?.(FIELD);
 if (!box?.value.includes(PREFIX)) return;
 const {lines, visible} = splitWords(box.value);
 if (lines.length) showWords(box, readWords(box), [...lines, ...(attachments.get(box)?.lines ?? [])], visible);
}, true);
images.listen(document, event => event.target.closest?.(FIELD), async (files, box) => {
 const found = partsOf(box);
 const {status, uploadRevision} = found;
 const isCurrent = () => parts.get(box) === found && found.uploadRevision === uploadRevision;
 if (!images.acceptsTypes(files, TYPES)) { status.textContent = 'Paste PNG, JPEG, GIF or WebP images.'; return; }
 if (!images.acceptsSizes(files, LIMIT)) {
  status.textContent = `Paste an image of at most ${LIMIT} bytes.`;
  return;
 }
 status.textContent = 'Saving the image…';
 try {
  for (const file of files) {
   const body = JSON.stringify(await images.fileData(file));
   if (!isCurrent()) return;
   const response = await fetch(PATH, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                        body});
   const reply = await response.json().catch(() => null);
   if (!isCurrent()) return;
   if (!response.ok || typeof reply?.path !== 'string') throw new Error(reply?.error || 'The image was not saved.');
   const line = PREFIX + reply.path;
   if (!savedName(line)) throw new Error('The image was not saved.');
   const lines = [...(attachments.get(box)?.lines ?? []), line];
   const sent = hasUnfinishedCode(box.value) ? [...lines, box.value].join('\n') :
    [readWords(box), line].filter(Boolean).join('\n');
   showWords(box, sent, lines, box.value);
   box.dispatchEvent(new Event('input', {bubbles: true}));
   if (!isCurrent()) return;
  }
  status.textContent = '';
 } catch (error) {
  if (!isCurrent()) return;
  status.textContent = error.message;
 }
 preview(box);
});
})();</script>"""


def preview_link_html(url: str, alt: str) -> str:
    """Show an image that opens in the shared zoom."""
    href = html.escape(url, quote=True)
    return (f'<a href="{href}" target="_blank" rel="noopener" data-image-zoom title="Magnify">'
            + f'<img src="{href}" alt="{html.escape(alt, quote=True)}" loading="lazy"></a>')


def render_words(words: str, render_text: Callable[[str], str]) -> str:
    """Render the prose with its existing formatter and show the image previews."""
    if LINE_PREFIX not in words:
        return render_text(words)
    lines: list[str] = []
    previews: list[str] = []
    blocks = page_frame.CODE_BLOCK.finditer(words + "\n```")
    block = next(blocks, None)
    offset = 0
    for line in words.split("\n"):
        start = offset
        offset += len(line) + 1
        if block is not None and start >= block.end():
            block = next(blocks, None)
        if block is not None and start >= block.start():
            lines.append(line)
            continue
        if not line.startswith(LINE_PREFIX):
            lines.append(line)
            continue
        match = SAVED_PATH.fullmatch(line[len(LINE_PREFIX):].strip())
        if match is None:
            lines.append(line)
            continue
        name = match[1]
        url = f"{PATH}?name={name}"
        previews.append(f'<span class="paste-image-preview" data-paste-image-name="{name}">'
                        + preview_link_html(url, "Pasted image") + "</span>")
    if not previews:
        return render_text(words)
    return render_text("\n".join(lines)) + '<span class="paste-image-previews">' + "".join(previews) + "</span>"


def words_html(words: str, *, paragraph_class: str = "") -> str:
    """Show the words and image previews in a Mockups question or answer."""
    css = f' class="{html.escape(paragraph_class, quote=True)}"' if paragraph_class else ""
    return render_words(words, lambda text: f'<p{css}>{html.escape(text)}</p>')


def _read_settings() -> conf.ConfigRead:
    return conf.read("review_links")


def with_assets(content: bytes, *, read_settings: Callable[[], conf.ConfigRead] = _read_settings) -> bytes:
    """Add the shared paste tools to a console document."""
    head_end = content.find(b"</head>")
    if head_end < 0 or content.find(_SCRIPT_TAG.encode(), 0, head_end) >= 0:
        return content
    settings = read_settings()
    key = "new_item.max_image_bytes"
    image_bytes = min(settings.value(key, conf.positive_whole), settings.whole_upper_bound(key))
    options = {"path": PATH, "prefix": LINE_PREFIX, "imageBytes": image_bytes,
               "types": list(IMAGE_FORMATS), "savedPath": SAVED_PATH.pattern,
               "codeBlock": page_frame.CODE_BLOCK.pattern.removeprefix("(?m)")}
    script = _SCRIPT.replace("__SETTINGS__", json.dumps(options)).replace("__ATTRIBUTE__", ATTRIBUTE)
    return content.replace(b"</head>", (STYLE + script).encode() + b"</head>", 1)
