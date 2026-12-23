"""Show a Plan and the results of its latest approval on the List page."""

import html
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from scripts.direct import plan_sequence
from scripts.lib import atomic_file
from scripts.production import list_records, list_settings, new_records, plan_approval, plan_document, plan_state
from scripts.production import record_store, staff, the_list, workflow
from scripts.production.list_records import ItemMark, ItemState, ItemType, ListItem, ListSummary, PlanApproved


@dataclass(frozen=True)
class PlanView:
    count: plan_state.PlanCount
    approved: bool
    revisions: tuple[tuple[int, str], ...]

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


def page_views(rows: Iterable[tuple[str, staff.StaffId, ListItem | ListSummary, str]],
               folder: Callable[[staff.StaffId], Path]) -> dict[str, PlanView]:
    plans: dict[str, tuple[Path, ListItem | ListSummary]] = {}
    groups: dict[tuple[Path, int], list[tuple[ListItem | ListSummary, str]]] = {}
    for key, keeper, item, revision in rows:
        if isinstance(item.part_of, int):
            groups.setdefault((folder(keeper), item.part_of), []).append((item, revision))
        if active(item):
            plans[key] = folder(keeper), item
    views: dict[str, PlanView] = {}
    for key, (path, plan) in plans.items():
        members = groups.get((path, plan.number), [])
        views[key] = PlanView(plan_state.counted(plan, (item for item, _ in members)), plan_state.approved(plan),
                              tuple(sorted((item.number, revision) for item, revision in members)))
    return views


@dataclass(frozen=True)
class PlanDetail:
    rows: Mapping[int, the_list.ListProjection]
    complete: bool
    view: PlanView
    members: tuple[the_list.ListProjection, ...]


class NoPanel(Enum):
    ABSENT = "no Plan panel"


def load(keeper: staff.StaffId, item: ListItem, model: list_settings.Model) -> PlanDetail | NoPanel:
    if model is list_settings.Model.OLD or not active(item):
        return NoPanel.ABSENT
    scan = the_list.list_folder_projections(keeper)
    rows = scan.rows
    members = tuple(sorted((row for row in rows if row.summary.part_of == item.number), key=lambda row: row.number))
    count = plan_state.counted(item, (row.summary for row in members))
    return PlanDetail({row.number: row for row in rows}, not (scan.unindexed or scan.unreadable),
                      PlanView(count, plan_state.approved(item), ()), members)


def buttons(keeper: staff.StaffId, item: ListItem, definition: workflow.Definition) -> str:
    path = plan_document.document(item)
    if not isinstance(path, Path):
        return ""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return ""
    revision = plan_sequence.read(text).revision
    last = next((entry.what.revision for entry in reversed(item.log) if isinstance(entry.what, PlanApproved)), "")
    if revision == last:
        return ""
    saved = plan_approval.approved_text(keeper, revision)
    if not saved.exists():
        atomic_file.write_text_atomic(saved, text)
    return "".join(f'<button name="action" value="approve-plan" data-revision="{revision}" '
                   + f'data-choice="{button.value}">{html.escape(definition.word(button))}</button>'
                   for button in workflow.Button)


def cells(item: ListSummary, badge: str, href: str) -> str:
    return ('<td><a data-list-linked-card aria-haspopup="dialog" '
            + f'href="{html.escape(href)}">#{item.number}</a> {html.escape(item.title)}</td>'
            + f'<td>{badge}</td>')


def box(detail: PlanDetail, render_cells: Callable[[the_list.ListProjection], str]) -> str:
    rows = [f'<tr data-plan-number="{row.number}">{render_cells(row)}</tr>' for row in detail.members]
    hidden = "" if rows or detail.view.approved else " hidden"
    return (f'<section class="plan-items" data-plan-items{hidden}><h3>Items · {detail.view.count.text}</h3>'
            + '<table><thead><tr><th>Item</th><th>State</th></tr></thead><tbody>'
            + "".join(rows) + '</tbody></table></section>')


def heading(button: str, definition: workflow.Definition, time: str) -> str:
    return f"Result of {definition.word(workflow.Button(button))}, {time}"


def results(approval: plan_approval.PlanApprovalResult, items: Mapping[int, ListSummary],
            members: staff.StaffSnapshot, after: Callable[[ListSummary], str], *,
            complete: bool, definition: workflow.Definition) -> dict[int, str]:
    moved = {line.number for line in approval.lines if isinstance(line.result, plan_approval.Moved)}
    owners = {item.owner for item in items.values() if complete and item.number in moved
              and not isinstance(item.owner, list_records.UnassignedOwner)}
    ranks = {row.item.number: row.place for owner in owners
             for row in the_list.owner_queue(owner, items.values(), members) if row.place is not None}
    words: dict[int, str] = {}
    for line in approval.lines:
        match line.result:
            case plan_approval.Started():
                word = "Started"
            case plan_approval.Moved():
                rank = ranks.get(line.number)
                word = f"Rank {rank}" + after(items[line.number]) if rank is not None else definition.word(ItemState.QUEUED)
            case plan_approval.Unchanged(reason):
                word = "No change" if reason in ItemState else reason
            case plan_approval.Failed(error):
                word = error
        words[line.number] = word
    return words


STYLE = """<style>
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
</style>"""


SCRIPT = r'''
const planResults=new Map();
function rememberPlanResult(key,result,button){
 const failed=result.plan_lines.filter(line=>line.result==='failed').length;
 const message=failed ? failed+(failed===1 ? ' line failed. ' : ' lines failed. ')+'Press '+button.textContent+' again.' : '';
 planResults.set(key,{heading:result.plan_heading,lines:result.plan_lines,rows:result.plan_rows});
 return message;
}
function showPlanResult(item,detail){
 const result=planResults.get(item.dataset.key);
 if(!result) return;
 const box=detail.querySelector('[data-plan-items]');
 if(!box) return;
 box.hidden=false;
 const table=box.querySelector('table'),body=table.tBodies[0];
 const head=table.tHead.rows[0];
 if(head.cells.length===2) head.append(document.createElement('th'));
 head.cells[2].textContent=result.heading;
 const rows=new Map([...body.rows].map(row=>[Number(row.dataset.planNumber),row]));
 for(const line of result.lines){
  if(rows.has(line.number)) continue;
  const next=[...body.rows].find(row=>Number(row.dataset.planNumber)>line.number);
  const row=body.insertRow(next?.sectionRowIndex ?? -1);
  row.dataset.planNumber=line.number;
  const cells=result.rows?.[line.number];
  if(cells) row.innerHTML=cells;
  else{
   row.insertCell().textContent=line.title;
   row.insertCell();
  }
  rows.set(line.number,row);
 }
 const words=new Map(result.lines.map(line=>[line.number,line.text]));
 for(const [number,row] of rows){
  const cell=row.cells[2] ?? row.insertCell();
  cell.textContent=words.get(number) ?? '';
 }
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
