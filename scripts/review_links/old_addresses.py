"""Open old Review addresses on the surface that owns each record."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

from scripts.production import list_settings, staff, the_list
from scripts.production.list_settings import Family
from scripts.review_links import (
    console_paths, family_routes, for_you, item_links, page_frame, record_table, review_actions, review_items, review_page,
)
from scripts.review_links.review_items import ReviewType


@dataclass(frozen=True)
class Studio:
    url: str


@dataclass(frozen=True)
class Card:
    url: str


@dataclass(frozen=True)
class Message:
    text: str


@dataclass(frozen=True)
class NoChange:
    pass


type Result = Studio | Card | Message | NoChange
type Fields = dict[str, list[str]]

PAGES = {"review": review_page.PAGE_PATH, "changes": "/console/changes.html",
         "investigations": "/console/investigations.html", "questions": "/console/questions.html"}
TYPES = {
    "change": (Family.CHANGES, ""), "question": (Family.QUESTIONS, "question"),
    "investigation": (Family.INVESTIGATIONS, "investigation"), "bug": (Family.INVESTIGATIONS, "bug"),
    "proposal": (Family.PROPOSALS, "proposal"), "efficiency": (Family.EFFICIENCY, ""),
}
NUMBERS = {"c": "change", "i": "investigation", "q": "question", "p": "proposal", "e": "efficiency"}
ALIASES = {"investigations": "investigation", "questions": "question", "changes": "change"}
SHOW = {
    **{chip.value: chip.value for chip in the_list.ListChip},
    "questions": "needs-me", "answers": "answered", "producer-answering": "working",
    "waiting-answer": "working", "done": "closed",
}
SORT = {"Id": "#", "Owner": "Owner", "Item": "Item", "State": "State"}
FILTERS = {"owner": ("owner", "showrunner", "source-owner"), "producer": ("producer",), "q": ("q",)}
SELECTION = ("jump", "item", "row")
LINKS = ("key", "filter-key", "filter-id")
READS = {"body", "filed", "version", "index"}
FRAGMENT = "_review_fragment"
FRAGMENT_PAGE = b"""<!doctype html><meta charset="utf-8"><title>Open Studio</title><script>
const url=new URL(location.href);
url.searchParams.set('_review_fragment',url.hash.slice(1) || '1');
url.hash='';
location.replace(url);
</script>"""
RESTORE_PLACE = b"""<script>{
 const url=new URL(location.href),hash=url.searchParams.get('_review_fragment');
 url.searchParams.delete('_review_fragment');
 if(hash && hash!=='1') url.hash=hash;
 history.replaceState(history.state,'',url);
}</script>"""


def first(fields: Fields, *names: str) -> str:
    return next((fields[name][0] for name in names if fields.get(name) and fields[name][0]), "")


def navigation(path: str, query: str) -> bool:
    if path == "/console/":
        return first(parse_qs(query), "page") in PAGES
    return path in (*PAGES.values(), "/console/review") and not READS.intersection(parse_qs(query))


def needs_fragment(path: str, query: str, moved: set[Family]) -> bool:
    fields = parse_qs(query)
    if path == "/console/" or FRAGMENT in fields:
        return False
    kind = page_kind(page_name(path), fields)
    return kind not in TYPES or TYPES[kind][0] in moved


def place_fields(query: str, fragment: str = "") -> Fields:
    fields = parse_qs(query)
    extra = parse_qs(fragment)
    for part in (fields, extra):
        for old, new in (("row", "item"), ("showrunner", "owner"), ("state", "show")):
            if old in part and new not in part:
                part[new] = part[old]
    fields.update({key: value for key, value in extra.items()
                   if key not in record_table.LIST_QUERY_FIELDS or key not in fields})
    return fields


def filters(fields: Fields, kind: str, members: staff.StaffSnapshot) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    if kind in TYPES and (target := TYPES[kind][1]):
        result.append(("type", target))
    for name, aliases in FILTERS.items():
        if value := first(fields, *aliases):
            if name in ("owner", "producer"):
                member = members.resolve_member_reference(value)
                if isinstance(member, staff.StaffRow):
                    value = member.id
            result.append((name, value))
    if show := SHOW.get(first(fields, "show", "state").lower()):
        result.append(("show", show))
    if sort := SORT.get(first(fields, "sort")):
        result.append(("sort", sort))
        if (direction := first(fields, "dir")) in ("asc", "desc"):
            result.append(("dir", direction))
    return result


def reference_kind(reference: str, kind: str) -> str:
    number = reference.rpartition("/")[2].lower()
    return NUMBERS[number[0]] if number[1:].isdigit() and number[0] in NUMBERS else kind


def reference_family(reference: str, kind: str = "") -> Family | None:
    if family := family_routes.family_of(reference):
        return family
    kind = reference_kind(reference, kind)
    return TYPES[kind][0] if kind in TYPES else None


def record(root: Path, snapshot: review_page.ReviewSnapshot, fields: Fields, reference: str,
           kind: str, moved: set[Family], *, displayed: bool) -> Result:
    family = reference_family(reference, kind)
    if family not in moved and (family is not None or len(moved) != len(Family)):
        return NoChange()
    key = reference
    if displayed:
        keys = matching_keys(root, snapshot, fields, reference, reference_kind(reference, kind))
        if len(keys) > 1:
            return Message("More than one record has this ID. Select the item in Studio.")
        if not keys:
            return Message("The server could not find this record. Check the link or select the item in Studio.")
        key, = keys
    if url := snapshot.saved_item_url(key):
        return Studio(url)
    url = snapshot.filed_item_url(root, key, include_done=True)
    if url and "report" not in parse_qs(urlsplit(url).query):
        return Studio(url)
    if url := item_links.change_link(key):
        return Studio(url)
    if key in snapshot.records or review_page.completed_item(root, key, snapshot.members, legacy="") is not None:
        return Card(review_actions.studio_card_url(key))
    return Message("The server could not find this record. Check the link or select the item in Studio.")


def matching_keys(root: Path, snapshot: review_page.ReviewSnapshot, fields: Fields,
                  reference: str, kind: str) -> set[str]:
    source = first(fields, "source-owner")
    owner = first(fields, "owner", "showrunner")
    if kind == "investigation" and (source == owner or first(fields, "legacy") == "investigation"):
        source, owner = source or owner, ""
    prefix, _, number = reference.rpartition("/")
    kinds = review_page.LEGACY_ITEM_TYPES.get(kind, (ReviewType(kind),) if kind in TYPES else review_page.TYPES)
    saved = [item for item in snapshot.numbered_reviews if item.key in snapshot.saved_links]
    if kind == "question":
        kinds = review_items.QUESTION_TYPES
        saved = list(snapshot.numbered_reviews)
        if not prefix and not owner:
            # The question reader accepts a number across all stores without an owner.
            saved.extend(review_items.question_items(
                snapshot.members, (), zone=snapshot.zone, states=(review_items.ReviewState.DONE,),
                lookup=review_items.ReviewShownId.parse(number)))
    keys = set(review_page.legacy_number_matches(root, reference, snapshot, kinds, owner=owner, source=source,
                                                saved=saved))
    if keys or kind not in TYPES or source:
        return keys
    # A moved record can leave only its key in the List. The key gives no source unit.
    for key in snapshot.saved_links:
        path, _, suffix = key.rpartition("/")
        if suffix.removesuffix(".md").casefold() != number.casefold() or family_routes.family_of(key) != TYPES[kind][0]:
            continue
        identity = path.rpartition("/")[2]
        names = (identity.casefold(), snapshot.members.page_name(identity).casefold())
        if all(not value or value.casefold() in names for value in (prefix, owner)):
            keys.add(key)
    return keys


def page_name(path: str) -> str:
    return next((name for name, address in PAGES.items() if address == path), "review")


def page_kind(page: str, fields: Fields) -> str:
    kind = first(fields, "type", "legacy").lower()
    kind = ALIASES.get(kind, kind)
    if page == "changes" and kind == "question":
        return kind
    return ALIASES.get(page, kind)


def destination(root: Path, page: str, query: str, fragment: str, snapshot: review_page.ReviewSnapshot,
                moved: set[Family]) -> Result:
    fields = place_fields(query, fragment)
    if any(for_you.is_action_card(key) for name in (*SELECTION, *LINKS) for key in fields.get(name, [])):
        # The page opens each action link on the Needs me list.
        return NoChange()
    kind = page_kind(page, fields)
    if page == "investigations":
        fields["legacy"] = ["investigation"]
    selected = first(fields, *SELECTION)
    links = [(name, key) for name in LINKS for key in fields.get(name, [])]
    if not selected and not links:
        if kind == "for-you":
            return Studio(page_frame.STUDIO_PAGE_PATH + "#show=needs-me")
        if kind in TYPES:
            if TYPES[kind][0] not in moved:
                return NoChange()
        elif len(moved) != len(Family):
            return NoChange()
    result = filters(fields, kind, snapshot.members)
    unfiled: dict[tuple[str, str], Card | Studio] = {}
    failure = Message("The server could not find this record. Check the link or select the item in Studio.")
    items: list[str] = []
    for name, link in links:
        target = record(root, snapshot, fields, link, kind, moved, displayed=name == "filter-id")
        if isinstance(target, NoChange):
            return target
        if isinstance(target, Studio) and (item := first(parse_qs(urlsplit(target.url).fragment), "item")):
            if item not in items:
                items.append(item)
        elif isinstance(target, Message):
            failure = target
        else:
            unfiled[name, link] = target
    result.extend(("key", item) for item in items)
    if selected:
        displayed = first(fields, "item-kind") == "id" or ("/" not in selected and reference_kind(selected, "") != "")
        target = record(root, snapshot, fields, selected, kind, moved, displayed=displayed)
        if not isinstance(target, Studio) or not result:
            return target
        result.extend(parse_qsl(urlsplit(target.url).fragment))
    elif links and not items:
        for pair in parse_qsl(query) + parse_qsl(fragment):
            if pair in unfiled:
                return unfiled[pair]
        return failure
    return Studio(page_frame.STUDIO_PAGE_PATH + ("#" + urlencode(result) if result else ""))


def wrapped_place(path: str, query: str) -> str:
    """Give the place of a console address whose page has no menu entry."""
    if path != "/console/":
        return ""
    fields = parse_qs(query)
    page = first(fields, "page")
    place = urlsplit(first(fields, "at." + page))
    if not place.netloc and not place.scheme and place.path in PAGES.values():
        return place.geturl()
    return console_paths.console_place_url("studio", page_frame.STUDIO_PAGE_PATH)


def moved_families() -> set[Family]:
    return {family for family in Family if list_settings.is_moved(family)}


def resolve(root: Path, path: str, query: str, snapshot: review_page.ReviewSnapshot) -> Result:
    if not navigation(path, query):
        return NoChange()
    return resolve_moved(root, path, query, snapshot, moved_families())


def resolve_moved(root: Path, path: str, query: str, snapshot: review_page.ReviewSnapshot,
                  moved: set[Family]) -> Result:
    if not moved:
        return NoChange()
    if path == "/console/":
        outer = parse_qs(query)
        page = first(outer, "page")
        place = urlsplit(first(outer, "at." + page) or PAGES[page])
        if place.netloc or place.scheme or place.path not in PAGES.values() or READS.intersection(parse_qs(place.query)):
            return NoChange()
        target = destination(root, page_name(place.path), place.query, place.fragment, snapshot, moved)
        if isinstance(target, (Studio, Card)):
            keep = [(name, value) for name, value in parse_qsl(query, keep_blank_values=True)
                    if name not in ("page", "at." + page, "at.studio")]
            return type(target)(path + "?" + urlencode([("page", "studio"), ("at.studio", target.url), *keep]))
        return target
    fragment = first(parse_qs(query), FRAGMENT)
    return destination(root, page_name(path), query, fragment if fragment != "1" else "", snapshot, moved)
