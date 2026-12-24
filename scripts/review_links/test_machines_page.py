"""Test the settings, lists and deploy Task on Machines."""

from dataclasses import asdict, replace
from collections.abc import Mapping
from contextlib import nullcontext, redirect_stderr
from decimal import Decimal
from html import unescape
from http.client import HTTPConnection
from http.server import HTTPServer
from io import StringIO
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest import mock
from types import SimpleNamespace
from typing import cast
from urllib.parse import urlencode
from uuid import uuid4

from scripts.aws_target import instance_catalog, ledger, machines
from scripts.lib import conf, waiting_rows
from scripts.production import list_records, staff, the_list
from scripts.review_links import console_tune, for_you, machines_page, new_item, page_frame, save_receipts, send_hold, serve
from scripts.review_links.browser_test_support import shared_chrome

MERGE = machines_page.ListName.MACHINES
HANA_GPU = machines_page.ListName.TEST_MACHINES
# Report the column count, and each word in a table that wraps inside itself or goes over the edge of its cell.
LAYOUT_PROBE = r'''<script>
const faults = [];
for (const cell of document.querySelectorAll('.machine-grid :is(td,th)')) {
 const edge = cell.getBoundingClientRect().right + 0.5;
 const texts = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
 for (let text; (text = texts.nextNode());) for (const word of text.data.matchAll(/\S+/g)) {
  const range = document.createRange();
  range.setStart(text, word.index); range.setEnd(text, word.index + word[0].length);
  const boxes = [...range.getClientRects()].filter(box => box.width);
  if (new Set(boxes.map(box => Math.round(box.top))).size > 1) faults.push('broken ' + word[0]);
  if (boxes.some(box => box.right > edge)) faults.push('over ' + word[0]);
 }
 for (const child of cell.querySelectorAll('*'))
  if (child.getBoundingClientRect().right > edge) faults.push('over ' + child.tagName);
}
const layout = document.createElement('output'); layout.id = 'layout';
layout.textContent = JSON.stringify({
 columns: getComputedStyle(document.querySelector('.machine-grid')).gridTemplateColumns.split(' ').length, faults});
document.body.append(layout);
</script>'''


# Run the page script with two AWS lanes and one price cap. `served` is the page that the next read gets.
READ_HARNESS = r'''
const assert = require('node:assert/strict');
const listeners = new Map(), inert = {addEventListener() {}};
const outputs = [];
const makeCell = line => {
 const cell = {};
 cell.querySelector = selector => selector === '[data-real-limit]' ? line
  : outputs.find(output => output.cell === cell && '.' + output.className === selector);
 cell.append = output => {
  output.cell = cell;
  output.remove = () => {outputs.splice(outputs.indexOf(output),1);};
  outputs.push(output);
 };
 return cell;
};
const textOf = (cell,name = 'save-error') => cell.querySelector('.' + name)?.textContent;
const line = {dataset:{realLimit:'hana-gpu.hana'},textContent:'old'};
const repositories = {textContent:'hana'};
const makeLane = (name,shown,setting) => {
 const cell = makeCell(null), step = {};
 const lane = {dataset:{lane:name,shown,setting},cell,closest: () => cell,
  querySelector: selector => selector === 'input' ? lane.input : step};
 lane.input = {value:shown,matches: selector => selector.includes('data-lane'),closest: () => lane};
 return lane;
};
const rust = makeLane('work.aws.rust','4','4'), gpu = makeLane('work.aws.gpu','4','6');
const served = {limit:'',repositories:'hana',rust:{shown:'4',setting:'4'},gpu:{shown:'4',setting:'6'}};
const page = {
 querySelectorAll: selector => selector === '[data-real-limit]' ? [line] : selector === '[data-lane]' ? [rust,gpu]
  : outputs.filter(output => '.' + output.className === selector),
 querySelector: selector => selector === 'dialog' ? {querySelector: () => inert}
  : selector === '[data-rust-repositories]' ? repositories : inert,
 addEventListener: (name, handler) => listeners.set(name,handler),
};
global.document = {querySelector: () => page,createElement: () => ({setAttribute() {}})};
global.CSS = {escape: value => value};
global.DOMParser = class {
 parseFromString() {
  return {querySelector: selector => ({
   '[data-real-limit="hana-gpu.hana"]':{textContent:served.limit},
   '[data-rust-repositories]':{textContent:served.repositories},
   '[data-lane="work.aws.rust"]':{dataset:served.rust},
   '[data-lane="work.aws.gpu"]':{dataset:served.gpu},
  })[selector]};
 }
};
// Each read waits until the test answers it.
const reads = [], saves = [];
global.fetch = () => new Promise((resolve,reject) => reads.push({
 answer: () => resolve({ok:true,text: async () => ''}),fail: () => reject(new Error('offline'))}));
let reply = fields => ({response:{ok:true},result:{live_value:fields.value}});
global.requestSettingSave = async fields => {saves.push(fields); return reply(fields);};
const settle = () => new Promise(setImmediate);
const type = (lane,value) => {lane.input.value = value; listeners.get('change')({target:lane.input});};
const sent = () => saves.map(({key,value,shown_value}) => [key.split('.').at(-1),value,shown_value]);
const READ_FAILED = 'Refresh Machines to see the current values.';
'''


