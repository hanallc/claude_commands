"""Show how an example item moves through each List workflow."""
from __future__ import annotations

import html
import json
import re
from dataclasses import asdict, dataclass, replace
from typing import Literal

from scripts.lib import conf
from scripts.production import workflow
from scripts.review_links import page_frame

PAGE_PATH = "/console/workflow.html"


def page_url() -> str:
    """Return the fixed page path for config/console.conf."""
    return PAGE_PATH


@dataclass(frozen=True)
class Event:
    actor: Literal["you", "agent", "list"]
    at: str
    title: str
    detail: str = ""
    mark: str = ""
    stop: bool = False
    count: str = ""
    seq: str = ""


@dataclass(frozen=True)
class Scenario:
    title: str
    mark: str
    events: tuple[Event, ...]


SCENARIOS: dict[str, dict[str, Scenario]] = {
    "code": {
        "normal": Scenario("The normal path", "", (
            Event("list", "new", "A new {types.bug} or {types.enhancement} arrives",
                  'It has no place in a queue yet. It waits for {buttons.work_on_now} or {buttons.add_to_queue}.'),
            Event("you", "queued", "You press {buttons.add_to_queue}",
                  'The owner takes it when it is the top ready item. {buttons.work_on_now} skips the queue.'),
            Event("agent", "design", "The owner starts it: {steps.design}",
                  'Mockup first, unless you said "no mockup". The mockup order sets the step.'),
            Event("list", "design", "The picture waits for your answer",
                  'The item stays in {steps.design}. The mark shows what it waits for.', mark="needs_me"),
            Event("you", "writing", "You approve the picture: {steps.writing}",
                  'The mark goes. The start of the work sets the step {steps.writing}.'),
            Event("agent", "reviewing", "{steps.reviewing}", 'The review pass sets the step.'),
            Event("agent", "testing", "{steps.testing}", 'The test gate sets the step.'),
            Event("agent", "merging", "{steps.merging}", 'The checkpoint sets the step.'),
            Event("agent", "proving", "{steps.proving}", 'The live proof sets the step.'),
            Event("list", "delivered", "{states.delivered}", 'One real use proved it.'),
            Event("list", "delivered", "It waits for your verdict",
                  'A {types.bug}: {buttons.works} or {buttons.not_fixed}. An {types.enhancement}: {buttons.close}.',
                  mark="needs_me"),
            Event("you", "closed", "You press {buttons.works} or {buttons.close}", 'Only you close an item.'),
        )),
        "needs": Scenario("{marks.needs_me}", "needs_me", (
            Event("list", "writing", "The item is in {steps.writing}",
                  'The agent finds that it needs a decision from you.'),
            Event("agent", "writing", "The agent asks you a question",
                  'The mark {marks.needs_me} comes on. The item does not move. Work that does not depend on your answer continues.',
                  mark="needs_me"),
            Event("you", "writing", "You answer", 'The mark goes. The item is where it was.'),
            Event("agent", "reviewing", "The work continues: {steps.reviewing}"),
        )),
        "wait": Scenario("{marks.waiting_on_question}", "waiting_on_question", (
            Event("list", "reviewing", "The item is in {steps.reviewing}", 'You want to know something about it.'),
            Event("you", "reviewing", "You ask a question on the item",
                  'The mark {marks.waiting_on_question} comes on. The item keeps its state and its step.',
                  mark="waiting_on_question"),
            Event("agent", "testing", "The work continues: {steps.testing}",
                  'The mark stays on the item until the agent answers.', mark="waiting_on_question"),
            Event("agent", "testing", "The agent answers", 'The mark changes to {marks.new_answer}.',
                  mark="new_answer"),
        )),
        "answer": Scenario("{marks.new_answer}", "new_answer", (
            Event("agent", "testing", "The agent answered your question",
                  'The item shows {marks.new_answer} until you read it.', mark="new_answer"),
            Event("agent", "merging", "The work continues: {steps.merging}", 'The mark does not hold the item.',
                  mark="new_answer"),
            Event("you", "merging", "You press {buttons.mark_read}",
                  'The mark goes. {buttons.ask_question_back} sets {marks.waiting_on_question} again.'),
        )),
        "blocked": Scenario("{marks.blocked}", "blocked", (
            Event("list", "queued", "The item is in the queue, after item #2530",
                  'Item #2530 is not {states.delivered}. The mark {marks.blocked} comes on by itself.',
                  mark="blocked", stop=True),
            Event("agent", "queued", "The owner skips it",
                  'The item keeps its place in the queue. The owner takes the next ready item.', mark="blocked",
                  stop=True),
            Event("list", "queued", "Item #2530 is {states.delivered}",
                  'The mark goes by itself. The item is ready.'),
            Event("agent", "design", "The owner starts it"),
        )),
        "paused": Scenario("{marks.paused}", "paused", (
            Event("list", "testing", "The item is in {steps.testing}"),
            Event("you", "testing", "You pause it",
                  'The mark {marks.paused} comes on. The item keeps its state and its step. No work runs on it.',
                  mark="paused", stop=True),
            Event("you", "testing", "You resume it", 'The mark goes. The item is where it was.'),
            Event("agent", "merging", "The work continues: {steps.merging}"),
        )),
        "notfixed": Scenario("{buttons.not_fixed}", "", (
            Event("list", "delivered", "A {types.bug} is {states.delivered}",
                  'It waits for {buttons.works} or {buttons.not_fixed}.', mark="needs_me"),
            Event("you", "writing", "You press {buttons.not_fixed}",
                  'The same item returns to {steps.writing}, with the same number. The log shows why.'),
            Event("agent", "reviewing", "The repair goes through each step again"),
        )),
    },
    "study": {
        "normal": Scenario("The normal path", "", (
            Event("list", "new", "A new {types.investigation} or {types.proposal} arrives",
                  'No mockup. You or an agent can ask for a {types.proposal}.'),
            Event("you", "queued", "You press {buttons.add_to_queue}", '{buttons.work_on_now} skips the queue.'),
            Event("agent", "investigating", "{steps.investigating}", 'The start of the work sets the step.'),
            Event("agent", "reporting", "{steps.reporting}", 'The report draft sets the step.'),
            Event("list", "delivered", "{states.delivered}: the report is linked on the item",
                  'It waits for you to read it.', mark="needs_me"),
            Event("you", "closed", "You press {buttons.close}",
                  'Or you turn it into an {types.enhancement} or a {types.bug}.'),
        )),
        "turn": Scenario("{buttons.turn_into}", "", (
            Event("list", "delivered", "The report is {states.delivered}", mark="needs_me"),
            Event("you", "port", "You press {buttons.turn_into_enhancement}",
                  'The type changes on the same item, with the same number. It continues in the {workflow.code} workflow at {states.new}.'),
        )),
        "needs": Scenario("{marks.needs_me}", "needs_me", (
            Event("list", "investigating", "The item is in {steps.investigating}"),
            Event("agent", "investigating", "The agent asks you a question", 'The item does not move.',
                  mark="needs_me"),
            Event("you", "investigating", "You answer", 'The mark goes.'),
            Event("agent", "reporting", "The work continues: {steps.reporting}"),
        )),
        "wait": Scenario("{marks.waiting_on_question}", "waiting_on_question", (
            Event("you", "investigating", "You ask a question on the item",
                  'The item keeps its state and its step.', mark="waiting_on_question"),
            Event("agent", "reporting", "The work continues: {steps.reporting}", mark="waiting_on_question"),
            Event("agent", "reporting", "The agent answers", 'The mark changes to {marks.new_answer}.',
                  mark="new_answer"),
        )),
        "answer": Scenario("{marks.new_answer}", "new_answer", (
            Event("agent", "reporting", "The agent answered your question", mark="new_answer"),
            Event("you", "reporting", "You press {buttons.mark_read}", 'The mark goes.'),
        )),
        "blocked": Scenario("{marks.blocked}", "blocked", (
            Event("list", "queued", "The item is after an item that is not {states.delivered}",
                  'The mark comes on by itself.', mark="blocked", stop=True),
            Event("list", "queued", "That item is {states.delivered}", 'The mark goes by itself.'),
            Event("agent", "investigating", "The owner starts it"),
        )),
        "paused": Scenario("{marks.paused}", "paused", (
            Event("you", "investigating", "You pause it", 'No work runs on it.', mark="paused", stop=True),
            Event("you", "investigating", "You resume it", 'The mark goes. The item is where it was.'),
        )),
    },
    "task": {
        "normal": Scenario("Three starts", "", (
            Event("you", "task_working", "Start 1: now",
                  'A {types.task} with no wait starts in {states.working} at once. There is no button.'),
            Event("you", "queued", "Start 2: after item N", 'The {types.task} is in the queue.'),
            Event("you", "scheduled", "Start 3: at a time",
                  'The {types.task} is {states.scheduled}. It waits for its time.'),
            Event("list", "task_working", "The time comes: {steps.task_working}"),
            Event("agent", "proving", "{steps.proving}", 'The live proof sets the step.'),
            Event("list", "delivered", "{states.delivered} with the proof"),
            Event("you", "closed", "You close it"),
        )),
        "repeat": Scenario("A repeat", "", (
            Event("list", "scheduled", "A {types.task} that repeats waits for its time",
                  'For example: each Monday at 09:00.'),
            Event("list", "task_working", "The time comes: {steps.task_working}"),
            Event("agent", "proving", "{steps.proving}"),
            Event("list", "delivered", "{states.delivered} with the proof"),
            Event("list", "scheduled", "It returns to {states.scheduled} by itself",
                  'It waits for the next time. You close it when the repeat must stop.'),
        )),
        "needs": Scenario("{marks.needs_me}", "needs_me", (
            Event("list", "task_working", "The {types.task} is in {steps.task_working}"),
            Event("agent", "task_working", "The agent asks you a question", 'The item does not move.',
                  mark="needs_me"),
            Event("you", "task_working", "You answer", 'The mark goes.'),
        )),
        "wait": Scenario("{marks.waiting_on_question}", "waiting_on_question", (
            Event("you", "task_working", "You ask a question on the {types.task}", mark="waiting_on_question"),
            Event("agent", "proving", "The work continues: {steps.proving}", mark="waiting_on_question"),
            Event("agent", "proving", "The agent answers", 'The mark changes to {marks.new_answer}.',
                  mark="new_answer"),
        )),
        "answer": Scenario("{marks.new_answer}", "new_answer", (
            Event("agent", "proving", "The agent answered your question", mark="new_answer"),
            Event("you", "proving", "You press {buttons.mark_read}", 'The mark goes.'),
        )),
        "blocked": Scenario("{marks.blocked}", "blocked", (
            Event("list", "queued", "The {types.task} is after item N, which is not {states.delivered}",
                  mark="blocked", stop=True),
            Event("list", "queued", "Item N is {states.delivered}", 'The mark goes by itself.'),
            Event("agent", "task_working", "The owner starts it"),
        )),
        "paused": Scenario("{marks.paused}", "paused", (
            Event("you", "scheduled", "You pause a {types.scheduled} {types.task}",
                  'Its time comes and nothing starts.', mark="paused", stop=True),
            Event("you", "scheduled", "You resume it", 'It waits for its next time.'),
        )),
    },
    "question": {
        "normal": Scenario("You ask", "", (
            Event("you", "working", "You ask a question",
                  'A {types.question} starts in {states.working} at once. It has no queue and no steps.',
                  mark="waiting_on_question"),
            Event("agent", "working", "The agent answers", mark="new_answer"),
            Event("you", "closed", "You press {buttons.mark_read}",
                  '{buttons.mark_read} closes a {types.question}.'),
        )),
        "needs": Scenario("An agent asks", "needs_me", (
            Event("agent", "working", "An agent asks you a question",
                  'The {types.question} shows {marks.needs_me}.', mark="needs_me"),
            Event("you", "closed", "You answer", 'Your answer closes it. The agent gets your words.'),
        )),
        "wait": Scenario("{buttons.ask_question_back}", "waiting_on_question", (
            Event("agent", "working", "The agent answered", mark="new_answer"),
            Event("you", "working", "You press {buttons.ask_question_back}",
                  'The {types.question} waits for the agent again.', mark="waiting_on_question"),
            Event("agent", "working", "The agent answers again", mark="new_answer"),
            Event("you", "closed", "You press {buttons.mark_read}"),
        )),
        "turn": Scenario("{buttons.turn_into}", "", (
            Event("list", "working", "The answer shows that this is work", mark="new_answer"),
            Event("you", "port", "You press {buttons.turn_into_bug}",
                  'The type changes on the same item, with the same number. It continues in the {workflow.code} workflow at {states.new}.'),
        )),
    },
    "plan": {
        "normal": Scenario("The normal path", "", (
            Event("agent", "new", "A producer writes the plan document",
                  'A {types.plan} is a sequence of items. Its owner is a producer.'),
            Event("list", "new", "The plan waits for your approval",
                  '{buttons.work_on_now}, {buttons.add_to_queue}, or {buttons.close}.', mark="needs_me"),
            Event("you", "queued", "You approve it",
                  'From here nobody sets the state of the plan. It is counted from its items.',
                  count='0 of 6 {states.closed}'),
            Event("list", "working", "One item is {states.working}, so the plan is {states.working}",
                  count='2 of 6 {states.closed}'),
            Event("list", "delivered", "The last item is proved, so the plan is {states.delivered}",
                  count='5 of 6 {states.closed}'),
            Event("you", "closed", "You close the plan", count='6 of 6 {states.closed}'),
        )),
        "seq": Scenario("The sequence of a plan", "", (
            Event("list", "queued", "The plan is approved. No item is started",
                  'Step 1 is ready. Each later step is {marks.blocked}.', count='0 of 6 {states.closed}', seq='qq bb bb'),
            Event("agent", "working", "The owners start the two items of step 1",
                  'Items in one step run in parallel. The plan is {states.working}.', count='0 of 6 {states.closed}',
                  seq='ww bb bb'),
            Event("list", "working", "One item of step 1 is {states.delivered}",
                  'Step 2 stays {marks.blocked}: not all items before it are {states.delivered}.',
                  count='0 of 6 {states.closed}', seq='dw bb bb'),
            Event("list", "working", "All of step 1 is {states.delivered}",
                  'The {marks.blocked} marks of step 2 go by themselves. Step 2 is ready.', count='1 of 6 {states.closed}',
                  seq='cd qq bb'),
            Event("you", "working", "Step 2 runs. You pause one item",
                  '{marks.paused} holds only that item. The other item continues.', count='2 of 6 {states.closed}',
                  seq='cc wp bb'),
            Event("list", "working", "Step 2 is {states.delivered}. Step 3 starts", count='3 of 6 {states.closed}',
                  seq='cc dc ww'),
            Event("list", "delivered", "The last item is proved", 'The plan is {states.delivered}.',
                  count='5 of 6 {states.closed}', seq='cc cc dc'),
            Event("you", "closed", "You close the plan", count='6 of 6 {states.closed}', seq='cc cc cc'),
        )),
        "paused": Scenario("{marks.paused}", "paused", (
            Event("you", "working", "You pause the plan",
                  'Each item of the plan that is not {states.delivered} gets the mark {marks.paused}.',
                  mark="paused", stop=True, count='2 of 6 {states.closed}'),
            Event("you", "working", "You resume it", 'The marks go. Each item is where it was.',
                  count='2 of 6 {states.closed}'),
        )),
    },
}

