"""Build and recognize links to pictures on the Mockups page."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from itertools import zip_longest
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

from scripts.production import change_routing
from scripts.review_links import image_store
from scripts.review_links.console_paths import CONSOLE_FOLDER

PAGE_NAME = "images.html"
PAGE_PATH = f"/{CONSOLE_FOLDER}/{PAGE_NAME}"
PAGE_LINK = f"{PAGE_PATH}#image="
CONSOLE_LINK = f"/{CONSOLE_FOLDER}/?" + urlencode({"page": "images", "at.images": PAGE_LINK})
_LINK_PREFIX = rf"(?:https?://[^/\s()<>\"']+(?:{re.escape(CONSOLE_LINK)}|{re.escape(PAGE_LINK)})|{re.escape(PAGE_LINK)})"
_LINK = re.compile(rf"{_LINK_PREFIX}(?P<identity>{image_store.IDENTITY.pattern})"
                   + rf"(?:(?!\w)|(?={_LINK_PREFIX}{image_store.IDENTITY.pattern}))")
_FIRST_LINK = re.compile(r"(?<![\w/])" + _LINK.pattern)
DELETED = "(picture deleted)"
_UPDATE_TOKEN = "(picture link)"
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


class PictureWordsUnavailable(ValueError):
    """The picture state needed to compare request words could not be read."""


def console_link(origin: str, identity: str) -> str:
    return f"{origin}{CONSOLE_LINK}{identity}"


def _links(text: str) -> Iterator[re.Match[str]]:
    offset = 0
    while (first := _FIRST_LINK.search(text, offset)) is not None:
        match = first
        while True:
            yield match
            offset = match.end()
            adjacent = _LINK.match(text, offset)
            if adjacent is None:
                break
            match = adjacent


def _replace_links(text: str, replacement: str | Callable[[re.Match[str]], str]) -> str:
    parts: list[str] = []
    offset = 0
    for link in _links(text):
        parts.extend((text[offset:link.start()], replacement(link) if callable(replacement) else replacement))
        offset = link.end()
    if not parts:
        return text
    parts.append(text[offset:])
    return "".join(parts)


@dataclass(frozen=True)
class RewrittenPictureLinks:
    text: str
    deleted_pictures: tuple[str, ...]


def rewrite(text: str, *, directory: Path, removed: tuple[str, ...] = ()) -> RewrittenPictureLinks:
    """Use live replacement links or mark deleted pictures in the text."""
    pictures: list[str] = []

    def resolve(match: re.Match[str]) -> str:
        identity = match["identity"]
        if removed and identity not in removed:
            return match[0]
        destination = image_store.picture_link_destination(directory, identity)
        if isinstance(destination, image_store.LivePicture) and destination.identity == identity:
            return match[0]
        pictures.append(identity)
        if isinstance(destination, image_store.LivePicture):
            return match[0].removesuffix(identity) + destination.identity
        return DELETED

    return RewrittenPictureLinks(_replace_links(text, resolve), tuple(pictures))


def map_quoted_text(text: str, transform: Callable[[str], str]) -> str:
    """Change the JSON string tokens inside saved text."""
    def replace_value(match: re.Match[str]) -> str:
        value = cast(str, json.loads(match[0]))
        changed = transform(value)
        return json.dumps(changed, ensure_ascii=False) if changed != value else match[0]

    return _JSON_STRING.sub(replace_value, text)


def _is_request_array(text: str) -> bool:
    if text.lstrip().startswith("["):
        try:
            return isinstance(json.loads(text), list)
        except (ValueError, RecursionError):
            pass
    return False


def map_request_words(text: str, transform: Callable[[str], str]) -> str:
    return map_quoted_text(text, transform) if _is_request_array(text) else transform(text)


def _normalize_text(text: str) -> str:
    if PAGE_LINK in text or CONSOLE_LINK in text:
        text = _replace_links(text, _UPDATE_TOKEN)
    return text.replace(DELETED, _UPDATE_TOKEN)


def for_update_fingerprint(text: str) -> str:
    if DELETED not in text and PAGE_LINK not in text and CONSOLE_LINK not in text:
        return text
    return map_request_words(text, _normalize_text)


class DeletedPictureMarker(Enum):
    SAVED = DELETED


@dataclass(frozen=True)
class PictureLinkChange:
    original: str
    saved: str | DeletedPictureMarker


def _matches_picture_changes(changes: list[PictureLinkChange]) -> bool:
    if not changes:
        return True
    try:
        directory = change_routing.review_root() / image_store.IMAGES_FOLDER
        for change in changes:
            if change.saved is DeletedPictureMarker.SAVED:
                if isinstance(image_store.picture_link_destination(directory, change.original), image_store.LivePicture):
                    return False
            elif change.saved not in image_store.picture_replacement_chain(directory, change.original):
                return False
    except OSError as error:
        raise PictureWordsUnavailable("Cannot check the picture links. Try again.") from error
    return True


def _collect_word_picture_changes(saved: str, submitted: str, changes: list[PictureLinkChange]) -> bool:
    if saved == submitted:
        return True
    saved_offset = submitted_offset = 0
    for link in _links(submitted):
        between = submitted[submitted_offset:link.start()]
        if not saved.startswith(between, saved_offset):
            return False
        saved_offset += len(between)
        submitted_offset = link.end()
        if saved.startswith(link[0], saved_offset):
            saved_offset += len(link[0])
            continue

        if saved.startswith(DELETED, saved_offset):
            changes.append(PictureLinkChange(link["identity"], DeletedPictureMarker.SAVED))
            saved_offset += len(DELETED)
            continue
        prefix = submitted[link.start():link.start("identity")]
        if not saved.startswith(prefix, saved_offset):
            return False
        identity_start = saved_offset + len(prefix)
        saved_offset += len(link[0])
        replacement = saved[identity_start:saved_offset]
        if image_store.IDENTITY.fullmatch(replacement) is None:
            return False
        changes.append(PictureLinkChange(link["identity"], replacement))
    return saved[saved_offset:] == submitted[submitted_offset:]


def same_words(saved: str, submitted: str) -> bool:
    """Check whether picture cleanup can change the submitted words to the saved words."""
    changes: list[PictureLinkChange] = []
    return _collect_word_picture_changes(saved, submitted, changes) and _matches_picture_changes(changes)


def _collect_request_picture_changes(saved: str, submitted: str, changes: list[PictureLinkChange]) -> bool:
    if saved == submitted:
        return True
    saved_array, submitted_array = _is_request_array(saved), _is_request_array(submitted)
    if not saved_array and not submitted_array:
        return _collect_word_picture_changes(saved, submitted, changes)
    if not saved_array or not submitted_array:
        return False
    saved_offset = submitted_offset = 0
    for before, after in zip_longest(_JSON_STRING.finditer(saved), _JSON_STRING.finditer(submitted)):
        if before is None or after is None:
            return False
        if saved[saved_offset:before.start()] != submitted[submitted_offset:after.start()]:
            return False
        if before[0] != after[0] and not _collect_word_picture_changes(
                cast(str, json.loads(before[0])), cast(str, json.loads(after[0])), changes):
            return False
        saved_offset, submitted_offset = before.end(), after.end()
    return saved[saved_offset:] == submitted[submitted_offset:]


def same_request_words(*word_pairs: tuple[str, str]) -> bool:
    """Match the text in each saved and submitted pair before reading picture records."""
    changes: list[PictureLinkChange] = []
    return (all(_collect_request_picture_changes(saved, submitted, changes) for saved, submitted in word_pairs)
            and _matches_picture_changes(changes))
