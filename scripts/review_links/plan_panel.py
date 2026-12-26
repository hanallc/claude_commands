"""Show a Plan and the results of its latest approval on the List page."""

import html
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path

from scripts.direct import plan_sequence
from scripts.lib import atomic_file
from scripts.production import list_records, list_settings, new_records, plan_press, plan_document, plan_state
from scripts.production import record_store, staff, the_list, workflow
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, ListSummary


@dataclass(frozen=True)
class PlanView:
    count: plan_state.PlanCount
    approved: bool
    # The number, record revision and Parked state of each item that the panel lists.
    items: tuple[tuple[int, str, bool], ...]

    @property
    def text(self) -> str:
        return self.count.text if self.approved else ""

    def shown(self, item: ListItem) -> ListItem:
        """Keep the saved item separate from the state that the page shows."""
        if not self.approved:
            return item
        marks = item.marks | {ItemMark.NEEDS_ME} if self.count.needs_me else item.marks - {ItemMark.NEEDS_ME}
        shown = replace(item, state=self.count.state, marks=marks, display_only=True)
        # ListItem clears marks on a saved delivery. A counted delivery changes only the display.
        if shown.marks != marks:
            object.__setattr__(shown, "marks", marks)
        return shown


def document_version(keeper: staff.StaffId, item: ListItem, *, published: bool,
                     sources: dict[Path, record_store.FileStamp] | None) -> tuple[int, ...]:
    path = plan_press.path(keeper, item.id)
    stamp = record_store.file_stamp(path)
    if sources is not None:
        sources[path] = stamp
    return (*_document_stamp(keeper, item, published=published, sources=sources), *stamp)


def _document_stamp(keeper: staff.StaffId, item: ListItem, *, published: bool,
                     sources: dict[Path, record_store.FileStamp] | None) -> tuple[int, int] | tuple[()]:
    """The published row omits the document path. Read only the Plan header for that path."""
    try:
        if published:
            details = list_records.item_store(keeper).field(item.id, "record_details")
            item = replace(item, record_details=new_records.decode(details))
        path = plan_document.document(item)
        if not isinstance(path, Path):
            return ()
        stamp = record_store.file_stamp(path)
        if sources is not None:
            sources[path] = stamp
        if stamp == record_store.MISSING_STAMP:
            return ()
        return stamp[3], stamp[4]
    except (OSError, ValueError):
        return ()


def active(item: ListItem | ListSummary) -> bool:
    return list_records.item_type(item) is ItemType.PLAN and item.state is not ItemState.CLOSED


def parked(item: ListItem | ListSummary, facts: the_list.StudioRowFacts, now: datetime) -> bool:
    return the_list.parking_active(item.parked_until, now) and not facts["asked_after_park"]


def _press_numbers(keeper: staff.StaffId, plan: ListItem | ListSummary) -> set[int]:
    """Give the items of the last press. A damaged press file must not stop the page."""
    try:
        press = plan_press.read(keeper, plan.id)
    except OSError:
        return set()
    return set() if isinstance(press, plan_press.NoPress) else {line.number for line in press.lines}


def page_views(rows: Iterable[tuple[str, staff.StaffId, ListItem | ListSummary, the_list.StudioRowFacts]],
               folder: Callable[[staff.StaffId], Path], now: datetime) -> dict[str, PlanView]:
    plans: dict[str, tuple[Path, staff.StaffId, ListItem | ListSummary]] = {}
    found: dict[tuple[Path, int], tuple[ListItem | ListSummary, the_list.StudioRowFacts]] = {}
    groups: dict[tuple[Path, int], list[ListItem | ListSummary]] = {}
    for key, keeper, item, facts in rows:
        path = folder(keeper)
        found[path, item.number] = item, facts
        if isinstance(item.part_of, int):
            groups.setdefault((path, item.part_of), []).append(item)
        if active(item):
            plans[key] = path, keeper, item
    views: dict[str, PlanView] = {}
    for key, (path, keeper, plan) in plans.items():
        members = groups.get((path, plan.number), [])
        numbers = {item.number for item in members} | _press_numbers(keeper, plan)
        shown = tuple((number, facts["revision"], parked(item, facts, now)) for number in sorted(numbers)
                      if (row := found.get((path, number))) is not None for item, facts in (row,))
        views[key] = PlanView(plan_state.counted(plan, members), plan_state.approved(plan), shown)
    return views


