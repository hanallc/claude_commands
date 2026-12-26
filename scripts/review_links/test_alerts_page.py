"""Test the Alerts page: row states, details, the one switch, the navigation mark and the page controls."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import active, registry, switch
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.production import duty_alert, producer_map, staff
from scripts.review_links import alerts_page, console_tune
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.review_links.setting_controls_test_support import assert_shared_switches

REPOSITORY = Path(__file__).resolve().parents[2]
SPEND = active.ActiveAlert("AWS spend reached the daily limit: $21 of $20.", 1_000.0, "New AWS work drains to natedev.",
                           "AWS daily limit reached.", "builds", "The day ends.", until=10_000.0)


def member(name: str, kind: staff.Kind) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(name), kind, name, staff.StaffRoot(),
                          current_session=staff.StaffId(f"{name}-session"))


class AlertsPageTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="alerts-page-test-")))
        config = self.root / "config"
        config.mkdir()
        for name in ("console", "change_review", "review_links"):
            _ = write_config_fixture(config / f"{name}.conf")
        _ = write_config_fixture(config / "console.conf", "owner.default=sdlc\n")
        _ = write_config_fixture(config / "machines.conf",
            "aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n"
            + "mac.platform=darwin\nmac.hosts=mac-host\n")
        files = {part.file for alert in registry.alerts() for part in (*alert.threshold, *alert.repeats)
                 if isinstance(part, registry.Setting)} | {file for file, _ in alerts_page.OWN_SETTINGS.values()}
        for name in files:
            _ = copy_config_file_fixture(REPOSITORY / "config" / f"{name}.conf", config / f"{name}.conf")
        # A fixture copy omits word values, so the test writes each switch value it reads.
        for file, key in alerts_page.OWN_SETTINGS.values():
            _ = write_config_fixture(config / f"{file}.conf", f"{key}=on\n")
        _ = write_config_fixture(config / f"{switch.FILE}.conf", f"{switch.KEY}={switch.NONE}\n")
        _ = write_config_fixture(config / "aws_target.conf",
                                 "notification_recipient=aws-notices\ncost_explorer_change_recipient=aws-cost-changes\n")
        _ = write_config_fixture(config / "review_links.conf", "unrouted_alert_recipient=unrouted-alerts\n")
        _ = write_config_fixture(config / "production_backup.conf", "failure_alert_recipient=backup-alerts\n")
        _ = write_config_fixture(config / "prompt_ledger.conf", "alert_to=prompt-ledger-alerts\n")
        _ = write_config_fixture(config / "settings.conf", "local_key_notice_to=settings-key-notices\n")
        _ = write_config_fixture(config / "showrunners.conf", "always=quota-notices\nfaults_to=showrunner-faults\n")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "XDG_STATE_HOME": str(self.root / "state"), "USER_ZONE": "America/New_York",
            "REVIEW_LINKS_ROOT": str(self.root / "reviews")})))

    def row(self, body: str, number: int) -> str:
        found = re.search(rf'<tr id="alert-{number}"[^>]*>.*?</tr>', body)
        assert found is not None, number
        return found.group(0)

    def test_rows_show_active_and_working_states(self) -> None:
        quiet = alerts_page.render(5_000.0).decode()
        self.assertNotIn('data-state="yellow"', quiet)
        self.assertNotIn('class="dot yellow"', quiet)
        for name in ("NixOS disk low", "Self-edit watch", "Mac floor wait"):
            with self.subTest(name=name):
                self.assertNotIn(name, quiet)

        active.record(21, SPEND)
        active.record(73, replace(SPEND, happened="A paid Cost Explorer read failed.", sent_to=""))
        body = alerts_page.render(5_000.0).decode()
        self.assertIn('data-state="red"', self.row(body, 21))
        self.assertIn("AWS spend reached the daily limit: $21 of $20.", body)
        detail = re.search(r'<tr class="detail" data-detail="73"[^>]*>.*?</tr>', body)
        assert detail is not None
        self.assertIn('<dt>Sent to</dt><dd>—</dd>', detail.group(0))
        self.assertIn('data-state="green"', self.row(body, 22))
        self.assertNotIn("data-open=", self.row(body, 22))
        self.assertNotIn('data-detail="22"', body)
        self.assertRegex(body, r'<details class="alerts-group" id="alerts-aws" data-section open>')
        self.assertRegex(body, r'<details class="alerts-group" id="alerts-disk" data-section>')
        self.assertEqual(body.count('class="chip"'), 2)
        self.assertEqual(body.count("<table class=\"alerts\">"), len(registry.SECTIONS))

    def test_the_index_and_the_details_show_groups_and_alerts_from_a_to_z(self) -> None:
        alert = next(iter(registry.alerts()))
        titles = ("Other", "zone 10", "disk", "Zone 2", "AWS")
        names = ("queue 10", "Queue 9", "alarm", "Zeta")
        groups = tuple(registry.Section(title, tuple(replace(alert, number=100 * place + part, name=name)
                                                     for part, name in enumerate(names)))
                       for place, title in enumerate(titles))
        with patch.object(registry, "SECTIONS", groups):
            body = alerts_page.render(5_000.0).decode()
        shown = ["AWS", "disk", "Other", "Zone 2", "zone 10"]
        self.assertEqual(re.findall(r'data-section-link>([^<]+)</a>', body), shown)
        self.assertEqual(re.findall(r'<span class="title">([^<]+)</span>', body), shown)
        self.assertEqual(re.findall(r'<i class="pad"></i>([^<]+)</span>', body),
                         ["alarm", "Queue 9", "queue 10", "Zeta"] * len(shown))

    def test_an_ended_record_shows_the_row_as_working(self) -> None:
        active.record(21, SPEND)
        body = alerts_page.render(10_000.0).decode()
        self.assertIn('data-state="green"', self.row(body, 21))

    def test_an_open_alert_names_the_present_member_and_shows_times_in_the_present_zone(self) -> None:
        holder = replace(member("builds", "showrunner"), id=staff.StaffId("0a18dbb7-e8f7-4641-93dd-bb2071ab9d7a"))
        midnight = datetime(2026, 12, 23, tzinfo=UTC).timestamp()
        active.record(21, replace(SPEND, notice=f"The daily limit applies until {active.time_mark(midnight)}. "
                                  + f"Sent to staff:{holder.id} · 4", sent_to=f"staff:{holder.id}"))
        renamed = staff.StaffSnapshot((replace(holder, name="gates"),))
        cases = ((renamed, "Asia/Ho_Chi_Minh", "gates", "Dec 23, 2026, 07:00 +07"),
                 (staff.StaffSnapshot((holder,)), "America/New_York", "builds", "Dec 22, 2026, 19:00 EST"),
                 (staff.StaffSnapshot(()), "America/New_York", "Name unavailable", "Dec 22, 2026, 19:00 EST"),
                 (staff.StaffRefused("fixture"), "America/New_York", "Name unavailable", "Dec 22, 2026, 19:00 EST"))
        for record, zone, name, end in cases:
            with (self.subTest(name=name, zone=zone, record=type(record).__name__),
                  patch.object(staff, "snapshot", side_effect=[record]), patch.dict(os.environ, {"USER_ZONE": zone})):
                body = alerts_page.render(5_000.0).decode()
                detail = re.search(r'<tr class="detail" data-detail="21"[^>]*>.*?</tr>', body)
                assert detail is not None
                self.assertIn(f"The daily limit applies until {end}. Sent to {name} · 4", detail.group(0))
                self.assertIn(f"<dt>Sent to</dt><dd>{name}</dd>", detail.group(0))
                self.assertNotIn(holder.id, detail.group(0))

    def test_active_disks_report_alert_opens_the_disks_repair_steps(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "disks.conf",
                                 f"output_folder={self.root / 'reviews' / 'disks'}\n")
        number = registry.DISKS_REPORT_ALERT
        active.record(number, active.ActiveAlert("The size report is missing.", 1_000.0, "Open the Disks repair steps",
                                                "The size report is missing.", "Alerts", registry.DISKS_REPORT_CLEARS))
        body = alerts_page.render(5_000.0).decode()
        self.assertIn('data-state="red"', self.row(body, number))
        self.assertIn('<a href="/console/?page=disks&amp;at.disks=%2Fdisks%2Fdisks.html%23disks-repair" '
                      + 'target="_top">Open the Disks repair steps</a>', body)
        active.clear(number)
        body = alerts_page.render(5_000.0).decode()
        self.assertIn('data-state="green"', self.row(body, number))
        self.assertNotIn("Open the Disks repair steps", body)

    def test_each_working_row_has_a_switch_and_the_rest_show_locked(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / f"{switch.FILE}.conf", f"{switch.KEY}=4\n")
        page = alerts_page.render()
        assert_shared_switches(self, page)
        body = page.decode()
        switchable = [alert for alert in registry.alerts() if alerts_page.switchable(alert)]
        self.assertEqual(body.count('class="setting-switch" role="switch"'), len(switchable))
        self.assertIn('aria-checked="false"', self.row(body, 4))
        self.assertIn('aria-checked="true"', self.row(body, 5))
        for number, name in ((6, "UPS"), (7, "GPU stopped"), (8, "Setup check")):
            with self.subTest(number=number):
                row = self.row(body, number)
                self.assertIn(f'role="switch" aria-checked="true" aria-label="{name} on"', row)
                self.assertIn(f'data-alert-switch="{number}"', row)
                self.assertNotIn("Locked", row)
        for number in alerts_page.OWN_SETTINGS:
            self.assertIn('aria-checked="true"', self.row(body, number))
        for alert in registry.alerts():
            if not alerts_page.switchable(alert):
                with self.subTest(alert=alert.number):
                    self.assertIn(f">{alert.switch.value}</span>", self.row(body, alert.number))
                    if alert.locked:
                        self.assertIn(f'title="{alert.locked}"', self.row(body, alert.number))

    def test_the_switch_saves_only_on_or_off(self) -> None:
        self.assertIsInstance(alerts_page.save_switch("4", "maybe"), console_tune.Refused)
        self.assertIsInstance(alerts_page.save_switch("9", "off"), console_tune.Refused)
        self.assertIsInstance(alerts_page.save_switch("99", "off"), console_tune.Refused)
        with patch.object(console_tune, "publish_setting", return_value=console_tune.Saved()) as publish:
            self.assertIsInstance(alerts_page.save_switch("4", "off"), console_tune.Saved)
            self.assertEqual(publish.call_args.args, (switch.FILE, switch.KEY, "4"))
            self.assertIsInstance(alerts_page.save_switch("1", "off"), console_tune.Saved)
            self.assertEqual(publish.call_args.args, (switch.FILE, switch.KEY, "1"))
            self.assertIsInstance(alerts_page.save_switch("18", "off"), console_tune.Saved)
            self.assertEqual(publish.call_args.args, (*alerts_page.OWN_SETTINGS[18], "off"))

        def publish_to_fixture(file: str, key: str, value: str, *, why: str, user_words: str) -> console_tune.Saved:
            del why, user_words
            _ = write_config_fixture(self.root / "config" / f"{file}.conf", f"{key}={value}\n")
            return console_tune.Saved()

        with patch.object(console_tune, "publish_setting", new=publish_to_fixture):
            for number in (6, 7, 8):
                with self.subTest(number=number):
                    self.assertIsInstance(alerts_page.save_switch(str(number), "off"), console_tune.Saved)
                    self.assertIn('aria-checked="false"', self.row(alerts_page.render().decode(), number))
                    self.assertIsInstance(alerts_page.save_switch(str(number), "on"), console_tune.Saved)
                    self.assertIn('aria-checked="true"', self.row(alerts_page.render().decode(), number))

    def test_the_navigation_mark_names_the_worst_state(self) -> None:
        self.assertEqual(alerts_page.nav_alert(5_000.0), {"level": "none", "name": ""})
        active.record(21, SPEND)
        self.assertEqual(alerts_page.nav_alert(5_000.0), {"level": "urgent", "name": "1 alert active"})

    def test_receiver_rows_use_the_configured_duty_and_list_only_eligible_staff(self) -> None:
        runner = replace(member("builds", "showrunner"), duties=(staff.Duty.AWS_NOTICES,))
        producer = replace(member("bob", "producer"), duties=(staff.Duty.AWS_COST_CHANGES,))
        unit = member("archive", "unit")
        exited = replace(member("exited", "unit"), exited=staff.Exited("1", "test", "Ended"))
        retired = replace(member("retired", "unit"), doc=staff.WrappedDoc("natedev", self.root / "retired.md"))
        owner = member("sdlc", "showrunner")
        staff_rows = staff.StaffSnapshot((runner, producer, unit, exited, retired, member("fix", "worker"), owner))
        with patch.object(staff, "snapshot", return_value=staff_rows) as snapshot:
            body = alerts_page.render().decode()
            snapshot.assert_called_once_with()
            for number in (21, 73, 74):
                self.assertIn('data-receiver-tip="builds holds the duty aws-notices"', self.row(body, number))
            self.assertIn('data-receiver-name>builds</span>', self.row(body, 21))
            for number in (25, 26):
                self.assertIn('data-receiver-tip="bob holds the duty aws-cost-changes"', self.row(body, number))
            self.assertIn('data-receiver-name>sdlc</span>', self.row(body, 42))
            self.assertIn('data-no-holder>No duty holder</span>', self.row(body, 42))
            self.assertIn('data-duty="unrouted-alerts"', self.row(body, 42))
            self.assertIn('data-duty="missing-agent-questions"', self.row(body, 42),
                          "Alert 42 does not name the missing-agent-questions holder.")
            self.assertIn('<div class="receiver-line">No session: <button', self.row(body, 42))
            self.assertNotIn("data-receiver=", self.row(body, 22))
            self.assertEqual(re.findall(r'data-recipient="([^"]+)"', body), ["builds", "sdlc", "bob", "archive"])
            _ = write_config_fixture(self.root / "config" / "aws_target.conf", "notification_recipient=aws-cost-changes\n")
            body = alerts_page.render().decode()
            for number in (21, 73, 74):
                self.assertIn('data-receiver-tip="bob holds the duty aws-cost-changes"', self.row(body, number))

    def test_unassigned_duty_keeps_the_move_control_when_the_console_owner_is_missing(self) -> None:
        record = staff.StaffSnapshot((member("builds", "showrunner"),))
        with patch.object(staff, "snapshot", return_value=record):
            body = alerts_page.render().decode()
        row = self.row(body, 21)
        self.assertIn('data-receiver="21" data-duty="aws-notices"', row)
        self.assertIn('data-holder="" data-current=""', row)
        self.assertIn('data-receiver-tip="No agent holds the duty aws-notices"', row)
        self.assertIn('>No duty holder</span>', row)
        self.assertIn('data-recipient="builds"', body)

    def test_every_receiver_shows_the_holder_of_the_duty_that_its_sender_uses(self) -> None:
        record = staff.StaffSnapshot((
            replace(member("builds", "showrunner"), duties=(staff.Duty.AWS_NOTICES,)),
            replace(member("bob", "producer"), duties=(staff.Duty.AWS_COST_CHANGES,)),
            replace(member("linus", "showrunner"), duties=(staff.Duty.UNROUTED_ALERTS, staff.Duty.BACKUP_ALERTS)),
            replace(member("sdlc", "showrunner"), duties=(staff.Duty.PROMPT_LEDGER_ALERTS,)),
            replace(member("natedev", "showrunner"), duties=(staff.Duty.MACHINE_OUTAGE_ALERTS, staff.Duty.DISK_FLOOR_ALERTS)),
        ))
        sender_duties = {number: duties for duties, numbers in (
            ((staff.Duty.MACHINE_OUTAGE_ALERTS,), (1, 66, 76)),
            ((staff.Duty.BUILD_QUEUE_ALERTS,), (2, 3, 15, 16, 56, 57, 58, 59)),
            ((staff.Duty.MACHINE_OUTAGE_ALERTS, staff.Duty.DISK_FLOOR_ALERTS), (10, 52)),
            ((staff.Duty.DISK_FLOOR_ALERTS,), (11, 50, 51)),
            ((staff.Duty.MACHINE_OUTAGE_ALERTS, staff.Duty.UNROUTED_ALERTS), (60,)),
            ((staff.Duty.BUILD_READING_ALERTS,), (55,)), ((staff.Duty.GATE_ALERTS,), (61,)),
            ((staff.Duty.BUILD_FOLDER_SWEEP_ALERTS,), (63,)), ((staff.Duty.AWS_GATE_FAULTS,), (68,)),
            ((staff.Duty.AWS_NOTICES,), (21, 69, 70, 73, 74, 77)), ((staff.Duty.AWS_COST_CHANGES,), (24, 25, 26)),
            ((staff.Duty.QUOTA_NOTICES,), (33,)), ((staff.Duty.SHOWRUNNER_FAULTS,), (36,)),
            ((staff.Duty.ACCOUNT_FAULTS,), (75,)), ((staff.Duty.UNROUTED_ALERTS,), (71,)),
            ((staff.Duty.UNROUTED_ALERTS, staff.Duty.MISSING_AGENT_QUESTIONS), (42,)),
            ((staff.Duty.BACKUP_ALERTS,), (43,)), ((staff.Duty.PROMPT_LEDGER_ALERTS,), (44,)),
            ((staff.Duty.SETTINGS_KEY_NOTICES,), (45,)), ((staff.Duty.CHANGE_RECORD_ALERTS,), (72,)),
            ((staff.Duty.VAULT_SAVE_ALERTS,), (78,)), ((staff.Duty.SAVE_FAULTS,), (79,)),
            ((staff.Duty.MOVE_FAULTS,), (82,)),
        ) for number in numbers}
        with patch.object(staff, "snapshot", return_value=record):
            body = alerts_page.render().decode()
        for alert in registry.alerts():
            with self.subTest(alert=alert.number):
                row = self.row(body, alert.number)
                duties = sender_duties.get(alert.number, ())
                self.assertEqual(re.findall(r'data-duty="([^"]+)"', row), list(duties))
                recipients = [duty_alert.recipient(duty, record) for duty in duties]
                self.assertEqual(re.findall(r'data-current="([^"]+)"', row), [recipient.staff_id for recipient in recipients])
                self.assertEqual(row.count("data-no-holder>"), sum(recipient.missing_duty is not None for recipient in recipients))
                for part in alert.receivers:
                    if isinstance(part, str):
                        self.assertIn(f"<span data-receiver-name>{part}</span>", row)

    def test_a_row_with_two_duties_and_a_phone_shows_and_moves_each_receiver(self) -> None:
        record = staff.StaffSnapshot((
            replace(member("builds", "showrunner"), duties=(staff.Duty.MACHINE_OUTAGE_ALERTS,)),
            replace(member("bob", "producer"), duties=(staff.Duty.DISK_FLOOR_ALERTS,))))
        with patch.object(staff, "snapshot", return_value=record):
            row = self.row(alerts_page.render().decode(), 10)
        self.assertIn('data-sort-to="builds · bob · phone"', row)
        self.assertIn('data-receiver-tip="builds holds the duty machine-outage-alerts"', row)
        self.assertIn('data-receiver-tip="bob holds the duty disk-floor-alerts"', row)
        self.assertEqual(row.count('class="receiver-line"'), 3)
        for duty in (staff.Duty.MACHINE_OUTAGE_ALERTS, staff.Duty.DISK_FLOOR_ALERTS):
            self.assertIn(f'id="alert-receiver-failure-10-{duty}"', row)
            with patch.object(staff, "move_duty", return_value=staff.DutyMove("builds", "bob")) as move:
                _ = alerts_page.move_receiver("10", duty, "bob")
            move.assert_called_once_with(duty, "bob")
        for number, duty in (("10", staff.Duty.GATE_ALERTS), ("5", staff.Duty.GATE_ALERTS)):
            with self.subTest(alert=number), self.assertRaises(staff.StaffRefused):
                _ = alerts_page.move_receiver(number, duty, "bob")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_a_build_hold_clear_names_the_producer_of_the_duty_holder(self) -> None:
        producer = member("bob", "producer")
        holder = replace(member("builds", "showrunner"), duties=(staff.Duty.BUILD_QUEUE_ALERTS,))
        mapped = producer_map.MappedProducer(producer, producer)
        for rows, producers, clear in (
            ((holder, producer), mapped, "Clear: <span data-receiver-name>bob</span>"),
            ((holder, producer), producer_map.NO_ROW, "Receiver unavailable"),
            ((producer,), mapped, "Receiver unavailable"),
        ):
            with (self.subTest(rows=len(rows), clear=clear), patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(rows)),
                  patch.object(producer_map, "producer_for", return_value=producers)):
                row = self.row(alerts_page.render().decode(), 65)
                self.assertIn(clear, row)
                self.assertEqual(row.count('class="receiver-line"'), 3)
                self.assertNotIn("data-receiver=", row)
        with self.assertRaises(staff.StaffRefused):
            _ = alerts_page.move_receiver("65", staff.Duty.BUILD_QUEUE_ALERTS, "bob")

    def test_receiver_menu_searches_marks_the_holder_and_keeps_the_refusal_reason(self) -> None:
        runner = replace(member("builds", "showrunner"), duties=(staff.Duty.AWS_NOTICES,))
        record = staff.StaffSnapshot((runner, member("bob", "producer"), member("archive", "unit")))
        _ = write_config_fixture(self.root / "config" / "console.conf", "owner.default=builds\n")
        with patch.object(staff, "snapshot", return_value=record):
            page = alerts_page.render().decode()
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) throw new Error(label);};
 const q=selector=>document.querySelector(selector);
 const nativeFetch=fetch,requests=[];
 window.fetch=async(url,options)=>{
  if(options?.method==='POST' && url===location.pathname){
   const form=new URLSearchParams(options.body);
   if(form.has('switch')) return new Response(JSON.stringify({reason:'The switch is held.'}),{status:400});
   requests.push(Object.fromEntries(form));
   if(requests.length===1) return new Response(JSON.stringify({reason:'bob: choose an active unit, showrunner, or producer'}),
    {status:400});
   return new Response(JSON.stringify({receiver:'bob'}));
  }
  if(url===location.pathname) return new Response('',{status:503});
  return nativeFetch(url,options);
 };
 const changed=(node,done)=>new Promise((resolve,reject)=>{
  const observer=new MutationObserver(()=>{if(done()){observer.disconnect();clearTimeout(deadline);resolve();}});
  const deadline=setTimeout(()=>{observer.disconnect();reject(new Error('The save did not update the page.'));},4000);
  observer.observe(node,{childList:true,characterData:true,subtree:true,attributes:true});
 });
 try{
  q('#alerts-aws').open=true;
  const button=q('[data-receiver="21"]'),menu=q('#alert-receiver-menu'),tip=q('#alert-receiver-tip');
  const main=q('main');
  check(main.classList.contains('page-wide') && getComputedStyle(main).maxWidth==='none','Use the wide table.');
  button.click();
  check(!menu.hidden && document.activeElement===q('[data-receiver-search]'),'Open and focus search at once.');
  check(!tip.hidden && tip.textContent==='builds holds the duty aws-notices','Show the duty tooltip.');
  check(q('[data-recipient="builds"]').getAttribute('aria-pressed')==='true','Mark the current receiver.');
  const counts=()=>[...menu.querySelectorAll('[data-receiver-count]')].map(node=>node.textContent).join(',');
  check(counts()==='1,1,1','Show each group count.');
  document.activeElement.value='BoB';document.activeElement.dispatchEvent(new Event('input'));
  check(counts()==='0,1,0' && q('[data-recipient="builds"]').hidden,'Filter each group by the search.');
  document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  check(menu.hidden && document.activeElement===button,'Escape restores focus to the receiver.');
  button.click();
  check(counts()==='1,1,1','Reopen with an empty search.');
  const status=q('#alert-receiver-failure-21-aws-notices');
  check(status?.parentElement===button.parentElement && status.classList.contains('action-failure'),
   'Put the error beside the receiver control.');
  const refusal=changed(status,()=>!status.hidden);
  q('[data-recipient="bob"]').click();
  check(button.dataset.holder==='bob' && button.querySelector('[data-receiver-name]').textContent==='bob',
   'Show the chosen receiver at the press.');
  await refusal;
  check(status.textContent.includes('bob: choose an active unit, showrunner, or producer'),'Show the refusal reason.');
  check(q('#alert-action-failure').hidden,'Keep the error at the receiver.');
  check(button.dataset.holder==='builds','Keep the holder after refusal.');
  button.click();
  const saved=changed(button,()=>button.dataset.holder==='bob');
  q('[data-recipient="bob"]').click();
  await saved;
  check(button.querySelector('[data-receiver-name]').textContent==='bob','Show the saved receiver.');
  check(status.hidden && requests.length===2 && requests.every(request=>
   request.alert==='21' && request.duty==='aws-notices' && request.recipient==='bob'),'Save only the selected duty move.');
  q('#alerts-disk').open=true;
  const floor=q('[data-receiver="10"][data-duty="disk-floor-alerts"]'),check10=q('[data-receiver="10"][data-duty="machine-outage-alerts"]');
  floor.click();
  const moved=changed(floor,()=>requests.length===3);
  q('[data-recipient="bob"]').click();
  await moved;
  check(requests[2].alert==='10' && requests[2].duty==='disk-floor-alerts','Save the duty of the pressed control.');
  check(check10.querySelector('[data-receiver-name]').textContent==='builds','Keep the other receiver of the row.');
  check(floor.closest('tr').dataset.sortTo==='builds · bob · phone','Sort by each receiver of the row.');
  check(q('[data-receiver="11"] [data-receiver-name]').textContent==='bob','Move each row of the duty.');
  const turn=q('[data-alert-switch]'),before=turn.getAttribute('aria-checked'),pageFailure=q('#alert-action-failure');
  const held=changed(pageFailure,()=>!pageFailure.hidden);
  turn.click();
  check(turn.getAttribute('aria-checked')!==before && !turn.disabled,'Move the switch at the press.');
  await held;
  check(turn.getAttribute('aria-checked')===before && pageFailure.textContent==='The switch is held.',
   'Move a refused switch back and show the refusal.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode(),
                                               window_size=(1440, 800)), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_filter_sort_fold_and_refresh_keep_what_the_user_chose(self) -> None:
        active.record(21, replace(SPEND, happened="First <reading>\nSecond reading", notice="First notice\nSecond notice"))
        page = alerts_page.render(5_000.0).decode()
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const q=selector=>document.querySelector(selector),all=selector=>[...document.querySelectorAll(selector)];
 const shownRows=()=>all('tr[data-state]').filter(row=>!row.hidden);
 const refresh=()=>new Promise((resolve,reject)=>{
  const view=q('[data-alerts]');
  const observer=new MutationObserver(()=>{if(view.isConnected) return;observer.disconnect();clearTimeout(deadline);resolve();});
  const deadline=setTimeout(()=>{observer.disconnect();reject(new Error('The page did not refresh.'));},4000);
  observer.observe(view.parentElement,{childList:true});
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 });
 try{
  check(q('#alerts-aws').open && !q('#alerts-disk').open,'open only the section with an active alert');
  q('[data-filter="red"]').click();
  check(shownRows().length===1 && shownRows().every(row=>row.dataset.state==='red'),'show only the active rows');
  check(all('[data-section]').filter(section=>!section.hidden).every(section=>section.open),'open each section with a shown row');
  check(q('#alerts-sessions').hidden,'hide a section with no shown row');
  q('[data-filter="red"]').click();
  check(shownRows().length===all('tr[data-state]').length && !q('#alerts-disk').open && q('#alerts-aws').open,
   'restore the rows and the open sections');
  const names=all('#alerts-aws tr[data-state]').map(row=>row.dataset.sortName);
  check(JSON.stringify(names)===JSON.stringify([...names].sort()),'sort by name from the start');
  check(all('th[data-sort="name"]').every(head=>head.getAttribute('aria-sort')==='ascending'),'mark the sorted head');
  q('#alerts-aws th[data-sort="name"] .sort').click();
  check(q('#alerts-aws th[data-sort="name"]').getAttribute('aria-sort')==='descending','reverse the sort');
  q('[data-open="21"]').click();
  const detail=q('[data-detail="21"]');
  check(!detail.hidden && detail.previousElementSibling.id==='alert-21','open the detail under its row');
  check(detail.querySelector('dd.happened').innerText==='First <reading>\\nSecond reading' &&
        detail.querySelector('dd.quote').innerText==='First notice\\nSecond notice',
   'show each line in What happened and Notice');
  q('[data-filter="red"]').click();
  await refresh();
  check(q('[data-filter="red"]').getAttribute('aria-pressed')==='true' && shownRows().length===1,'keep the filter after a refresh');
  check(!q('[data-detail="21"]').hidden,'keep the open detail after a refresh');
  check(q('#alerts-aws th[data-sort="name"]').getAttribute('aria-sort')==='descending','keep the sort after a refresh');
  q('[data-filter="red"]').click();
  q('[data-fold]').click();
  check(all('[data-section]').every(section=>section.open) && q('[data-fold]').dataset.fold==='collapse','expand all');
  q('[data-fold]').click();
  check(all('[data-section]').every(section=>!section.open),'collapse all');
  q('[data-section-link][href="#alerts-disk"]').click();
  check(q('#alerts-disk').open,'a section link opens its section');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>"""
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])


if __name__ == "__main__":
    _ = unittest.main()