class MachinesPageTests(unittest.TestCase):
    def run_page_script(self, steps: str) -> None:
        """Run the steps against the page script."""
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        script = (READ_HARNESS + machines_page.SCRIPT + '(async () => {' + steps
                  + '})().catch(failure => { console.error(failure); process.exitCode = 1; });')
        result = subprocess.run((node, '-e', script), capture_output=True, text=True, check=False, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def fixture(self) -> Path:
        folder = Path(self.enterContext(TemporaryDirectory()))
        configs = {
            'cloud_gate': '# range: 0.01..10\ncap.trial=1.00\nenabled=on\nhana_gpu_route_enabled=off\nspot_candidate_regions=us-east-1\n'
                          + 'machines=c7a.4xlarge cpu 16, c7a.2xlarge cpu 8\n'
                          + 'test_machines=g6.2xlarge gpu 11 off\n',
            'build_targets': 'targets=mac,natedev,mac-linux\nkind.natedev=local\nplatform.natedev=linux\n'
                             + 'kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n'
                             + 'kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n'
                             + 'repositories=hana bevy studio\nneeds.hana-gpu.hana.gpu_tests=gpu\n'
                             + 'enabled.hana-gpu=off\nenabled.cargo-aws=off\nenabled.claude-aws=off\nenabled.mac=on\n'
                             + 'gpu_test_targets=mac natedev hana-gpu\n'
                             + '# whole: 0..\nlanes.cargo-aws.cargo-liner=4\n'
                             + '# range: 0.01..10\ncap.cargo-aws.cargo-liner=0.157\n'
                             + 'enabled.mac-linux=on\n# one of: on, off\nenabled.natedev=on\n'
                             + '# whole: 0..\nlanes.claude-aws.claude_commands=8\n'
                             + '# whole: 0..\nlanes.hana-gpu.hana=4\n'
                             + '# whole: 0..\nlanes.hana-gpu.hana.gpu_tests=2\n'
                             + '# whole: 0..\nlanes.natedev.hana=6\n'
                             + '# whole: 0..\nlanes.natedev.hana.gpu_tests=0\n'
                             + 'lanes.mac.hana=1\nlanes.mac-linux.claude_commands=1\n'
                             + '# range: 0.01..10\ncap.claude-aws.claude_commands=0.8\n'
                             + '# range: 0.01..10\ncap.hana-gpu.hana=0.32\n'
                             + '# range: 0.15..2\ncap.hana-gpu.hana.gpu_tests=0.25\n',
            'machines': 'aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n'
                        + 'mac.platform=darwin\nmac.hosts=fixture-mac\n',
            'mac_test': 'offload=on\nlinux_only.hana=off\n',
            'mac_linux': 'offload=on\n',
            'hana_aws': 'enabled=on\n',
            'aws_target': '# whole: 1..\nprice_max_age_seconds=1800\n',
        }
        for stem, body in configs.items():
            _ = (folder / f'{stem}.conf').write_text(body, encoding='utf-8')
        review_config = Path(__file__).resolve().parents[2] / 'config' / 'review_links.conf'
        _ = shutil.copyfile(review_config, folder / review_config.name)
        _ = (folder / 'gate-deployment.json').write_text(json.dumps({
            'instance_types': ['c7a.4xlarge', 'm7a.2xlarge'], 'gpu_instance_types': ['g6.2xlarge'],
        }), encoding='utf-8')
        now = int(time.time())
        catalog = instance_catalog.Catalog((
            instance_catalog.InstanceType('c7a.2xlarge', instance_catalog.Kind.CPU, 8, True),
            instance_catalog.InstanceType('m7a.2xlarge', instance_catalog.Kind.CPU, 8, True),
            instance_catalog.InstanceType('g4dn.xlarge', instance_catalog.Kind.GPU, 4, True),
            instance_catalog.InstanceType('p5.48xlarge', instance_catalog.Kind.GPU, 192, True),
            instance_catalog.InstanceType('g4dn.4xlarge', instance_catalog.Kind.GPU, 16, True),
            instance_catalog.InstanceType('g6.2xlarge', instance_catalog.Kind.GPU, 8, True),
            instance_catalog.InstanceType('inf2.xlarge', instance_catalog.Kind.ACCELERATOR, 4, True),
            instance_catalog.InstanceType('mac2-m2.metal', instance_catalog.Kind.CPU, 8, True),
        ), read_at=99950, attempted_at=now, refresh_failed=True)
        _ = (folder / instance_catalog.NAME).write_text(json.dumps(asdict(catalog)), encoding='utf-8')
        self.enterContext(mock.patch.dict('os.environ', {
            'CONF_DIR': str(folder), 'USER_ZONE': 'America/New_York', 'STAFF_FILE': str(folder / 'staff.json'),
            'XDG_STATE_HOME': str(folder / 'state'), 'SHOWRUNNER_STATE_DIR': str(folder / 'list-store'),
        }))
        return folder

    def list_producer(self, folder: Path, config: Path) -> staff.StaffRow:
        """Record the fixture producer that owns the List."""
        identity = staff.StaffId(str(uuid4()))
        producer = staff.StaffRow(identity, 'producer', 'bob', staff.StaffRoot(), current_session=identity)
        _ = (folder / 'staff.json').write_text(json.dumps({'schema': 2, 'rows': [producer.to_json()]}))
        _ = (config / 'console.conf').write_text(f'page.list.owner={identity}\n')
        return producer

    def test_page_shows_the_table_of_machines_and_work_and_the_deploy_task(self) -> None:
        folder = self.fixture()
        _ = (folder / 'spot-prices.json').write_text(json.dumps({'prices': [{
            'region': 'us-east-1', 'zone': 'us-east-1a', 'instance_type': 'c7a.4xlarge',
            'usd_per_hour': '0.1934', 'read_at': 99950,
        }, {
            'region': 'us-east-1', 'zone': 'us-east-1b', 'instance_type': 'c7a.4xlarge',
            'usd_per_hour': '0.2045', 'read_at': 100010,
        }]}), encoding='utf-8')
        _ = (folder / machines_page.DEPLOY_ITEMS).write_text(
            '{"c7a.2xlarge":{"draft":"r6-fixture","number":123}}', encoding='utf-8')
        _ = self.enterContext(mock.patch.object(machines_page, 'open_tasks', return_value=[SimpleNamespace(number=123)]))
        page = machines_page.render(folder, now=100020, read_lists=lambda: {
            MERGE: (machines_page.ListedType('c7a.4xlarge', True, 16, instance_catalog.Kind.CPU),
                    machines_page.ListedType('c7a.2xlarge', True, 8, instance_catalog.Kind.CPU)),
            HANA_GPU: (machines_page.ListedType('g6.2xlarge', False, 8, instance_catalog.Kind.GPU),),
        })
        body = page.decode()
        self.assertIn('c7a.4xlarge</th>', body)
        self.assertIn('$0.1934</td><td>us-east-1a', body)
        self.assertIn('Configuration snapshot</span><span>01 Jan 1970</span><span>Spot prices at 22:46</span>', body)
        self.assertIn('aria-label="c7a.2xlarge" disabled', body)
        self.assertIn('Needs deploy</span><span class="deploy-item">List 123', body)
        self.assertIn('aria-checked="false" aria-label="g6.2xlarge"', body)
        works = body.split('<table class="works">', 1)[1].split('</table>', 1)[0]
        headings = cast(list[tuple[str, str]], re.findall(r'<span class="work">(<svg.*?</svg>)(\w+)</span></th>', works))
        for (drawing, label), (expected, mark) in zip(headings, (
            ('Linux', '<use href="#machine-linux"/>'),
            ('Rust', 'stroke-dasharray="2.1 3.136"'),  # the teeth of the gear
            ('GPU', '<circle cx="8.6" cy="11.5" r="2.5"/><circle cx="16" cy="11.5" r="2.5"/>'),  # the fans of the card
        ), strict=True):
            with self.subTest(heading=expected):
                self.assertEqual(label, expected)
                self.assertIn(mark, drawing)
        for symbol in ('machine-nixos', 'machine-apple', 'machine-cloud', 'machine-linux'):
            self.assertIn(f'id="{symbol}"', body)
        self.assertEqual(re.findall(
            r'data-local-role="(\w+)"><span class="mach"><svg[^>]*><use href="#([\w-]+)"/></svg>(?:<b[^>]*>(\w+)</b>)?</span>(\w+)</span>',
            works), [('home', 'machine-nixos', '', 'natedev'), ('native', 'machine-apple', 'Mac', 'Mac'),
                     ('aws', 'machine-cloud', '', 'AWS')])
        self.assertEqual(re.findall(r'aria-checked="(\w+)" aria-label="(\w+)" data-switch="(\w+)"', works),
                         [('true', 'natedev', 'natedev'), ('true', 'Mac', 'mac'), ('false', 'AWS', 'aws')])
        self.assertEqual(re.findall(r'data-lane="([^"]+)" data-shown="(\d+)" data-setting="\d+"( inert)?', works), [
            ('work.natedev.rust', '6', ''), ('work.natedev.gpu', '0', ''),
            ('work.mac.linux', '1', ''), ('work.mac.rust', '1', ''), ('work.mac.gpu', '1', ''),
            ('work.aws.linux', '8', ' inert'), ('work.aws.rust', '4', ' inert'), ('work.aws.gpu', '2', ' inert'),
        ])
        # The fixture has no key for Linux runs on natedev, so this count has no control.
        self.assertEqual(works.count('<span class="lane"><span>−</span><strong>0</strong><span>+</span></span>'), 1)
        for name, minimum, value in (('linux', '0.01', '0.80'), ('rust', '0.01', '0.32'), ('gpu', '0.15', '0.25'), ('trial', '0.01', '1.00')):
            self.assertIn(f'id="{name}" min="{minimum}" step="0.01" value="{value}"', body)
        for note in machines_page.WORK_NOTES:
            self.assertIn(f'<p class="note">{note}</p>', body)

    def layout(self, width: int) -> object:
        """Draw the page with the longest machine and zone names, and return its columns and layout faults."""
        folder = self.fixture()
        names = {MERGE: ('m7a.16xlarge', 'c7a.16xlarge'), HANA_GPU: ('g4dn.12xlarge', 'g6e.12xlarge')}
        _ = (folder / 'spot-prices.json').write_text(json.dumps({'prices': [{
            'region': 'eu-central-1', 'zone': 'eu-central-1c', 'instance_type': name,
            'usd_per_hour': '0.1934', 'read_at': 100010,
        } for group in names.values() for name in group]}), encoding='utf-8')
        kinds = {MERGE: instance_catalog.Kind.CPU, HANA_GPU: instance_catalog.Kind.GPU}
        page = machines_page.render(folder, now=100020, read_lists=lambda: {
            key: tuple(machines_page.ListedType(name, True, 64, kinds[key]) for name in group)
            for key, group in names.items()})
        path = folder / 'machines.html'
        _ = path.write_text(page.decode().replace('</body>', LAYOUT_PROBE + '</body>'), encoding='utf-8')
        shown = shared_chrome(self).dom(path, 'layout', reduced_motion=True, window_size=(width, 900)).stdout
        return cast(object, json.loads(unescape(re.sub(r'<[^>]*>', '', shown))))

    def test_a_narrow_page_shows_the_machines_in_one_column(self) -> None:
        for width in (500, 1196):
            with self.subTest(width=width):
                self.assertEqual(self.layout(width), {'columns': 1, 'faults': []})

    def test_two_columns_start_when_each_table_fits(self) -> None:
        self.assertEqual(self.layout(1435), {'columns': 1, 'faults': []})
        self.assertEqual(self.layout(1436), {'columns': 2, 'faults': []})

    def test_page_shows_the_real_hana_limits_and_the_unused_machines(self) -> None:
        folder = self.fixture()
        registry, gate = folder / 'build_targets.conf', folder / 'cloud_gate.conf'
        _ = registry.write_text(registry.read_text().replace('cap.hana-gpu.hana.gpu_tests=0.25', 'cap.hana-gpu.hana.gpu_tests=0.50')
                                + 'needs.hana-gpu.hana=cpu\n')
        _ = gate.write_text(gate.read_text().replace(
            'test_machines=g6.2xlarge gpu 11 off', 'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8, g5.2xlarge gpu 8 off'))
        _ = (folder / 'gate-deployment.json').write_text(json.dumps({
            'instance_types': ['c7a.4xlarge', 'c7a.2xlarge'],
            'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge', 'g5.2xlarge'],
        }))
        settings = gate.read_text()
        cpu, gpu = 'hana_cpu_spot_max_usd_per_hour', 'hana_gpu_spot_max_usd_per_hour'
        note = f'<span class="deploy" data-hana-unused>{machines_page.HANA_UNUSED}</span>'
        for label, caps, cpu_line, gpu_line, unused in (
            ('one lower cap', gpu + '={"g4dn.2xlarge":0.25,"g6.2xlarge":0.25}', '', 'Real limit: $0.25', {'g5.2xlarge'}),
            ('different lower caps', gpu + '={"g4dn.2xlarge":0.25,"g6.2xlarge":0.305}', '',
             'Real limit: g4dn.2xlarge $0.25, g6.2xlarge $0.305', {'g5.2xlarge'}),
            ('one type at the lane cap', gpu + '={"g4dn.2xlarge":0.25,"g6.2xlarge":0.60}', '',
             'Real limit: g4dn.2xlarge $0.25', {'g5.2xlarge'}),
            ('equal caps', gpu + '={"g4dn.2xlarge":0.50,"g6.2xlarge":0.50,"g5.2xlarge":0.25}', '', '', set[str]()),
            ('type outside the map', cpu + '={"c7a.4xlarge":0.2}', 'Real limit: $0.20', '', {'c7a.2xlarge'}),
            ('no type left', cpu + '={"m7a.4xlarge":0.2}', '', '', {'c7a.4xlarge', 'c7a.2xlarge'}),
            ('absent maps', '', '', '', set[str]()),
        ):
            with self.subTest(label):
                _ = gate.write_text(f'{settings}{caps}\n')
                body = machines_page.render(folder).decode()
                for lane, line in (('hana-gpu.hana', cpu_line), ('hana-gpu.hana.gpu_tests', gpu_line)):
                    self.assertIn(f'</label></span><span class="note" data-real-limit="{lane}">{line}</span></td>', body)
                self.assertEqual(body.count('data-real-limit="'), 2 + machines_page.SCRIPT.count('data-real-limit="'))
                rows = {part.split('"', 1)[0] for part in body.split('<tr data-type="')[1:] if note in part.split('</tr>', 1)[0]}
                self.assertEqual(rows, unused)
        self.assertIn('[role=switch][aria-checked=false] + span > [data-hana-unused] { display:none; }', machines_page.STYLE)

    def test_the_real_limit_and_the_gpu_count_follow_a_save_without_a_reload(self) -> None:
        self.run_page_script(r'''
 reply = () => ({response:{ok:true},result:{}});
 const capCell = makeCell(line);
 const amount = {id:'rust',value:'0.50',defaultValue:'0.25',dataset:{},closest: () => capCell,matches: () => true};
 const button = {dataset:{},ariaChecked:'false',hasAttribute: key => key === 'data-machine-switch',
  closest: selector => selector === '[data-disable-when-off]' ? null : capCell};
 const list = {dataset:{list:'machines'}}, row = {dataset:{type:'c7a.4xlarge'}};
 listeners.get('change')({target:amount});
 await settle();
 assert.equal(reads.length,1);
 listeners.get('click')({target:{closest: selector => ({button,'tr[data-type]':row,'[data-list]':list})[selector]}});
 await settle();
 assert.equal(reads.length,2);
 served.limit = 'Real limit: $0.25';
 reads[1].answer();
 await settle();
 assert.equal(line.textContent,'Real limit: $0.25');
 // An older read does not replace the text of a newer one.
 served.limit = 'older';
 reads[0].answer();
 await settle();
 assert.equal(line.textContent,'Real limit: $0.25');
 listeners.get('change')({target:amount});
 await settle();
 served.limit = '';
 reads[2].answer();
 await settle();
 assert.equal(line.textContent,'');

 type(rust,'2');
 await settle();
 Object.assign(served,{repositories:'cargo-liner and hana',rust:{shown:'2',setting:'2'},gpu:{shown:'2',setting:'6'}});
 reads[3].answer();
 await settle();
 assert.equal(rust.dataset.shown,'2');
 assert.equal(gpu.dataset.shown,'2');
 assert.equal(gpu.dataset.setting,'6');
 assert.equal(gpu.input.value,'2');
 assert.equal(repositories.textContent,'cargo-liner and hana');
''')

    def test_a_refused_rust_save_with_a_new_shown_count_reads_the_shared_values(self) -> None:
        self.run_page_script(r'''
 // Another window set Rust to 0.
 const refuse = count => () => ({response:{ok:false},result:{live_value:count,setting_value:count,reason:'The limit changed.'}});
 reply = refuse('0');
 Object.assign(served,{repositories:'cargo-liner and hana',rust:{shown:'0',setting:'0'},gpu:{shown:'0',setting:'6'}});
 type(rust,'5');
 await settle();
 assert.equal(rust.input.value,'0');
 assert.equal(reads.length,1);
 reads[0].answer();
 await settle();
 assert.equal(repositories.textContent,'cargo-liner and hana');
 assert.equal(gpu.input.value,'0');
 assert.equal(textOf(rust.cell),'The limit changed.');
 // A refusal with the same shown count needs no read.
 type(rust,'-1');
 await settle();
 assert.equal(reads.length,1);
 // A failed read keeps the reason of the refusal.
 reply = refuse('3');
 type(rust,'5');
 await settle();
 reads[1].fail();
 await settle();
 assert.equal(textOf(rust.cell),'The limit changed.');
 assert.equal(textOf(rust.cell,'read-error'),READ_FAILED);
 // A good read removes only the text of the failed read.
 reply = refuse('1');
 type(gpu,'2');
 await settle();
 reads[2].answer();
 await settle();
 assert.equal(textOf(rust.cell,'read-error'),undefined);
 assert.equal(textOf(rust.cell),'The limit changed.');
 assert.equal(textOf(gpu.cell),'The limit changed.');
''')

    def test_the_repositories_note_follows_a_gpu_save_from_0(self) -> None:
        self.run_page_script(r'''
 Object.assign(gpu.dataset,{shown:'0',setting:'0'});
 repositories.textContent = 'cargo-liner';
 type(gpu,'1');
 await settle();
 assert.deepEqual(sent(),[['gpu','1','0']]);
 assert.equal(reads.length,1);
 Object.assign(served,{repositories:'cargo-liner and hana',gpu:{shown:'1',setting:'1'}});
 reads[0].answer();
 await settle();
 assert.equal(repositories.textContent,'cargo-liner and hana');
 assert.deepEqual([gpu.input.value,gpu.dataset.setting],['1','1']);
 // Hana now has a place, so the next save cannot change the note.
 type(gpu,'2');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','2','1']);
 assert.equal(reads.length,1);
''')

    def test_a_gpu_press_after_a_rust_press_sends_its_setting_and_waits_for_no_read(self) -> None:
        self.run_page_script(r'''
 type(rust,'2');
 type(gpu,'1');
 await settle();
 assert.deepEqual(sent(),[['rust','2','4'],['gpu','1','6']]);
 // The read started before the end of the GPU save, so it does not replace the new count.
 Object.assign(served,{rust:{shown:'2',setting:'2'},gpu:{shown:'2',setting:'6'}});
 reads[0].answer();
 await settle();
 assert.deepEqual([gpu.input.value,gpu.dataset.shown,gpu.dataset.setting],['1','1','1']);
 assert.equal(textOf(gpu.cell),undefined);
 // The same is true for a press during the read.
 type(rust,'3');
 await settle();
 type(gpu,'2');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','2','1']);
 Object.assign(served,{rust:{shown:'3',setting:'3'},gpu:{shown:'1',setting:'1'}});
 reads[1].answer();
 await settle();
 assert.deepEqual([gpu.input.value,gpu.dataset.shown,gpu.dataset.setting],['2','2','2']);
 assert.equal(reads.length,2);
''')

    def test_two_rust_presses_send_the_saved_setting_and_keep_the_last_count(self) -> None:
        self.run_page_script(r'''
 let release;
 reply = () => new Promise(resolve => {release = value => resolve({response:{ok:true},result:{live_value:value}});});
 type(rust,'3');
 await settle();
 type(rust,'1');
 type(gpu,'0');
 release('3');
 await settle();
 assert.deepEqual(sent(),[['rust','3','4'],['rust','1','3']]);
 release('1');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','0','6']);
 release('0');
 await settle();
 assert.equal(reads.length,2);
 Object.assign(served,{rust:{shown:'1',setting:'1'},gpu:{shown:'1',setting:'6'}});
 reads[1].answer();
 await settle();
 Object.assign(served,{rust:{shown:'3',setting:'3'},gpu:{shown:'3',setting:'6'}});
 reads[0].answer();
 await settle();
 assert.deepEqual([rust.input.value,rust.dataset.setting],['1','1']);
 assert.deepEqual([gpu.input.value,gpu.dataset.setting],['0','0']);
''')

    def test_a_read_keeps_the_conflict_of_a_waiting_save_and_the_next_press_works(self) -> None:
        self.run_page_script(r'''
 let release;
 // Another person set GPU to 1 during the saves of Rust.
 reply = fields => fields.key === 'work.aws.rust' ? new Promise(resolve => {
   release = () => resolve({response:{ok:true},result:{live_value:fields.value,setting_value:fields.value}});
  }) : fields.shown_value === '1' ? {response:{ok:true},result:{live_value:fields.value,setting_value:fields.value}}
  : {response:{ok:false},result:{live_value:'1',setting_value:'1',reason:'The limit changed.'}};
 type(rust,'3');
 await settle();
 release();
 await settle();
 type(rust,'4');
 type(gpu,'2');
 await settle();
 Object.assign(served,{rust:{shown:'3',setting:'3'},gpu:{shown:'1',setting:'1'}});
 reads[0].answer();
 await settle();
 release();
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','2','6']);
 assert.equal(gpu.input.value,'1');
 assert.equal(textOf(gpu.cell),'The limit changed.');
 // The next press needs no read.
 type(gpu,'2');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','2','1']);
 assert.equal(gpu.input.value,'2');
 assert.equal(textOf(gpu.cell),undefined);
''')

    def test_a_conflict_with_the_same_shown_count_gives_the_new_setting(self) -> None:
        self.run_page_script(r'''
 // Another person set GPU to 5. The Rust count keeps the shown count at 4.
 reply = fields => fields.shown_value === '5' ? {response:{ok:true},result:{live_value:fields.value}}
  : {response:{ok:false},result:{live_value:'4',setting_value:'5',reason:'The limit changed.'}};
 type(gpu,'3');
 await settle();
 assert.equal(gpu.input.value,'4');
 assert.equal(textOf(gpu.cell),'The limit changed.');
 assert.equal(reads.length,0);
 type(gpu,'3');
 await settle();
 assert.deepEqual(sent(),[['gpu','3','6'],['gpu','3','5']]);
 assert.equal(textOf(gpu.cell),undefined);
''')

    def test_a_read_keeps_the_typed_count_and_its_conflict(self) -> None:
        self.run_page_script(r'''
 type(rust,'3');
 await settle();
 gpu.input.value = '2';
 listeners.get('input')({target:gpu.input});
 Object.assign(served,{rust:{shown:'3',setting:'3'},gpu:{shown:'3',setting:'6'}});
 reads[0].answer();
 await settle();
 assert.deepEqual([gpu.input.value,gpu.dataset.shown,gpu.dataset.setting],['2','3','6']);
 // Another person set GPU to 1 while the user types.
 type(rust,'4');
 await settle();
 Object.assign(served,{rust:{shown:'4',setting:'4'},gpu:{shown:'1',setting:'1'}});
 reads[1].answer();
 await settle();
 assert.equal(gpu.input.value,'2');
 type(gpu,'2');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','2','6']);
''')

    def test_a_failed_read_does_not_stop_a_save_and_its_text_goes_away_after_a_good_read(self) -> None:
        self.run_page_script(r'''
 type(rust,'2');
 await settle();
 reads[0].fail();
 await settle();
 assert.equal(textOf(rust.cell,'read-error'),READ_FAILED);
 type(gpu,'1');
 await settle();
 assert.deepEqual(sent().at(-1),['gpu','1','6']);
 assert.equal(textOf(gpu.cell),undefined);
 assert.equal(textOf(rust.cell,'read-error'),READ_FAILED);
 type(rust,'3');
 await settle();
 reads[1].answer();
 await settle();
 assert.equal(textOf(rust.cell,'read-error'),undefined);
''')

    def test_the_page_gives_the_gpu_setting_without_the_rust_count(self) -> None:
        folder = self.fixture()
        registry = folder / 'build_targets.conf'
        _ = registry.write_text(registry.read_text().replace('lanes.hana-gpu.hana=4', 'lanes.hana-gpu.hana=1')
                                .replace('lanes.mac.hana=1', 'lanes.mac.hana=0'))
        body = machines_page.render(folder).decode()
        self.assertEqual(re.findall(r'data-lane="work\.(\w+)\.gpu" data-shown="(\d+)" data-setting="(\d+)"', body),
                         [('natedev', '0', '0'), ('mac', '0', '1'), ('aws', '1', '2')])

    def test_served_machine_lists_include_off_rows(self) -> None:
        folder = self.fixture()
        state = folder / 'aws'
        state.mkdir()
        _ = (state / 'gate-deployment.json').write_bytes((folder / 'gate-deployment.json').read_bytes())
        self.enterContext(mock.patch.dict('os.environ', {'BUILD_TARGETS_STATE_DIR': str(folder)}))

        class MachinesRouteServer(HTTPServer):
            root: Path = folder
            store_folder: Path = folder
            forward: None = None
            mode: serve.ServerMode = serve.ServerMode.LIVE

        server = self.enterContext(MachinesRouteServer(('127.0.0.1', 0), serve.ReviewLinksHandler))
        server.timeout = 5
        worker = Thread(target=server.handle_request)
        worker.start()
        connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        try:
            connection.request('GET', '/machines')
            response = connection.getresponse()
            body = response.read().decode()
        finally:
            connection.close()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(response.status, 200, body)
        # A save that the server tries again answers with a hold. Only this script waits for its result.
        self.assertIn(page_frame.HELD_SEND_SCRIPT, body)
        self.assertLess(body.index('data-type="c7a.4xlarge"'), body.index('data-type="c7a.2xlarge"'))
        self.assertRegex(body, r'data-type="g6\.2xlarge"[^\n]*GPU</span></td><td>11</td>')
        self.assertIn('aria-checked="false" aria-label="g6.2xlarge"', body)
        self.assertIn('data-remove aria-label="Remove from test_machines" title="Switch it off instead" disabled', body)

    def test_cap_blur_and_switch_click_save_in_order(self) -> None:
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        script = r'''
const assert = require('node:assert/strict');
const listeners = new Map(), calls = [];
const cell = () => ({
 output:null,querySelector() {return this.output;},
 append(output) {this.output=output; output.remove=()=>{this.output=null;};},
});
const priceCell=cell(), switchCell=cell(), typeCell=cell();
const rowLane = {inert:true};
const machineRow = {querySelectorAll: selector => selector === '.lane' ? [rowLane] : []};
const inert = {addEventListener() {}};
const dialog = {querySelector: () => inert};
const page = {
 querySelectorAll: () => [],
 querySelector: selector => selector === 'dialog' ? dialog : inert,
 addEventListener: (name, handler) => listeners.set(name,handler),
};
global.document = {querySelector: () => page,createElement: () => ({setAttribute() {}})};
let release;
global.fetch = () => new Promise(() => {});
global.requestSettingSave = fields => {
 calls.push(fields);
 return calls.length === 1 ? new Promise(resolve => { release = resolve; })
  : Promise.resolve({response:{ok:true},result:{}});
};
''' + machines_page.SCRIPT + r'''
(async () => {
 const amount = {id:'price',value:'0.90',defaultValue:'0.80',dataset:{},closest:()=>priceCell,matches:() => true};
 const button = {dataset:{switch:'aws'},ariaChecked:'false',closest: selector => selector === 'tr' ? machineRow : switchCell};
 listeners.get('change')({target:amount});
 listeners.get('click')({target:{closest: selector => selector === 'button' ? button : null}});
 assert.equal(button.ariaChecked,'true');
 assert.equal(rowLane.inert,false);
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:'cap.price',value:'0.90'}]);
 release({response:{ok:false},result:{reason:'Cap refused'}});
 await new Promise(setImmediate);
 assert.deepEqual(calls[1],{page:'machines',key:'switch.aws',value:'on',shown_value:'off'});
 assert.equal(button.ariaChecked,'true');
 assert.equal(amount.value,'0.80');
 assert.equal(priceCell.output.textContent,'Cap refused');

 global.CSS = {escape: value => value};
 calls.length = 0;
 const before = {ariaChecked:'false',closest:s=>s==='td,th,.list-actions,.trial'?typeCell:null,
                 hasAttribute: key => key === 'data-machine-switch'};
 const remove = {dataset:{},hasAttribute: key => key === 'data-remove'};
 const selected = {dataset:{type:'m7a.4xlarge'},removeAttribute(){},remove(){this.removed=true;}};
 const list = {
  dataset:{list:'machines'},
  querySelector(selector) {
   if (selector === '[data-add]') return {closest:()=>typeCell};
   if (selector === '[data-remove]') return remove;
   if (selector === '[data-selected]' || selector === '[data-type="m7a.4xlarge"]') return selected;
   throw new Error(selector);
  },
 };
 for (const [control, type] of [[remove,'m7a.4xlarge'],[Object.assign(before,{dataset:{}}),'c7a.4xlarge']]) {
  const row = {dataset:{type}};
  listeners.get('click')({target:{closest: selector => ({button:control,'tr[data-type]':row,'[data-list]':list})[selector]}});
 }
 await new Promise(setImmediate);
 assert.equal(selected.hidden,true);
 assert.equal(before.ariaChecked,'true');
 assert.deepEqual(calls,[{page:'machines',key:'remove.machines',value:'m7a.4xlarge'}]);
 release({response:{ok:true},result:{}});
 await new Promise(setImmediate);
 assert.deepEqual(calls[1],{page:'machines',key:'on.machines',value:'c7a.4xlarge'});
 assert.equal(selected.removed,true);
 assert.equal(before.ariaChecked,'true');

 const laneKey = 'work.aws.linux';
 const fields = {input:{value:'4'},'[data-step="-1"]':{},'[data-step="1"]':{}};
 const lane = {dataset:{lane:laneKey,shown:'4',setting:'4'},closest:()=>typeCell,querySelector: selector => fields[selector]};
 Object.assign(fields.input,{matches:selector=>selector.includes('data-lane'),closest:()=>lane});
 global.requestSettingSave = async fields => {
  calls.push(fields);
  return {response:{ok:false,status:409},result:{live_value:'0',setting_value:'0',reason:'The limit changed.'}};
 };
 const plus = {dataset:{step:'1'},hasAttribute: () => false,closest: () => lane};
 listeners.get('click')({target:{closest: selector => selector === 'button' ? plus : null}});
 await new Promise(setImmediate);
 assert.equal(typeCell.output.textContent,'The limit changed.');
 assert.deepEqual(calls[2],{page:'machines',key:laneKey,value:'5',shown_value:'4'});
 assert.equal(lane.dataset.shown,'0');
 assert.equal(fields.input.value,'0');

 calls.length = 0;
 global.requestSettingSave = fields => {
  calls.push(fields);
  return new Promise(resolve => { release = resolve; });
 };
 const edit = value => {
  fields.input.value=value;
  listeners.get('change')({target:fields.input});
 };
 edit('5');
 await new Promise(setImmediate);
 edit('7');
 edit('6');
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:laneKey,value:'5',shown_value:'0'}]);
 release({response:{ok:true},result:{live_value:'5'}});
 await new Promise(setImmediate);
 assert.equal(fields.input.value,'6');
 assert.deepEqual(calls[1],{page:'machines',key:laneKey,value:'6',shown_value:'5'});
 release({response:{ok:true},result:{live_value:'6'}});
 await new Promise(setImmediate);
 assert.equal(lane.dataset.shown,'6');

 const press = () => listeners.get('click')({target:{closest: selector => selector === 'button' ? button : null}});
 press();
 assert.equal(rowLane.inert,true);
 await new Promise(setImmediate);
 assert.deepEqual(calls.at(-1),{page:'machines',key:'switch.aws',value:'off',shown_value:'on'});
 release({response:{ok:false},result:{reason:'Switch refused'}});
 await new Promise(setImmediate);
 assert.equal(button.ariaChecked,'true');
 assert.equal(rowLane.inert,false);
 assert.equal(switchCell.output.textContent,'Switch refused');
 press();
 assert.equal(switchCell.output,null);
 await new Promise(setImmediate);
 release({response:{ok:true},result:{live_value:'off'}});
 await new Promise(setImmediate);
 assert.equal(button.ariaChecked,'false');
 assert.equal(rowLane.inert,true);
 calls.length=0;
 const legacyRow = {dataset:{type:'m7a.2xlarge'}};
 const legacySwitch = {
  dataset:{},ariaChecked:'true',disabled:false,
  hasAttribute: key => key === 'data-machine-switch',
  closest: selector => selector === '[data-disable-when-off]' ? legacyRow : typeCell,
 };
 const testList = {dataset:{list:'test_machines'},querySelector: () => legacySwitch};
 const clickLegacy = () => listeners.get('click')({target:{closest: selector =>
  ({button:legacySwitch,'tr[data-type]':legacyRow,'[data-list]':testList})[selector]}});
 clickLegacy();
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:'off.test_machines',value:'m7a.2xlarge'}]);
 assert.equal(legacySwitch.disabled,true);
 release({response:{ok:true},result:{}});
 await new Promise(setImmediate);
 assert.equal(legacySwitch.ariaChecked,'false');
 assert.equal(legacySwitch.disabled,true);
 clickLegacy();
 await new Promise(setImmediate);
 assert.equal(calls.length,1);
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run((node, '-e', script), capture_output=True, text=True, check=False, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_served_list_changes_save_the_order_and_deploy_task(self) -> None:
        folder = self.fixture()
        config = folder / 'config'
        config.mkdir()
        for path in folder.glob('*.conf'):
            _ = path.rename(config / path.name)
        # The hana lane starts below the GPU count that this test saves.
        targets_file = config / 'build_targets.conf'
        _ = targets_file.write_text(targets_file.read_text().replace('lanes.hana-gpu.hana=4\n', 'lanes.hana-gpu.hana=1\n'))
        state = folder / 'aws'
        state.mkdir()
        for name in ('gate-deployment.json', instance_catalog.NAME):
            _ = (folder / name).rename(state / name)
        review_file = config / 'review_links.conf'
        _ = review_file.write_text(review_file.read_text().replace('save.retry_seconds=5', 'save.retry_seconds=1'))
        _ = (config / 'staff.conf').write_text(f'producer_folder_root={folder / "vault"}\n')
        list_config = Path(__file__).resolve().parents[2] / 'config' / 'the_list.conf'
        _ = shutil.copyfile(list_config, config / list_config.name)
        self.enterContext(mock.patch.dict('os.environ', {
            'CONF_DIR': str(config), 'BUILD_TARGETS_STATE_DIR': str(folder),
            'XDG_STATE_HOME': str(folder / 'state'), 'SHOWRUNNER_STATE_DIR': str(folder / 'list-store'),
            'STAFF_FILE': str(folder / 'staff.json'), 'REVIEW_LINKS_ROOT': str(folder),
        }))
        for command in (('init', '-q'), ('add', 'config'),
                        ('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                         '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Settings fixture')):
            _ = subprocess.run(('git', *command), cwd=folder, check=True, capture_output=True, timeout=5)
        # Use the real tune command with its external effects limited to the fixture.
        shim = (
            'import sys\n'
            'from unittest.mock import patch\n'
            'from scripts.lib import live_settings, tune\n'
            'from scripts.review_links import console_tune\n'
            'with patch("platform.system", return_value="Linux"), patch.object(live_settings, "start_readers", return_value=()), '
            'patch.object(live_settings, "write_mac_values", return_value="fixture"):\n'
            '    entry = console_tune.main if sys.argv[1] == "--machine-settings" else tune.main\n'
            '    raise SystemExit(entry())\n'
        )
        for command_name in ('TUNE', 'CONSOLE_TUNE'):
            _ = self.enterContext(mock.patch.object(console_tune, command_name, (sys.executable, '-c', shim)))

        bob = self.list_producer(folder, config).id

        def post_task(_address: for_you.ConsoleAddress, _options: new_item.Options,
                      kind: new_item.ItemType, draft: new_item.PendingListDraft,
                      title: str) -> new_item.ServerReply:
            self.assertEqual(kind, new_item.ItemType.TASK)
            self.assertEqual(draft.recipient, bob)
            self.assertEqual(draft.assignee, bob)
            task = the_list.add(draft.recipient, title, owner=list_records.UnassignedOwner.NATE, source='fixture',
                                changes={'item_type': list_records.ItemType.TASK})
            return new_item.ServerReply(201, {'list_number': task.number})

        _ = self.enterContext(mock.patch.object(new_item, 'console_address', return_value=for_you.ConsoleAddress('localhost', 8765)))
        _ = self.enterContext(mock.patch.object(new_item, 'read_options', return_value=new_item.Options(
            'fixture', (new_item.Recipient(bob, 'bob'),))))
        _ = self.enterContext(mock.patch.object(new_item, 'post_item', side_effect=post_task))

        def replay(path: str, headers: Mapping[str, str], body: bytes) -> send_hold.HoldReplayOutcome:
            return send_hold.replay_to('127.0.0.1', server.server_port)(path, headers, body)

        class MachinesRouteServer(HTTPServer):
            root: Path = folder
            store_folder: Path = folder
            forward: None = None
            mode: serve.ServerMode = serve.ServerMode.LIVE
            bound_address: str = '127.0.0.1'
            new_item_token: str = 'fixture-token'
            studio_cache: mock.Mock = mock.Mock(saving=nullcontext, record_save=nullcontext)
            review_cache: mock.Mock = mock.Mock()
            largest_save_bytes: int = the_list.LIST_POST_MAX_BYTES
            send_holds: serve.StudioSendHolds = serve.StudioSendHolds(
                folder / send_hold.HOLD_FOLDER, replay,
                tracked_paths=frozenset((console_tune.PAGE_PATH,)))

            def list_store_access(self, *, wait: bool = False) -> nullcontext[None]:
                _ = wait
                return nullcontext()

            def request_tailscale_address(self) -> str:
                return self.bound_address

        server = self.enterContext(MachinesRouteServer(('127.0.0.1', 0), serve.ReviewLinksHandler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def request(method: str, path: str, body: str = '') -> tuple[int, str]:
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=30)
            try:
                connection.request(method, path, body, {
                    'Origin': f'http://127.0.0.1:{server.server_port}',
                    'Content-Type': 'application/x-www-form-urlencoded',
                    **({send_hold.REQUEST_HEADER: send_hold.new_hold_id()} if method == 'POST' else {}),
                })
                response = connection.getresponse()
                return response.status, response.read().decode()
            finally:
                connection.close()

        def post(key: str, value: str, **extra: str) -> tuple[int, str]:
            return request('POST', console_tune.PAGE_PATH, urlencode({
                'page': 'machines', 'key': key, 'value': value, 'token': server.new_item_token, **extra,
            }))

        status, body = request('GET', machines_page.CATALOG_PATH)
        self.assertEqual(status, 200, body)
        catalog = cast(dict[str, object], json.loads(body))
        self.assertEqual(catalog['read_at'], '1970-01-01 22:45')
        catalog_rows = cast(list[dict[str, str]], catalog['types'])
        refusals = {row['name']: row.get('add_refusal', '') for row in catalog_rows}
        for name, reason in (('inf2.xlarge', 'Choose a CPU or GPU instance type.'),
                             ('mac2-m2.metal', "'mac2-m2.metal': invalid instance type")):
            with self.subTest(type=name):
                self.assertEqual(refusals[name], reason)
                status, body = post('add.machines', name)
                self.assertEqual(status, 400, body)
                self.assertEqual(cast(dict[str, str], json.loads(body))['reason'], reason)

        list_refusals = {row['name']: row.get('list_refusals', {}) for row in
                         cast(list[dict[str, object]], catalog['types'])}
        invalid_lists = (
            ('machines', 'g4dn.4xlarge', 'machines accepts only CPU types.'),
            ('test_machines', 'm7a.2xlarge', 'test_machines accepts only GPU types.'),
        )
        cloud_gate_file = config / 'cloud_gate.conf'
        baseline = cloud_gate_file.read_text()
        for list_name, name, reason in (*invalid_lists,
                                        ('machines', 'g6.2xlarge', 'machines accepts only CPU types.'),
                                        ('test_machines', 'c7a.2xlarge', 'test_machines accepts only GPU types.')):
            with self.subTest(list_name=list_name, type=name):
                self.assertEqual(list_refusals[name], {list_name: reason})
                status, body = post(f'add.{list_name}', name)
                self.assertEqual(status, 400, body)
                self.assertEqual(cast(dict[str, str], json.loads(body))['reason'], reason)
        self.assertEqual(cloud_gate_file.read_text(), baseline)

        for name, count in (('g4dn.xlarge', 4), ('p5.48xlarge', 192)):
            with self.subTest(gpu=name):
                reason = 'Hana needs a supported GPU with at least 8 vCPUs.'
                self.assertEqual(cast(dict[str, str], list_refusals[name])['test_machines'], reason)
                status, body = post('add.test_machines', name)
                self.assertEqual(status, 400, body)
                self.assertIn(reason, body)
                _ = cloud_gate_file.write_text(baseline.replace('g6.2xlarge gpu 11 off', f'{name} gpu {count} off'))
                manifest = state / 'gate-deployment.json'
                saved_manifest = manifest.read_text()
                _ = manifest.write_text(saved_manifest.replace('g6.2xlarge', name))
                status, body = post('on.test_machines', name)
                self.assertEqual(status, 400, body)
                self.assertIn(reason, body)
                _ = manifest.write_text(saved_manifest)
                _ = cloud_gate_file.write_text(baseline)

        current_types = conf.read('cloud_gate')
        legacy = baseline.replace(f'machines={current_types.text("machines")}\n',
                                  f'machines={current_types.text("machines")}, g4dn.4xlarge gpu 16\n')
        legacy = legacy.replace(f'test_machines={current_types.text("test_machines")}\n',
                                f'test_machines={current_types.text("test_machines")}, m7a.2xlarge cpu 8\n')
        _ = cloud_gate_file.write_text(legacy)
        try:
            status, rendered = request('GET', '/machines')
            self.assertEqual(status, 200, rendered)
            for list_name, name, reason in invalid_lists:
                with self.subTest(list_name=list_name, legacy_type=name):
                    row = rendered.split(f'<tr data-type="{name}"')[1].split('</tr>')[0]
                    self.assertIn(reason, row)
                    self.assertNotIn('Needs deploy', row)
                    self.assertNotIn('File task', row)
                    status, body = post(f'add.{list_name}', name)
                    self.assertEqual(status, 400, body)
                    self.assertEqual(cast(dict[str, str], json.loads(body))['reason'], reason)
            self.assertEqual(cloud_gate_file.read_text(), legacy)
            with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
                self.assertFalse(journal.changes)
            self.assertFalse(the_list.records(bob))
        finally:
            _ = cloud_gate_file.write_text(baseline)

        for action, name, expected, task_fails in (
            ('off', 'c7a.4xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8', False),
            ('remove', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off', False),
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8 off', True),
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8 off', False),
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8 off', False),
        ):
            with self.subTest(action=action, task_fails=task_fails):
                if task_fails:
                    diagnostic = '/var/list/internal: cannot save Task'
                    with (redirect_stderr(StringIO()) as logged,
                          mock.patch.object(new_item, 'post_item', side_effect=OSError(diagnostic))):
                        result, body = post(f'{action}.machines', name)
                        self.assertEqual(result, 202, body)
                        self.assertNotIn(diagnostic, body)
                        result, rendered = request('GET', '/machines')
                        self.assertEqual(result, 200, rendered)
                        self.assertIn('data-retry>File task</button>', rendered)
                        failed = machines_page.save(f'{action}.machines', name, state).result
                    assert isinstance(failed, console_tune.SaveFailed)
                    self.assertEqual(failed.reason,
                                     f'{name} was added. Refresh Machines and select File task next to {name}.')
                    self.assertIn(diagnostic, logged.getvalue())
                    # The server tries the save again and files the Task. The page waits for this result.
                    retried = server.send_holds.result(cast(dict[str, str], json.loads(body))['hold'], wait=30)
                    assert isinstance(retried, send_hold.HeldResponse)
                    self.assertEqual(retried.status, 200, retried.body)
                    self.assertEqual(len(the_list.records(bob)), 1)
                else:
                    result, body = post(f'{action}.machines', name)
                    self.assertEqual(result, 200, body)
                self.assertEqual(conf.read('cloud_gate').text('machines'), expected)
        result, body = request('POST', console_tune.PAGE_PATH, urlencode({
            'page': 'machines', 'key': 'remove.test_machines', 'value': 'g6.2xlarge', 'token': server.new_item_token,
        }))
        self.assertEqual(result, 400, body)
        self.assertIn('Switch it off instead', body)
        self.assertEqual(conf.read('cloud_gate').text('test_machines'), 'g6.2xlarge gpu 11 off')
        self.assertFalse(machines.read_lists(conf.read('cloud_gate'))['c7a.4xlarge'].enabled)
        for action, expected in (('on', 'g6.2xlarge gpu 11'), ('off', 'g6.2xlarge gpu 11 off')):
            with self.subTest(machine='g6.2xlarge', action=action):
                result, body = post(f'{action}.test_machines', 'g6.2xlarge')
                self.assertEqual(result, 200, body)
                self.assertEqual(conf.read('cloud_gate').text('test_machines'), expected)
        before = (config / 'build_targets.conf').read_bytes()
        for key, value, extra in (
            # The page does not send a stored key.
            ('lanes.natedev.hana', '5', {}), ('cap.hana-gpu.hana', '0.4', {}),
            ('switch.hana-gpu', 'on', {'shown_value': 'off'}),
            ('work.aws.rust', 'unlimited', {'shown_value': '4'}), ('work.aws.rust', '5', {}),
            ('work.aws.gpu', '5', {'shown_value': '2'}), ('cap.gpu', '2.01', {}),
        ):
            with self.subTest(refused=key, value=value):
                result, body = post(key, value, **extra)
                self.assertEqual(result, 400, body)
        self.assertEqual((config / 'build_targets.conf').read_bytes(), before)
        result, body = post('switch.natedev', 'off', shown_value='off')
        self.assertEqual(result, 409, body)
        self.assertEqual(json.loads(body)['live_value'], 'on')
        saved: list[tuple[str, str]] = []
        for key, value, shown, expected in (
            ('switch.natedev', 'off', 'on', [('enabled.natedev', 'off')]),
            ('switch.natedev', 'on', 'off', [('enabled.natedev', 'on')]),
            ('cap.rust', '0.43', '', [('cap.cargo-aws.cargo-liner', '0.43'), ('cap.hana-gpu.hana', '0.43')]),
            ('cap.gpu', '0.75', '', [('cap.hana-gpu.hana.gpu_tests', '0.75')]),
            ('work.aws.gpu', '3', '2', [('lanes.hana-gpu.hana', '3'), ('lanes.hana-gpu.hana.gpu_tests', '3')]),
            ('work.aws.rust', '0', '4', [('lanes.cargo-aws.cargo-liner', '0'), ('lanes.hana-gpu.hana', '0')]),
            ('work.aws.rust', '7', '00', [('lanes.cargo-aws.cargo-liner', '7'), ('lanes.hana-gpu.hana', '7')]),
            ('work.natedev.rust', '0', '6', [('lanes.natedev.hana', '0')]),
            ('work.natedev.gpu', '3', '0', [('lanes.natedev.hana.gpu_tests', '3')]),
            ('switch.aws', 'on', 'off', [('enabled.hana-gpu', 'on'), ('enabled.cargo-aws', 'on'), ('enabled.claude-aws', 'on')]),
            ('cap.linux', '0.93', '', [('cap.claude-aws.claude_commands', '0.93')]),
            ('work.aws.linux', '9', '8', [('lanes.claude-aws.claude_commands', '9')]),
            ('work.mac.gpu', '0', '1', [('gpu_test_targets', 'natedev hana-gpu')]),
            ('switch.mac', 'off', 'on', [('enabled.mac', 'off'), ('enabled.mac-linux', 'off')]),
        ):
            with self.subTest(key=key, value=value):
                result, body = post(key, value, **({'shown_value': shown} if shown else {}))
                self.assertEqual(result, 200, body)
                self.assertEqual(cast(dict[str, str], json.loads(body))['live_value'], value)
                registry = conf.read('build_targets')
                self.assertEqual([(stored, registry.text(stored)) for stored, _ in expected], expected)
                saved += expected
                result, rendered = request('GET', '/machines')
                self.assertEqual(result, 200, rendered)
                if key.startswith('switch.'):
                    self.assertRegex(rendered, f'aria-checked="{str(value == "on").lower()}" aria-label="\\w+" data-switch="{key[7:]}"')
                elif key.startswith('work.'):
                    self.assertEqual(rendered.count(f'data-lane="{key}" data-shown="{value}"'), 1)
                if key == 'work.aws.rust':
                    for request_value in ('5', value):
                        result, body = post(key, request_value, shown_value='4')
                        self.assertEqual(result, 409, body)
                        conflict = cast(dict[str, str], json.loads(body))
                        self.assertEqual((conflict['live_value'], conflict['setting_value']), (value, value))
        result, body = post('cap.trial', '1.27')
        self.assertEqual(result, 200, body)
        self.assertEqual(conf.read('cloud_gate').text('cap.trial'), '1.27')
        self.assertEqual(conf.read('cloud_gate').text('hana_gpu_route_enabled'), 'off')
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
            self.assertEqual([(change.key, change.value) for change in journal.changes], [
                ('machines', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8'),
                ('machines', 'c7a.4xlarge cpu 16 off'),
                ('machines', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8 off'),
                ('test_machines', 'g6.2xlarge gpu 11'),
                ('test_machines', 'g6.2xlarge gpu 11 off'),
                *saved,
                ('cap.trial', '1.27'),
            ])
            for change in journal.changes:
                if change.key.startswith('lanes.'):
                    action = f'Set the {change.key[6:]} lane limit to {change.value} on the Machines page'
                    self.assertIn(f'User-Approved: {action}', change.message)
                elif change.key.startswith('cap.') or change.key == 'gpu_test_targets':
                    unit = ' USD per hour' if change.key.startswith('cap.') else ''
                    self.assertIn(f'User-Approved: Set {change.key} to {change.value}{unit} on the Machines page', change.message)
            switch_messages = [change.message for change in journal.changes if change.key == 'test_machines']
            for action, message in zip(('on', 'off'), switch_messages, strict=True):
                self.assertIn(f'User-Approved: Switch g6.2xlarge {action} on the Machines page', message)
        task, = the_list.records(bob)
        result, body = request('GET', '/machines')
        self.assertEqual(result, 200, body)
        self.assertEqual(body.count(f'List {task.number}</span>'), 1)
        for task_state in (the_list.ItemState.DELIVERED, the_list.ItemState.QUEUED):
            with self.subTest(task_state=task_state):
                reassigned = replace(task, state=task_state, producer=staff.StaffId('reassigned-fixture'),
                                     title='Deploy the new type')
                with (mock.patch.object(the_list, 'display_list_records',
                                        return_value=[list_records.ScannedListRow(bob, reassigned)]),
                      mock.patch.object(new_item, 'read_options', side_effect=AssertionError('Task already exists'))):
                    self.assertEqual(machines_page.ensure_deploy_task(state, 'c7a.2xlarge'), task.number)

        _ = the_list.close(bob, task.id, 'The work is complete.', source='fixture')
        result, body = request('GET', '/machines')
        self.assertEqual(result, 200, body)
        row = body.split('<tr data-type="c7a.2xlarge"')[1].split('</tr>')[0]
        self.assertIn('data-retry>File task</button>', row)
        self.assertNotIn(f'List {task.number}</span>', row)
        result, body = post('work.natedev.rust', '01', shown_value='0')
        self.assertEqual(result, 200, body)
        self.assertEqual(conf.read('build_targets').text('lanes.natedev.hana'), '1')

        test_machines = conf.read('cloud_gate').text('test_machines')
        _ = cloud_gate_file.write_text(cloud_gate_file.read_text().replace(
            f'test_machines={test_machines}\n', f'test_machines={test_machines}, m7a.2xlarge cpu 8\n'))
        result, body = request('GET', '/machines')
        self.assertEqual(result, 200, body)
        row = body.split('<tr data-type="m7a.2xlarge"')[1].split('</tr>')[0]
        self.assertIn('data-disable-when-off', row)
        self.assertIn('aria-checked="true" aria-label="m7a.2xlarge" data-machine-switch=', row)
        result, body = post('off.test_machines', 'm7a.2xlarge')
        self.assertEqual(result, 200, body)
        result, body = request('GET', '/machines')
        self.assertEqual(result, 200, body)
        row = body.split('<tr data-type="m7a.2xlarge"')[1].split('</tr>')[0]
        self.assertIn('aria-checked="false" aria-label="m7a.2xlarge" disabled', row)
        result, body = post('on.test_machines', 'm7a.2xlarge')
        self.assertEqual(result, 400, body)
        self.assertIn('test_machines accepts only GPU types.', body)

    def test_a_restart_during_a_save_finds_each_applied_setting(self) -> None:
        folder = self.fixture()
        self.enterContext(mock.patch.dict('os.environ', {'REVIEW_LINKS_ROOT': str(folder)}))
        _ = self.enterContext(mock.patch.object(machines_page, 'state_directory', return_value=folder))
        registry, gate = folder / 'build_targets.conf', folder / 'cloud_gate.conf'

        def receipt(key: str, value: str, shown: str) -> send_hold.Receipt:
            fields = {'page': 'machines', 'key': key, 'value': value} | ({'shown_value': shown} if shown else {})
            return save_receipts.check(console_tune.PAGE_PATH, {}, urlencode(fields).encode(), '')

        for key, value, shown, path, before, after, live in (
            ('work.natedev.rust', '5', '6', registry, 'lanes.natedev.hana=6', 'lanes.natedev.hana=5', '5'),
            ('work.aws.linux', '7', '8', registry, 'lanes.claude-aws.claude_commands=8', 'lanes.claude-aws.claude_commands=7', '7'),
            ('switch.natedev', 'off', 'on', registry, 'enabled.natedev=on', 'enabled.natedev=off', 'off'),
            ('cap.gpu', '0.4', '', registry, 'hana.gpu_tests=0.25', 'hana.gpu_tests=0.40', '0.40'),
            ('cap.trial', '1.2', '', gate, 'cap.trial=1.00', 'cap.trial=1.2', '1.20'),
            ('off.machines', 'c7a.4xlarge', '', gate, 'c7a.4xlarge cpu 16', 'c7a.4xlarge cpu 16 off', None),
            ('on.test_machines', 'g6.2xlarge', '', gate, 'g6.2xlarge gpu 11 off', 'g6.2xlarge gpu 11', None),
            ('remove.machines', 'c7a.2xlarge', '', gate, ', c7a.2xlarge cpu 8', '', None),
            ('add.machines', 'm7a.2xlarge', '', gate, '\nmachines=', '\nmachines=m7a.2xlarge cpu 8 off, ', None),
        ):
            with self.subTest(key=key):
                self.assertEqual(receipt(key, value, shown), send_hold.NotDone())
                text = path.read_text()
                self.assertEqual(text.count(before), 1)
                _ = path.write_text(text.replace(before, after))
                self.assertEqual(receipt(key, value, shown), send_hold.Done({'state': 'saved', 'live_value': live}))

        # A page from before a change of the keys can send an unknown key again.
        self.assertEqual(receipt('lanes.natedev.hana', '5', ''), send_hold.NotDone())
        # An addition with no grant also needs its deploy Task.
        _ = gate.write_text(gate.read_text().replace('\nmachines=', '\nmachines=c7a.2xlarge cpu 8 off, '))
        self.assertEqual(receipt('add.machines', 'c7a.2xlarge', ''), send_hold.NotDone())
        _ = (folder / machines_page.DEPLOY_ITEMS).write_text(json.dumps({'c7a.2xlarge': {'draft': 'saved', 'number': 170}}))
        for opened, expected in ((0, send_hold.NotDone()), (170, send_hold.Done({'state': 'saved', 'live_value': None}))):
            with self.subTest(open_task=opened), mock.patch.object(machines_page, '_open_task', return_value=opened):
                self.assertEqual(receipt('add.machines', 'c7a.2xlarge', ''), expected)

    def test_a_choice_after_a_restart_applies_after_the_old_choice(self) -> None:
        folder = self.fixture()
        review_file = folder / 'review_links.conf'
        _ = review_file.write_text(review_file.read_text().replace('save.retry_seconds=5', 'save.retry_seconds=1'))
        reply = send_hold.HeldResponse(200, 'application/json', b'{}')
        for old, new in (('add.machines', 'remove.machines'), ('off.machines', 'on.machines')):
            with self.subTest(old=old, new=new):
                sent: list[bytes] = []

                def replay(_path: str, _headers: Mapping[str, str], body: bytes, sent: list[bytes] = sent) -> send_hold.HeldResponse:
                    sent.append(body)
                    return reply

                bodies = [urlencode({'page': machines_page.PAGE, 'key': key, 'value': 'c7a.4xlarge'}).encode() for key in (old, new)]
                first, second = send_hold.new_hold_id(), send_hold.new_hold_id()
                store = folder / old / send_hold.HOLD_FOLDER
                before = serve.StudioSendHolds(store, replay)
                with before.direct(console_tune.PAGE_PATH, {}, bodies[0], first) as running:
                    # The handler gives no result, as when the server stops during the save.
                    self.assertIsInstance(running, send_hold.DirectSave)
                self.assertTrue(before.stop_if_idle())
                with mock.patch.object(save_receipts, 'check', side_effect=[OSError('The settings are busy.'), send_hold.NotDone()]):
                    after = serve.StudioSendHolds(store, replay)
                    self.addCleanup(after.stop_if_idle)
                    after.recover()
                    after.wait_for_recovery()
                    with after.direct(console_tune.PAGE_PATH, {}, bodies[1], second) as later:
                        self.assertIsInstance(later, dict)
                    self.assertEqual(after.result(second, wait=5), reply)
                self.assertEqual(sent, bodies)

    def test_rows_and_controls_follow_renamed_targets(self) -> None:
        folder = self.fixture()
        names = {'natedev': 'linux-worker', 'mac': 'native-worker', 'mac-linux': 'guest-worker'}
        for config_file in ('build_targets.conf', 'machines.conf'):
            path = folder / config_file
            _ = path.write_text(re.sub(r'\b(?:natedev|mac-linux|mac)\b', lambda match: names[match[0]], path.read_text()))
        self.assertEqual(console_tune.editable_lanes(conf.read('build_targets'))['lanes.linux-worker.hana.gpu_tests'], '0')
        body = machines_page.render(folder).decode()
        self.assertEqual(re.findall(r'aria-label="([^"]+)" data-switch="([^"]+)"', body),
                         [('linux-worker', 'linux-worker'), ('Native-worker', 'native-worker'), ('AWS', 'aws')])
        for lane, count in (('linux-worker.rust', 6), ('native-worker.linux', 1), ('native-worker.rust', 1), ('native-worker.gpu', 1)):
            self.assertIn(f'data-lane="work.{lane}" data-shown="{count}"', body)
        self.assertIn('aria-label="Rust runs on Native-worker" title="Enter a count"', body)
        with mock.patch.object(console_tune, 'publish_changes', return_value=console_tune.Saved()) as publish:
            result = machines_page.save('switch.native-worker', 'off', folder, setting_value='on').result
        self.assertIsInstance(result, console_tune.Saved)
        publish.assert_called_once_with('build_targets', tuple(
            console_tune.SettingChange(f'enabled.{name}', 'on', 'off') for name in ('native-worker', 'guest-worker')))

    def test_to_open_the_page_writes_no_setting(self) -> None:
        folder = self.fixture()
        before = {path.name: path.read_bytes() for path in folder.glob('*.conf')}
        body = machines_page.render(folder).decode()
        self.assertIn('data-switch="aws"', body)
        self.assertEqual({path.name: path.read_bytes() for path in folder.glob('*.conf')}, before)
        self.assertIn(b'\ncap.cargo-aws.cargo-liner=0.157\n', before['build_targets.conf'])
        self.assertFalse(waiting_rows.journal_path().exists())

    def test_add_remove_and_switch_keep_the_chosen_list(self) -> None:
        folder = self.fixture()
        configured: dict[machines_page.ListName, tuple[machines_page.ListedType, ...]] = {
            MERGE: (machines_page.ListedType('c7a.4xlarge', True, 16, instance_catalog.Kind.CPU),),
            HANA_GPU: (),
        }
        filings: list[str] = []

        def write(key: machines_page.ListName, rows: tuple[machines_page.ListedType, ...],
                  _user_words: str) -> machines_page.SaveResult:
            configured[key] = rows
            return console_tune.Saved()

        def file_task(directory: Path, name: str) -> int:
            self.assertEqual(directory, folder)
            self.assertIn(name, [row.name for row in configured[MERGE]])
            filings.append(name)
            return 123

        book = ledger.CostLedger(folder)
        now = int(time.time())
        for launch, booked, reason in (
            (ledger.GateRunning('i-12345678901234567'), 'c7a.4xlarge', 'A run uses this machine'),
            (ledger.GateLaunchPending(), 'c7a.4xlarge', 'A run uses this machine'),
            (ledger.GateLaunchPending(), 'c7a.2xlarge', 'A pending run can use this machine'),
        ):
            with self.subTest(launch=launch, booked=booked):
                with book.transaction() as state:
                    state.gate_reservations[:] = [ledger.GateReservation('run', now, now + 600, Decimal('0.3'),
                        Decimal('0.1'), launch, booked, region='us-east-1')]
                result = machines_page.list_save(folder, MERGE, 'remove', 'c7a.4xlarge', write_list=write)
                self.assertIsInstance(result, console_tune.Refused)
                self.assertIn(reason, str(result))
        with book.transaction() as state:
            state.gate_reservations.clear()
        for choice, action, name, expected in (
            (MERGE, 'off', 'c7a.4xlarge', [('c7a.4xlarge', False)]),
            (MERGE, 'add', 'c7a.2xlarge', [('c7a.4xlarge', False), ('c7a.2xlarge', False)]),
            (MERGE, 'remove', 'c7a.4xlarge', [('c7a.2xlarge', False)]),
        ):
            with self.subTest(action=action):
                result = machines_page.list_save(folder, choice, action, name,
                    read_lists=lambda: configured, write_list=write, file_task=file_task)
                self.assertIsInstance(result, console_tune.Saved)
                self.assertEqual([(row.name, row.enabled) for row in configured[choice]], expected)
        self.assertEqual(configured[HANA_GPU], ())
        self.assertEqual(filings, ['c7a.2xlarge'])

    def test_retries_a_deploy_task_with_the_saved_draft_and_keeps_the_open_number(self) -> None:
        folder = self.fixture()
        producer = new_item.Recipient(self.list_producer(folder, folder).id, 'bob')
        reply = new_item.ServerReply(201, {'list_number': 170})
        with (mock.patch.object(new_item, 'console_address', return_value=for_you.ConsoleAddress('localhost', 8765)),
              mock.patch.object(new_item, 'read_options', return_value=new_item.Options('token', (producer,))),
              mock.patch.object(machines_page, '_open_task', side_effect=(0, 0, 170)),
              mock.patch.object(new_item, 'post_item', side_effect=(new_item.ServerUnavailable('Network'), reply)) as post):
            with self.assertRaises(new_item.ServerUnavailable):
                _ = machines_page.ensure_deploy_task(folder, 'c7a.2xlarge')
            pending = machines_page.deploy_items(folder)['c7a.2xlarge']
            self.assertEqual(pending.number, 0)
            self.assertEqual(machines_page.ensure_deploy_task(folder, 'c7a.2xlarge'), 170)
            self.assertEqual(machines_page.ensure_deploy_task(folder, 'c7a.2xlarge'), 170)
            self.assertEqual(machines_page.deploy_items(folder)['c7a.2xlarge'].number, 170)
            self.assertEqual(post.call_count, 2)
            for call in post.call_args_list:
                self.assertEqual(call.args[2], new_item.ItemType.TASK)
                self.assertEqual(cast(new_item.PendingListDraft, call.args[3]).request_id, pending.draft)
                self.assertEqual(call.args[4], 'Prepare the deploy for c7a.2xlarge')