@dataclass(frozen=True)
class PlanDetail:
    rows: Mapping[int, the_list.ListProjection]
    press: plan_press.Press
    view: PlanView
    ordered_titles: Mapping[int, str]
    document: plan_sequence.SequencedPlan | plan_document.NoDocument


class NoPanel(Enum):
    ABSENT = "no Plan panel"


def load(keeper: staff.StaffId, item: ListItem, model: list_settings.Model) -> PlanDetail | NoPanel:
    if model is list_settings.Model.OLD or not active(item):
        return NoPanel.ABSENT
    scan = the_list.list_folder_projections(keeper)
    rows = scan.rows
    members = [row for row in rows if row.summary.part_of == item.number]
    count = plan_state.counted(item, (row.summary for row in members))
    press = plan_press.read(keeper, item.id)
    titles = {row.number: row.summary.title for row in members}
    if isinstance(press, plan_press.CompletePress):
        titles.update((line.number, line.title) for line in press.lines)
    document = _read_document(item)
    numbers = document.numbers if isinstance(document, plan_sequence.SequencedPlan) else ()
    ordered = {number: titles[number] for number in numbers if number in titles}
    ordered.update((number, titles[number]) for number in sorted(titles.keys() - ordered.keys()))
    return PlanDetail({row.number: row for row in rows}, press,
                      PlanView(count, plan_state.approved(item), ()), ordered, document)


def _read_document(item: ListItem) -> plan_sequence.SequencedPlan | plan_document.NoDocument:
    path = plan_document.document(item)
    if not isinstance(path, Path):
        return path
    try:
        return plan_sequence.read(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeError):
        return plan_document.NoDocument.ABSENT


def _revision(keeper: staff.StaffId, item: ListItem, document: plan_sequence.SequencedPlan | plan_document.NoDocument) -> str:
    if isinstance(document, plan_document.NoDocument):
        return ""
    revision = document.revision
    if not plan_document.awaits_press(item, revision):
        return ""
    saved = plan_press.approved_text(keeper, revision)
    if not saved.exists():
        atomic_file.write_text_atomic(saved, document.text)
    return revision


def running(press: plan_press.Press, definition: workflow.Definition) -> str:
    if isinstance(press, plan_press.OpenPress):
        return definition.word(workflow.Button(press.button)) + " runs."
    return ""


def buttons(keeper: staff.StaffId, item: ListItem, definition: workflow.Definition, detail: PlanDetail) -> str:
    press = detail.press
    revision = press.revision if isinstance(press, plan_press.OpenPress) else _revision(keeper, item, detail.document)
    if not revision:
        return ""
    disabled = "disabled " if isinstance(press, plan_press.OpenPress) else ""
    return "".join(f'<button name="action" value="approve-plan" data-revision="{revision}" '
                   + f'{disabled}data-choice="{button.value}">{html.escape(definition.word(button))}</button>'
                   for button in workflow.Button)


def cells(item: ListSummary, badge: str, href: str) -> str:
    return ('<td><a data-list-linked-card aria-haspopup="dialog" '
            + f'href="{html.escape(href)}">#{item.number}</a> {html.escape(item.title)}</td>'
            + f'<td>{badge}</td>')