_SEQUENCE = (
    ("#2531", "The steps show on each item"),
    ("#2532", "A repair tool sets a wrong step right"),
    ("#2533", "The merge refuses work with no item"),
    ("#2534", "The test gate sets {steps.testing}"),
    ("#2535", "The new pages run at a second address"),
    ("#2536", "The cutover"),
)


@dataclass(frozen=True)
class Flow:
    key: str
    types: list[str]
    steps: list[str]
    scenarios: dict[str, Scenario]


@dataclass(frozen=True)
class Definition:
    words: dict[str, str]
    icons: dict[str, str]
    flows: list[Flow]
    sequence: list[tuple[str, str]]


def read() -> Definition:
    """Keep the live order. Supply missing settings from the repository."""
    with conf.one_read_per_file():
        model = workflow.read()
        settings = conf.read("workflow").values()
        defaults = conf.read(conf.repository_root() / "config/workflow.conf").values()
        for key, value in defaults.items():
            if not settings.get(key):
                settings[key] = value

    def entries(section: str) -> list[str]:
        return list(dict.fromkeys(key.split(".")[1] for key in settings if key.startswith(section + ".")))

    def active(section: str) -> list[str]:
        return [name for name in entries(section) if settings.get(f"{section}.{name}.old") != "yes"]

    words: dict[str, str] = {}
    for section in ("states", "marks", "types"):
        for name in entries(section):
            words[f"{section}.{name}"] = html.escape(model.shown(section, name))
    for section in ("workflow", "steps", "buttons"):
        for name in entries(section):
            key = f"{section}.{name}"
            words[key] = html.escape(settings[key + ".shown"])

    def fill(text: str) -> str:
        return re.sub(r"{([a-z_.]+)}", lambda match: words[match[1]], text)

    icons = {name: page_frame.icon_svg(settings[f"marks.{name}.icon"]) for name in active("marks")}
    flows: list[Flow] = []
    for key in active("workflow"):
        types = [name for name in active("types") if settings[f"types.{name}.workflow"] == key]
        steps = [part.strip() for part in settings[f"workflow.{key}.steps"].split(",") if part.strip() != "none"]
        for step in steps:
            if f"steps.{step}" not in words:
                raise KeyError(f"steps.{step}.shown")
        places = {"port", *entries("states"), *steps}
        scenarios: dict[str, Scenario] = {}
        for name, scenario in SCENARIOS[key].items():
            events = tuple(replace(event, title=fill(event.title), detail=fill(event.detail), count=fill(event.count))
                           for event in scenario.events if event.at in places)
            if events:
                scenarios[name] = Scenario(fill(scenario.title), scenario.mark, events)
        flows.append(Flow(key, types, steps, scenarios))
    return Definition(words, icons, flows, [(number, fill(title)) for number, title in _SEQUENCE])