def box(detail: PlanDetail, render_cells: Callable[[the_list.ListProjection], str],
        definition: workflow.Definition, local_time: Callable[[datetime], str]) -> str:
    press = detail.press
    column = ""
    rows: list[str] = []
    if isinstance(press, plan_press.CompletePress):
        label = heading(press.button, definition, local_time(press.completed_at))
        column = f"<th>{html.escape(label)}</th>"
    for number, title in detail.ordered_titles.items():
        row = detail.rows.get(number)
        content = render_cells(row) if row else f"<td>{html.escape(title)}</td><td></td>"
        if isinstance(press, plan_press.CompletePress):
            content += f"<td>{html.escape(press.texts.get(number, ''))}</td>"
        rows.append(f'<tr data-plan-number="{number}">{content}</tr>')
    hidden = "" if rows or detail.view.approved else " hidden"
    return (f'<section class="plan-items" data-plan-items{hidden}><h3>Items · {detail.view.count.text}</h3>'
            + f'<table><thead><tr><th>Item</th><th>State</th>{column}</tr></thead><tbody>'
            + "".join(rows) + '</tbody></table></section>')


def heading(button: str, definition: workflow.Definition, time: str) -> str:
    return f"Result of {definition.word(workflow.Button(button))}, {time}"


STYLE = """<style>
.list-tell [data-plan-running]{font-size:13px;color:var(--ink-2)}
.list-item-fields .plan-items{margin:18px 0 0;padding:12px 14px;border:1px solid var(--line);
border-radius:10px;background:var(--card);min-width:0;overflow:auto}
.list-item-fields .plan-items h3{margin:0;color:var(--ink-2);font-size:13px}
.plan-items table{display:table;width:100%;min-width:0;border-collapse:collapse;table-layout:auto}
.plan-items table thead{display:table-header-group}
.plan-items table thead tr{display:table-row}
.plan-items table tbody{display:table-row-group;border:0;background:transparent;margin:0}
.list-item-fields .plan-items table :is(th,td){text-align:left}
.plan-items table :is(th,td){position:static;padding:5px 10px 5px 0;background:transparent;
white-space:normal;vertical-align:middle;line-height:1.5;border:0;color:var(--ink);font-size:14px}
.plan-items table thead th:not(:has(button)){font-size:12px;font-weight:400;color:var(--ink-3);padding:5px 10px 8px 0}
.plan-items table td{border-top:1px solid var(--line)}
.plan-items table :is(th,td):first-child{width:58%}
.plan-items table :is(th,td):nth-child(2){min-width:92px}
.plan-items table td:nth-child(3){color:var(--ink-2);font-size:13px}
.list-item-fields .plan-items table td a{color:var(--accent);font-size:inherit;font-weight:600;text-decoration:none}
.list-item-fields .plan-items table td a:is(:hover,:focus-visible){text-decoration:underline}
.plan-items .list-state{font-size:11px;height:20px;padding:0 8px}
@media(max-width:620px){
 .plan-items table :is(thead,tbody) tr:has(>:nth-child(3)){display:grid;grid-template-columns:minmax(0,1fr) 92px;align-items:center}
 .plan-items table tbody tr:has(>:nth-child(3)){border-top:1px solid var(--line)}
 .plan-items table tr:has(>:nth-child(3))>:is(th,td){width:auto;border-top:0}
 .plan-items table tr>:is(th,td):nth-child(3){grid-column:1/-1;padding-top:0}
}
</style>"""


SCRIPT = r'''
function showRunningPlan(controls){
 if(!controls.querySelector('[data-plan-running]')) return;
 controls.querySelectorAll('[value="approve-plan"]').forEach(button=>button.disabled=true);
}
function startRunningPlan(notice,label){
 const status=document.createElement('span');
 status.dataset.planRunning='';
 status.setAttribute('role','status');
 status.textContent=label+' runs.';
 notice.before(status);
}
function showPlanCount(cell,count){
 let note=cell.querySelector('[data-plan-count]');
 if(!count){note?.remove();return;}
 if(!note){
  note=document.createElement('small');
  note.dataset.planCount='';
  lastStateBadge(cell).after(note);
 }
 note.textContent=count;
}
'''