def render() -> str:
    data = json.dumps(asdict(read()), ensure_ascii=False).replace("<", r"\u003c")
    return _PAGE.replace("__DATA__", data)


_PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Workflows</title>
<style>
:root{--bg:#121211;--panel:#1a1a19;--line:#2c2c2a;--ink:#ecebe6;--ink-2:#a9a8a1;--ink-3:#77766f;--accent:#7aa2ff}
body,main *{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 system-ui,sans-serif}
body{padding:18px 32px 20px;min-width:1400px}
main>.workflow-title{margin:0 0 10px}
.workflow-title{font-size:24px;font-weight:700}
.workflow-title span{color:var(--ink-2);font-weight:500;font-size:15px;margin-left:10px}
.tabs,.scen{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.scen{margin-top:10px}
.tabs button{all:unset;cursor:pointer;display:flex;gap:8px;align-items:center;padding:7px 14px;border-radius:9px;border:1px solid var(--line);background:var(--panel);font-weight:700;font-size:15px}
.tabs button small{font-weight:500;color:var(--ink-2);font-size:12px}
.tabs button[aria-pressed=true]{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent);background:#1c2740}
.scen b,.cap{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--ink-3);font-weight:700}
.scen b{margin-right:4px}
.scen button{all:unset;cursor:pointer;display:inline-flex;gap:6px;align-items:center;padding:3px 11px;border-radius:999px;font-size:13px;font-weight:600;border:1px solid var(--line);color:var(--ink-2)}
.scen button svg{width:14px;height:14px}
.scen button[aria-pressed=true]{color:#fff;border-color:#fff;background:#2c2c2a}
.panel{isolation:isolate;position:relative;margin-top:14px;border:1px solid var(--line);border-radius:14px;background:linear-gradient(180deg,#1c1c1b,#171716);padding:14px 22px 20px}
/* the data flow */
#lane{position:relative;display:flex;align-items:center;justify-content:center;gap:0;padding:96px 0 62px}
.box{position:relative;flex:none;width:128px;height:74px;border-radius:10px;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:17px;color:#fff;
 box-shadow:0 7px 0 var(--d),0 16px 22px #0009,inset 0 1px 0 #fff5;background:linear-gradient(180deg,var(--c1),var(--c));transition:filter .3s,box-shadow .3s}
.box .hd{position:absolute;top:-30px;left:0;right:0;text-align:center;font-size:11px;letter-spacing:.1em;color:var(--ink-3);font-weight:700;text-transform:uppercase}
.b-new{--c:#4f7ddb;--c1:#6b95ea;--d:#34569e}.b-queued{--c:#8a6fe0;--c1:#a48cf0;--d:#5c48a3}.b-scheduled{--c:#2fa79a;--c1:#49c2b4;--d:#1d6f66}
.b-delivered{--c:#3fae72;--c1:#59c98b;--d:#27784c}.b-closed{--c:#6d6c66;--c1:#8a8983;--d:#474642}.b-working{--c:#d99a2b;--c1:#f0b648;--d:#96691a;color:#231803}
.b-port{--c:#b36a1e;--c1:#d6883a;--d:#7a4610;width:118px;height:56px;font-size:15px;margin-left:34px}
.plat{position:relative;flex:none;display:flex;gap:8px;padding:12px 12px 34px;border-radius:12px;background:linear-gradient(180deg,#f0b648,#d99a2b);box-shadow:0 7px 0 #96691a,0 16px 22px #0009,inset 0 1px 0 #fff6}
.plat .hd{position:absolute;top:-30px;left:0;right:0;text-align:center;font-size:11px;letter-spacing:.1em;color:var(--ink-3);font-weight:700;text-transform:uppercase}
.plat .nm{position:absolute;bottom:6px;left:0;right:0;text-align:center;font-weight:800;color:#2a1d05;font-size:15px}
.stp{width:104px;height:56px;border-radius:8px;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:14px;color:#231803;background:linear-gradient(180deg,#fff0a8,#ffd166);box-shadow:0 4px 0 #c99a2e,inset 0 1px 0 #fff;transition:box-shadow .3s}
.here{filter:brightness(1.12)}.box.here{box-shadow:0 7px 0 var(--d),0 0 0 3px #fff,0 0 26px #fff6}.stp.here{box-shadow:0 4px 0 #c99a2e,0 0 0 3px #fff,0 0 22px #fff8}
.pipe{flex:none;width:44px;height:6px;border-radius:3px;position:relative;background:#8fb4ff33;overflow:hidden}
.pipe::before{content:"";position:absolute;inset:0;background:repeating-linear-gradient(90deg,transparent 0 10px,#8fb4ff 10px 22px);animation:run 0.9s linear infinite}
.pipe::after{content:""}
.stopped .pipe::before,.stopped #wires .e{animation-play-state:paused;opacity:.35}
@keyframes run{from{transform:translateX(-22px)}to{transform:translateX(0)}}
#wires{position:absolute;inset:0;pointer-events:none;overflow:visible}
#wires .e{fill:none;stroke-width:3;stroke-dasharray:10 12;animation:dash 0.9s linear infinite;stroke-linecap:round}
#wires .g{fill:none;stroke-width:9;opacity:.14}
#wires text{font-size:13px;font-weight:700}
@keyframes dash{to{stroke-dashoffset:-22}}
#tok{position:absolute;z-index:6;transform:translate(-50%,-100%);transition:left .7s cubic-bezier(.5,0,.3,1),top .7s cubic-bezier(.5,0,.3,1);display:flex;flex-direction:column;align-items:center;gap:5px}
#tok .card{background:#fff;color:#111;font-weight:800;font-size:15px;padding:4px 12px;border-radius:7px;box-shadow:0 5px 0 #b9b8b1,0 10px 18px #000a}
#tok .pin{width:2px;height:14px;background:#fff;margin-top:3px}
#mark{display:none;gap:6px;align-items:center;padding:3px 11px;border-radius:999px;font-size:13px;font-weight:700;border:1.5px solid;white-space:nowrap;background:#1a1a19;box-shadow:0 6px 18px #000a}
#mark svg{width:15px;height:15px}
#count{text-transform:lowercase;position:absolute;right:22px;top:14px;font-weight:700;background:#2c2c2a;border-radius:8px;padding:3px 12px;display:none}
/* the flow chart */
#chart{position:relative;display:grid;grid-template-columns:86px repeat(var(--n),minmax(0,1fr));row-gap:10px;column-gap:12px;margin-top:10px}
.who{font-size:12px;font-weight:700;color:var(--ink-2);display:flex;align-items:center;border-right:2px solid var(--line);min-height:88px}
.rowbg{grid-column:1/-1;border-radius:10px;background:#ffffff06}
.node{position:relative;z-index:2;align-self:center;border:1.5px solid #3a3a38;background:#222220;border-radius:10px;padding:7px 9px;font-size:12px;line-height:1.3;cursor:pointer;box-shadow:0 4px 0 #0f0f0e;min-height:64px;display:flex;flex-direction:column;gap:5px;justify-content:center;transition:all .3s;opacity:.62}
.node b{font-size:12.5px}.node .n{position:absolute;left:-9px;top:-9px;width:20px;height:20px;border-radius:50%;background:#3a3a38;font-size:11px;font-weight:800;display:flex;align-items:center;justify-content:center}
.node.past{opacity:.9}.node.cur{opacity:1;border-color:#fff;background:#2c2c2a;box-shadow:0 4px 0 #0f0f0e,0 0 0 2px #fff,0 0 24px #fff3}.node.cur .n{background:#fff;color:#111}
.node .mk{align-self:flex-start;display:inline-flex;gap:4px;align-items:center;font-size:11px;font-weight:700;border:1px solid;border-radius:999px;padding:0 7px}
.node .mk svg{width:11px;height:11px}.node .mv{align-self:flex-start;font-size:11px;font-weight:700;color:#f0b648}
#links{position:absolute;inset:0;pointer-events:none;overflow:visible;z-index:1}
#links path{fill:none;stroke:#77766f;stroke-width:2}
#links path.on{stroke:#fff}
#bar{display:flex;gap:18px;align-items:center;margin-top:14px;background:#1a1a19;border:1px solid var(--line);border-radius:12px;padding:12px 18px}
#bar .ctl{display:flex;gap:6px;flex:none}
#bar .ctl button{all:unset;cursor:pointer;min-width:38px;height:34px;padding:0 10px;border-radius:8px;border:1px solid var(--line);text-align:center;font-weight:700;background:#232321}
#bar .ctl button.play{background:#24559e;border-color:#24559e;min-width:64px}
#bar .n{flex:none;color:var(--ink-2);font-size:13px;font-weight:700;width:86px}
#bar .txt{flex:1;min-width:0}#bar .txt b{display:block;font-size:17px}#bar .txt span{color:var(--ink-2);font-size:14px}
#seq{display:none;gap:14px;margin-top:14px;align-items:flex-start}
#seq .col{flex:1;min-width:0}
#seq .lab{font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--ink-3);text-transform:uppercase;margin-bottom:6px}
#seq .lab.now{color:#f0b648}
.it{border:1px solid var(--line);border-left:3px solid #4b4b47;border-radius:8px;background:#20201e;padding:6px 10px;margin-bottom:6px;font-size:12.5px;display:flex;gap:8px;align-items:center;transition:all .4s}
.it b{color:var(--accent);font-weight:600}.it span.t{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{padding:1px 8px;border-radius:999px;font-size:11px;font-weight:700}
.s-new{border-left-color:#4f7ddb}.s-queued{border-left-color:#8a6fe0}.s-working{border-left-color:#f0b648}.s-delivered{border-left-color:#3fae72}.s-closed{border-left-color:#6d6c66;opacity:.55}
.p-new{background:#1c2a47;color:#8fb4ff}.p-queued{background:#2a2340;color:#b9a2ff}.p-working{background:#3a2c0d;color:#f0b648}.p-delivered{background:#143524;color:#6fd39b}.p-closed{background:#2c2c2a;color:#a9a8a1}.p-blocked{background:#3a2412;color:#ffb86b}
.node,.node .mk,.node .mv{min-width:0;max-width:100%;overflow-wrap:anywhere}
.node .mk svg{flex:none}
@media (max-width:1760px){
 .dense .node{padding-inline:3px}
 .dense .node b{font-size:clamp(11px,calc(1vw - 4px),12.5px)}
}
.box,.stp{overflow-wrap:anywhere;text-align:center}
@media (prefers-reduced-motion:reduce){
 .pipe::before,#wires .e{animation:none}
 #tok,.node,.box,.stp,.it{transition:none}
}
@media(max-width:640px){#bar{position:sticky;left:12px;width:calc(100vw - 24px);margin-left:-20px;flex-wrap:wrap;row-gap:8px}#bar .txt{flex:1 1 100%}}
</style></head><body>
<main class="page-wide">
<h1 class="workflow-title">Workflows <span>one workflow at a time, drawn from the workflow definition file</span></h1>
<div class="tabs" id="tabs"></div><div class="scen" id="scen"></div>
<div class="panel"><div class="cap">The data flow · where the item is</div><div id="count"></div>
 <div id="lane"></div><svg id="wires"></svg><div id="tok"><div id="mark"></div><div class="card" id="tokn"></div><div class="pin"></div></div></div>
<div class="panel"><div class="cap">The flow chart · what happens, and who does it</div>
 <div id="chart"></div><div id="seq"></div></div>
<div id="bar"><div class="ctl"><button id="back" aria-label="Back">‹</button><button id="play" class="play">Play</button><button id="next" aria-label="Next">›</button></div>
 <div class="n" id="num"></div><div class="txt"><b id="ct"></b><span id="cs"></span></div></div>
</main>
<script>
(() => {
const DATA = __DATA__;
const {words, icons, flows, sequence} = DATA;
const colors = {
  needs_me:'#ff8f8f', waiting_on_question:'#c2d4ff', new_answer:'#8fd0ff',
  blocked:'#ffb86b', paused:'#c9c8c1'
};
const actors = [['you','You'], ['agent','The agent'], ['list','The List']];
const headers = {new:'Start', scheduled:'Start', queued:'Queue', delivered:'Proved', closed:'Done'};
const $ = id => document.getElementById(id);
const state = key => words['states.' + key];
const place = key => key === 'port' ? 'a different workflow' : state(key) ?? words['steps.' + key];
let flow, scenario, step, timer;
const frames = () => flow.scenarios[scenario].events;

function buildLane() {
  const pipe = '<div class="pipe"></div>';
  const box = key => `<div class="box b-${key}" data-at="${key}"><span class="hd">${headers[key] ?? state(key)}</span>${state(key)}</div>`;
  const lane = [];
  if (flow.key !== 'question') lane.push(box(flow.key === 'task' ? 'scheduled' : 'new'), box('queued'));
  if (flow.steps.length) {
    const steps = flow.steps.map(key =>
      `<div class="stp">${words['steps.' + key]}</div>`).join('');
    lane.push(`<div class="plat" id="plat"><span class="hd">${state('working')}: the steps</span>${steps}<span class="nm">${state('working')}</span></div>`);
  } else {
    lane.push(box('working'));
  }
  if (flow.key !== 'question') lane.push(box('delivered'));
  lane.push(box('closed'));
  const port = flow.scenarios.turn ? `<div class="box b-port" data-at="port">${words['buttons.turn_into']}</div>` : '';
  $('lane').innerHTML = lane.join(pipe) + port;
  $('lane').querySelectorAll('.stp').forEach((box, i) => { box.dataset.at = flow.steps[i]; });
  $('tokn').innerHTML = flow.key === 'plan' ? words['types.plan'] + ' #1103' : '#2531';
}

const el = at => $('lane').querySelector(`[data-at="${at}"]`);
function rel(element) {
  const panel = $('lane').parentElement.getBoundingClientRect();
  const r = element.getBoundingClientRect();
  return {x:r.left-panel.left, y:r.top-panel.top, w:r.width, h:r.height, cx:r.left-panel.left+r.width/2};
}
function wires(){let s='';const line=(d,c,label,lx,ly)=>{s+=`<path class="g" d="${d}" stroke="${c}"/><path class="e" d="${d}" stroke="${c}"/>`;if(label)s+=`<text x="${lx}" y="${ly}" fill="${c}" text-anchor="middle">${label}</text>`};
 if(flow.key !== 'question'){const a=rel(el(flow.key === 'task' ? 'scheduled' : 'new')),w=rel($('plat')||el('working'));const y=a.y-50;
  line(`M${a.cx} ${a.y-2} V${y+8} Q${a.cx} ${y} ${a.cx+8} ${y} H${w.x+30} Q${w.x+38} ${y} ${w.x+38} ${y+8} V${w.y-2}`,'#c9d8ff',flow.key==='task'?'Start now':words['buttons.work_on_now'],(a.cx+w.x+38)/2,y-7)}
 if(flow.key === 'task'){const d=rel(el('delivered')),a=rel(el('scheduled'));const y=d.y+d.h+34;
  line(`M${d.cx} ${d.y+d.h+9} V${y-8} Q${d.cx} ${y} ${d.cx-8} ${y} H${a.cx+8} Q${a.cx} ${y} ${a.cx} ${y-8} V${a.y+a.h+11}`,'#5fd6c0','A repeat returns to ' + state('scheduled'),(d.cx+a.cx)/2,y+18)}
 if(flow.scenarios.turn){
  const label = flow.key === 'study' ? 'To the ' + words['workflow.code'] + ' workflow, with the same number'
    : 'To a different workflow, with the same number';
  const d=rel(el(flow.key === 'study'?'delivered':'working')),p=rel(el('port'));const y=d.y+d.h+34;
  line(`M${d.cx} ${d.y+d.h+9} V${y-8} Q${d.cx} ${y} ${d.cx+8} ${y} H${p.cx-8} Q${p.cx} ${y} ${p.cx} ${y-8} V${p.y+p.h+11}`,'#ffb86b',label,(d.cx+p.cx)/2,y+18)}
 $('wires').innerHTML=s}

function buildChart() {
  const events = frames();
  const used = actors.filter(([key]) => events.some(event => event.actor === key));
  const chart = $('chart');
  chart.classList.toggle('dense', events.length >= 12);
  chart.style.setProperty('--n', events.length);
  const rows = used.map(([key, name], i) =>
    `<div class="rowbg" style="grid-row:${i+1}"></div><div class="who" style="grid-row:${i+1};grid-column:1">${name}</div>`);
  const nodes = events.map(({actor, at, title, mark}, i) => {
    const row = used.findIndex(([key]) => key === actor) + 1;
    const previous = events[i-1];
    let info = '';
    if (previous) {
      info = previous.at === at
        ? `<span class="mv" style="color:#a9a8a1">stays in ${place(at)}</span>`
        : `<span class="mv">moves to ${place(at)}</span>`;
    }
    if (mark) {
      info += `<span class="mk" style="color:${colors[mark]}">${icons[mark] ?? ''}${words['marks.' + mark]}</span>`;
    } else if (previous?.mark) {
      info += '<span class="mk" style="color:#77766f;border-color:#4b4b47">mark gone</span>';
    }
    return `<div class="node" data-i="${i}" style="grid-row:${row};grid-column:${i+2}"><span class="n">${i+1}</span><b>${title}</b>${info}</div>`;
  });
  chart.innerHTML = rows.join('') + nodes.join('') + '<svg id="links"></svg>';
}
function links(){const C=$('chart'),p=C.getBoundingClientRect();const ns=[...C.querySelectorAll('.node')];let s='<defs><marker id="ah" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0 0L8 4L0 8z" style="fill:#c9c8c1;stroke:none"/></marker></defs>';
 for(let i=1;i<ns.length;i++){const a=ns[i-1].getBoundingClientRect(),b=ns[i].getBoundingClientRect();const x1=a.right-p.left,y1=a.top-p.top+a.height/2,x2=b.left-p.left-2,y2=b.top-p.top+b.height/2,mx=(x1+x2)/2;
  s+=`<path class="${i<=step?'on':''}" marker-end="url(#ah)" d="M${x1} ${y1} H${mx} V${y2} H${x2}"/>`}
 $('links').innerHTML=s}

const itemStates = {
  q:['queued'], w:['working'], d:['delivered'], c:['closed'],
  b:['queued','blocked'], p:['working','paused']
};
function showSequence(seq) {
  const panel = $('seq');
  panel.style.display = seq ? 'flex' : 'none';
  if (!seq) return;
  const columns = seq.split(' ');
  const firstOpen = columns.findIndex(column => /[^c]/.test(column));
  let index = 0;
  function item(code) {
    const [key, mark] = itemStates[code];
    const [number, title] = sequence[index++];
    const badge = mark ? `<span class="pill p-${mark === 'blocked' ? 'blocked' : 'closed'}">${words['marks.' + mark]}</span>` : '';
    return `<div class="it s-${key}"><b>${number}</b><span class="t">${title}</span><span class="pill p-${key}">${state(key)}</span>${badge}</div>`;
  }
  panel.innerHTML = columns.map((column, i) => {
    const now = i === firstOpen;
    return `<div class="col"><div class="lab ${now ? 'now' : ''}">Sequence step ${i+1}${now ? ' · now' : ''}</div>${[...column].map(item).join('')}</div>`;
  }).join('');
}

function show() {
  const event = frames()[step];
  document.querySelector('.here')?.classList.remove('here');
  const current = el(event.at);
  current.classList.add('here');
  const r = rel(current);
  $('tok').style.left = r.cx + 'px';
  $('tok').style.top = (r.y-4) + 'px';
  const mark = $('mark');
  mark.style.display = event.mark ? 'flex' : 'none';
  if (event.mark) {
    mark.style.color = colors[event.mark];
    mark.innerHTML = (icons[event.mark] ?? '') + words['marks.' + event.mark];
  }
  $('lane').parentElement.classList.toggle('stopped', event.stop);
  $('count').style.display = event.count ? 'block' : 'none';
  $('count').innerHTML = event.count;
  $('ct').innerHTML = event.title;
  $('cs').innerHTML = event.detail;
  $('num').textContent = 'Step ' + (step+1) + ' of ' + frames().length;
  document.querySelectorAll('.node').forEach((node, i) => {
    node.classList.toggle('cur', i === step);
    node.classList.toggle('past', i < step);
  });
  links();
  showSequence(event.seq);
  const hash = '#' + flow.key + '/' + scenario + '/' + step;
  if (location.hash !== hash) {
    history.replaceState(null, '', hash);
    if (parent !== window) parent.postMessage('console-place', location.origin);
  }
}

function pick(selected, key, index = 0) {
  stopPlay();
  flow = selected;
  scenario = Object.hasOwn(flow.scenarios, key) ? key : 'normal';
  step = Math.max(0, Math.min(index, frames().length - 1));
  $('tabs').innerHTML = flows.map((tab, i) => {
    const types = tab.types.map(type => words['types.' + type]).join(', ');
    return `<button data-i="${i}" aria-pressed="${tab === flow}">${words['workflow.' + tab.key]}<small>${types}</small></button>`;
  }).join('');
  $('scen').innerHTML = '<b>Show</b>' + Object.entries(flow.scenarios).map(([name, {title, mark}]) => {
    const icon = icons[mark] ? icons[mark].replace('currentColor', colors[mark]) : '';
    return `<button data-k="${name}" aria-pressed="${name === scenario}">${icon}${title}</button>`;
  }).join('');
  buildLane();
  buildChart();
  wires();
  show();
}

function stopPlay() {
  clearInterval(timer);
  timer = null;
  $('play').textContent = 'Play';
}
function go(index) {
  if (index < 0 || index >= frames().length) return stopPlay();
  step = index;
  show();
}
$('tabs').onclick = event => {
  const button = event.target.closest('button');
  if (button) pick(flows[button.dataset.i], scenario);
};
$('scen').onclick = event => {
  const button = event.target.closest('button');
  if (button) pick(flow, button.dataset.k);
};
$('chart').onclick = event => {
  const node = event.target.closest('.node');
  if (node) {
    stopPlay();
    go(+node.dataset.i);
  }
};
$('next').onclick = () => { stopPlay(); go(step+1); };
$('back').onclick = () => { stopPlay(); go(step-1); };
$('play').onclick = () => {
  if (timer) return stopPlay();
  if (step === frames().length-1) go(0);
  $('play').textContent = 'Pause';
  timer = setInterval(() => go(step+1), 2400);
};
addEventListener('keydown', event => {
  if (document.querySelector('dialog[open]')) return;
  if (event.key === 'ArrowRight') $('next').click();
  if (event.key === 'ArrowLeft') $('back').click();
});
addEventListener('resize', () => { wires(); show(); });
function openAddress() {
  const [key, name, index] = location.hash.slice(1).split('/');
  pick(flows.find(tab => tab.key === key) ?? flows[0], name, parseInt(index, 10) || 0);
}
addEventListener('hashchange', openAddress);
openAddress();
})();
</script></body></html>
'''
