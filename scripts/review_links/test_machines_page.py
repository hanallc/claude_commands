"""Test the settings, lists and deploy Task on Machines."""

from dataclasses import asdict, replace
from contextlib import redirect_stderr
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
from typing import cast
from urllib.parse import urlencode
from uuid import uuid4

from scripts.aws_target import instance_catalog, machines
from scripts.lib import conf, waiting_rows
from scripts.production import staff, the_list
from scripts.review_links import console_tune, for_you, machines_page, new_item, serve

MERGE = machines_page.ListName.MACHINES
HANA_GPU = machines_page.ListName.TEST_MACHINES


class MachinesPageTests(unittest.TestCase):
    def fixture(self) -> Path:
        folder = Path(self.enterContext(TemporaryDirectory()))
        configs = {
            'cloud_gate': 'enabled=on\nhana_gpu_route_enabled=off\nspot_candidate_regions=us-east-1\n'
                          + 'machines=c7a.4xlarge cpu 16, c7a.2xlarge cpu 8\n'
                          + 'test_machines=g6.2xlarge gpu 11 off\n',
            'build_targets': 'targets=mac,natedev,mac-linux\nkind.natedev=local\nplatform.natedev=linux\n'
                             + 'kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n'
                             + 'kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n'
                             + 'enabled.mac-linux=on\n# one of: on, off\nenabled.natedev=on\n'
                             + '# text: 0, a positive integer, or unlimited\nlanes.claude-aws.claude_commands=8\n'
                             + '# text: 0, a positive integer, or unlimited\nlanes.hana-gpu.hana=4\n'
                             + '# text: 0, a positive integer, or unlimited\nlanes.hana-gpu.hana.gpu_tests=2\n'
                             + '# text: 0, a positive integer, or unlimited\nlanes.natedev.hana=unlimited\n'
                             + '# text: 0, a positive integer, or unlimited\nlanes.natedev.hana.gpu_tests=0\n'
                             + 'lanes.mac.hana=1\n'
                             + 'lanes.natedev.hana-extra=unlimited\n'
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
            instance_catalog.InstanceType('g4dn.4xlarge', instance_catalog.Kind.GPU, 16, True),
            instance_catalog.InstanceType('g6.2xlarge', instance_catalog.Kind.GPU, 8, True),
            instance_catalog.InstanceType('inf2.xlarge', instance_catalog.Kind.ACCELERATOR, 4, True),
            instance_catalog.InstanceType('mac2-m2.metal', instance_catalog.Kind.CPU, 8, True),
        ), now, now)
        _ = (folder / instance_catalog.NAME).write_text(json.dumps(asdict(catalog)), encoding='utf-8')
        self.enterContext(mock.patch.dict('os.environ', {'CONF_DIR': str(folder), 'USER_ZONE': 'UTC'}))
        return folder

    def test_page_shows_the_configured_limits_switches_and_deploy_task(self) -> None:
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
        page = machines_page.render(folder, now=100020, read_lists=lambda: {
            MERGE: (machines_page.ListedType('c7a.4xlarge', True, 16, instance_catalog.Kind.CPU),
                    machines_page.ListedType('c7a.2xlarge', True, 8, instance_catalog.Kind.CPU)),
            HANA_GPU: (machines_page.ListedType('g6.2xlarge', False, 8, instance_catalog.Kind.GPU),),
        })
        body = page.decode()
        self.assertIn('c7a.4xlarge</th>', body)
        self.assertIn('$0.1934</td><td>us-east-1a', body)
        self.assertIn('Configuration snapshot</span><span>02 Jan 1970</span><span>Spot prices at 03:46 UTC', body)
        self.assertIn('aria-label="c7a.2xlarge" disabled', body)
        self.assertIn('Needs deploy</span><span class="deploy-item">List 123', body)
        self.assertIn('aria-checked="false" aria-label="g6.2xlarge"', body)
        self.assertIn('id="hana-gpu.hana.gpu_tests" min="0.15" step="0.01" value="0.25"', body)
        self.assertNotIn('varies by type', body)
        self.assertEqual(body.count('data-lane="lanes.hana-gpu.hana" data-shown="4"'), 2)
        self.assertEqual(body.count('data-lane="lanes.hana-gpu.hana.gpu_tests" data-shown="2"'), 1)
        usage = body.split('<table class="usage">', 1)[1].split('</table>', 1)[0]
        for label, lane_key in (('Hana GPU tests', 'lanes.hana-gpu.hana.gpu_tests'),):
            with self.subTest(usage=label):
                row = usage.split(f'<tr><th scope="row">{label}</th>', 1)[1].split('</tr>', 1)[0]
                lanes = row.split('<td>')[2]
                self.assertIn(f'<span class="gpu-lane"><small>GPU</small><span class="lane" data-lane="{lane_key}"', lanes)
        self.assertEqual(body.count('data-lane="lanes.natedev.hana.gpu_tests" data-shown="0"'), 1)
        self.assertIn('data-lane="lanes.natedev.hana" data-shown="unlimited"', body)
        self.assertIn('<th scope="row">hana-extra</th>', body)
        self.assertNotIn('data-lane="lanes.natedev.hana-extra"', body)
        for label in ('Merge test runs', 'Hana runs with no GPU', 'Hana GPU tests', 'natedev', 'Mac', 'mac-linux'):
            self.assertIn(f'aria-label="{label}"', body)
        self.assertNotIn('AWS spend', body)

    def test_served_machine_lists_include_off_rows(self) -> None:
        folder = self.fixture()
        state = folder / 'aws'
        state.mkdir()
        _ = (state / 'gate-deployment.json').write_bytes((folder / 'gate-deployment.json').read_bytes())
        self.enterContext(mock.patch.dict('os.environ', {'BUILD_TARGETS_STATE_DIR': str(folder)}))

        class MachinesRouteServer(HTTPServer):
            root: Path = folder
            store_folder: Path = folder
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
        self.assertLess(body.index('data-type="c7a.4xlarge"'), body.index('data-type="c7a.2xlarge"'))
        self.assertRegex(body, r'data-type="g6\.2xlarge"[^\n]*GPU</span></td><td>11</td>')
        self.assertIn('aria-checked="false" aria-label="g6.2xlarge"', body)
        self.assertIn('data-remove aria-label="Remove from test_machines" title="Switch it off instead" disabled', body)

    def test_cap_blur_and_switch_click_save_in_order(self) -> None:
        node = shutil.which('node') or str(next(Path('/nix/store').glob('*nodejs*/bin/node')))
        script = r'''
const assert = require('node:assert/strict');
const listeners = new Map(), calls = [], status = {};
const inert = {addEventListener() {}};
const dialog = {querySelector: () => inert};
const page = {
 querySelector: selector => selector === 'dialog' ? dialog : status,
 addEventListener: (name, handler) => listeners.set(name,handler),
};
global.document = {querySelector: () => page};
let release;
global.requestSettingSave = fields => {
 calls.push(fields);
 return calls.length === 1 ? new Promise(resolve => { release = resolve; })
  : Promise.resolve({response:{ok:true},result:{}});
};
''' + machines_page.SCRIPT + r'''
(async () => {
 const amount = {id:'price',value:'0.90',matches:() => true};
 const button = {dataset:{switch:'aws.hana-gpu'},ariaChecked:'false'};
 listeners.get('change')({target:amount});
 listeners.get('click')({target:{closest: selector => selector === 'button' ? button : null}});
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:'cap.price',value:'0.90'}]);
 release({response:{ok:false},result:{reason:'Cap refused'}});
 await new Promise(setImmediate);
 assert.deepEqual(calls[1],{page:'machines',key:'switch.aws.hana-gpu',value:'on'});
 assert.equal(button.ariaChecked,'true');
 assert.equal(amount.value,'0.90');
 assert.equal(status.textContent,'Cap refused');

 global.CSS = {escape: value => value};
 calls.length = 0;
 const before = {ariaChecked:'false',hasAttribute: key => key === 'data-machine-switch'};
 const after = {ariaChecked:'false'};
 let visible = before;
 const remove = {dataset:{},hasAttribute: key => key === 'data-remove'};
 const list = {
  dataset:{list:'machines'},
  querySelector(selector) {
   if (selector === 'tbody') return {replaceWith: () => { visible = after; }};
   if (selector === '[data-remove]') return {replaceWith() {}};
   if (selector === '[data-selected]') return {dataset:{type:'m7a.4xlarge'}};
   if (selector === '[data-type="c7a.4xlarge"] [data-machine-switch]') return visible;
   throw new Error(selector);
  },
 };
 global.fetch = async () => ({ok:true,text:async () => ''});
 global.DOMParser = class { parseFromString() { return {querySelector: () => list}; } };
 for (const [control, type] of [[remove,'m7a.4xlarge'],[Object.assign(before,{dataset:{}}),'c7a.4xlarge']]) {
  const row = {dataset:{type}};
  listeners.get('click')({target:{closest: selector => ({button:control,'tr[data-type]':row,'[data-list]':list})[selector]}});
 }
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:'remove.machines',value:'m7a.4xlarge'}]);
 release({response:{ok:true},result:{}});
 await new Promise(setImmediate);
 assert.deepEqual(calls[1],{page:'machines',key:'on.machines',value:'c7a.4xlarge'});
 assert.equal(after.ariaChecked,'true');
 assert.equal(before.ariaChecked,'false');

 const sharedKey = 'lanes.hana-gpu.hana';
 const lanes = ['first','second'].map(() => {
  const fields = {input:{value:'4'},'[data-step="-1"]':{},'[data-step="1"]':{}};
  return {dataset:{lane:sharedKey,shown:'4'},querySelector: selector => fields[selector]};
 });
 page.querySelectorAll = () => lanes;
 global.requestSettingSave = async fields => {
  calls.push(fields);
  return {response:{ok:false,status:409},result:{live_value:'0',reason:'The limit changed.'}};
 };
 const plus = {dataset:{step:'1'},hasAttribute: () => false,closest: () => lanes[0]};
 listeners.get('click')({target:{closest: selector => selector === 'button' ? plus : null}});
 await new Promise(setImmediate);
 assert.deepEqual(calls[2],{page:'machines',key:sharedKey,value:'5',shown_value:'4'});
 for (const lane of lanes) {
  assert.equal(lane.dataset.shown,'0');
  assert.equal(lane.querySelector('input').value,'0');
 }

 calls.length = 0;
 global.requestSettingSave = fields => {
  calls.push(fields);
  return new Promise(resolve => { release = resolve; });
 };
 const legacyRow = {dataset:{type:'m7a.2xlarge'}};
 const legacySwitch = {
  dataset:{},ariaChecked:'true',disabled:false,
  hasAttribute: key => key === 'data-machine-switch',
  closest: selector => selector === '[data-disable-when-off]' ? legacyRow : null,
 };
 const testList = {dataset:{list:'test_machines'},querySelector: () => legacySwitch};
 const clickLegacy = () => listeners.get('click')({target:{closest: selector =>
  ({button:legacySwitch,'tr[data-type]':legacyRow,'[data-list]':testList})[selector]}});
 clickLegacy();
 await new Promise(setImmediate);
 assert.deepEqual(calls,[{page:'machines',key:'off.test_machines',value:'m7a.2xlarge'}]);
 assert.equal(legacySwitch.disabled,false);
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
        with (config / 'build_targets.conf').open('a', encoding='utf-8') as registry_file:
            for target in ('hana-gpu', 'hana-aws', 'claude-aws', 'mac'):
                _ = registry_file.write(f'\n# one of: on, off\nenabled.{target}=off\n')
        state = folder / 'aws'
        state.mkdir()
        for name in ('gate-deployment.json', instance_catalog.NAME):
            _ = (folder / name).rename(state / name)
        _ = (config / 'staff.conf').write_text(f'producer_folder_root={folder / "vault"}\n')
        _ = (config / 'the_list.conf').write_text('max_tags=3\n')
        self.enterContext(mock.patch.dict('os.environ', {
            'CONF_DIR': str(config), 'BUILD_TARGETS_STATE_DIR': str(folder),
            'XDG_STATE_HOME': str(folder / 'state'), 'SHOWRUNNER_STATE_DIR': str(folder / 'list-store'),
            'STAFF_FILE': str(folder / 'staff.json'),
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
            'with patch.object(live_settings, "start_readers", return_value=()), '
            'patch.object(live_settings, "write_mac", return_value="fixture"):\n'
            '    entry = console_tune.main if sys.argv[1] == "--build-limit" else tune.main\n'
            '    raise SystemExit(entry())\n'
        )
        for command_name in ('TUNE', 'CONSOLE_TUNE'):
            _ = self.enterContext(mock.patch.object(console_tune, command_name, (sys.executable, '-c', shim)))

        bob = staff.StaffId(str(uuid4()))
        producer = staff.StaffRow(bob, 'producer', 'bob', staff.StaffRoot(), current_session=bob)
        _ = (folder / 'staff.json').write_text(json.dumps({'schema': 2, 'rows': [producer.to_json()]}))
        _ = (config / 'console.conf').write_text(f'page.list.owner={bob}\n')

        def post_task(_address: for_you.ConsoleAddress, _options: new_item.Options,
                      _kind: new_item.ItemType, _draft: new_item.PendingListDraft,
                      title: str) -> new_item.ServerReply:
            task = the_list.add(bob, title, owner=the_list.UnassignedOwner.NATE, source='fixture',
                                changes={'item_type': the_list.ItemType.TASK})
            return new_item.ServerReply(201, {'list_number': task.number})

        _ = self.enterContext(mock.patch.object(new_item, 'console_address', return_value=for_you.ConsoleAddress('localhost', 8765)))
        _ = self.enterContext(mock.patch.object(new_item, 'read_options', return_value=new_item.Options(
            'fixture', (new_item.Recipient(bob, 'bob'),))))
        _ = self.enterContext(mock.patch.object(new_item, 'post_item', side_effect=post_task))

        class MachinesRouteServer(HTTPServer):
            root: Path = folder
            store_folder: Path = folder
            mode: serve.ServerMode = serve.ServerMode.LIVE
            bound_address: str = '127.0.0.1'
            new_item_token: str = 'fixture-token'

            def request_tailscale_address(self) -> str:
                return self.bound_address

        server = self.enterContext(MachinesRouteServer(('127.0.0.1', 0), serve.ReviewLinksHandler))
        server.timeout = 5

        def request(method: str, path: str, body: str = '') -> tuple[int, str]:
            worker = Thread(target=server.handle_request)
            worker.start()
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                connection.request(method, path, body, {
                    'Origin': f'http://127.0.0.1:{server.server_port}',
                    'Content-Type': 'application/x-www-form-urlencoded',
                })
                response = connection.getresponse()
                return response.status, response.read().decode()
            finally:
                connection.close()
                worker.join(5)
                self.assertFalse(worker.is_alive())

        def post(key: str, value: str, **extra: str) -> tuple[int, str]:
            return request('POST', console_tune.PAGE_PATH, urlencode({
                'page': 'machines', 'key': key, 'value': value, 'token': server.new_item_token, **extra,
            }))

        status, body = request('GET', machines_page.CATALOG_PATH)
        self.assertEqual(status, 200, body)
        catalog = cast(dict[str, object], json.loads(body))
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
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8', True),
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8', False),
            ('add', 'c7a.2xlarge', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8', False),
        ):
            with self.subTest(action=action, task_fails=task_fails):
                if task_fails:
                    diagnostic = '/var/list/internal: cannot save Task'
                    with (redirect_stderr(StringIO()) as logged,
                          mock.patch.object(new_item, 'post_item', side_effect=OSError(diagnostic))):
                        result, body = post(f'{action}.machines', name)
                    self.assertEqual(result, 503, body)
                    self.assertNotIn(diagnostic, body)
                    self.assertIn(diagnostic, logged.getvalue())
                    self.assertIn(f'{name} was added. Refresh Machines and select File task next to {name}.', body)
                    result, rendered = request('GET', '/machines')
                    self.assertEqual(result, 200, rendered)
                    self.assertIn('data-retry>File task</button>', rendered)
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
        result, body = post('lanes.natedev.hana-extra', '2', shown_value='unlimited')
        self.assertEqual(result, 400, body)
        self.assertEqual(conf.read('build_targets').text('lanes.natedev.hana-extra'), 'unlimited')
        for action, key, value, shown in (
            ('switch.local.natedev', 'enabled.natedev', 'off', ''),
            ('switch.local.natedev', 'enabled.natedev', 'on', ''),
            ('cap.hana-gpu.hana', 'cap.hana-gpu.hana', '0.43', ''),
            ('cap.hana-gpu.hana.gpu_tests', 'cap.hana-gpu.hana.gpu_tests', '0.75', ''),
            ('lanes.hana-gpu.hana', 'lanes.hana-gpu.hana', '0', '4'),
            ('lanes.hana-gpu.hana.gpu_tests', 'lanes.hana-gpu.hana.gpu_tests', 'unlimited', '2'),
            ('lanes.hana-gpu.hana', 'lanes.hana-gpu.hana', 'unlimited', '00'),
            ('lanes.natedev.hana', 'lanes.natedev.hana', '0', 'unlimited'),
            ('lanes.natedev.hana.gpu_tests', 'lanes.natedev.hana.gpu_tests', '3', '0'),
            ('switch.aws.hana-gpu', 'enabled.hana-gpu', 'on', ''),
            ('cap.claude-aws.claude_commands', 'cap.claude-aws.claude_commands', '0.93', ''),
            ('lanes.claude-aws.claude_commands', 'lanes.claude-aws.claude_commands', '9', '8'),
            ('switch.aws.merge', 'enabled.claude-aws', 'on', ''),
            ('switch.aws.hana-cpu', 'enabled.hana-aws', 'on', ''),
            ('switch.local.mac', 'enabled.mac', 'on', ''),
            ('switch.local.mac-linux', 'enabled.mac-linux', 'off', ''),
        ):
            with self.subTest(key=key, value=value):
                result, body = post(action, value, **({'shown_value': shown} if shown else {}))
                self.assertEqual(result, 200, body)
                registry = conf.read('build_targets')
                self.assertEqual(registry.text(key), value)
                self.assertEqual(registry.text('targets'), 'mac,natedev,mac-linux')
                if key == 'enabled.natedev':
                    result, rendered = request('GET', '/machines')
                    self.assertEqual(result, 200, rendered)
                    self.assertIn(f'aria-checked="{str(value == "on").lower()}" aria-label="natedev"', rendered)
                if key == 'lanes.hana-gpu.hana':
                    result, rendered = request('GET', '/machines')
                    self.assertEqual(result, 200, rendered)
                    self.assertEqual(rendered.count(f'data-lane="{key}" data-shown="{value}"'), 2)
                    for request_value in ('5', value):
                        result, body = post(action, request_value, shown_value='4')
                        self.assertEqual(result, 409, body)
                        self.assertEqual(cast(dict[str, str], json.loads(body))['live_value'], value)
        self.assertEqual(conf.read('cloud_gate').text('hana_gpu_route_enabled'), 'off')
        with waiting_rows.locked_journal(waiting_rows.journal_path()) as journal:
            self.assertEqual([(change.key, change.value) for change in journal.changes], [
                ('machines', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8'),
                ('machines', 'c7a.4xlarge cpu 16 off'),
                ('machines', 'c7a.4xlarge cpu 16 off, c7a.2xlarge cpu 8'),
                ('test_machines', 'g6.2xlarge gpu 11'),
                ('test_machines', 'g6.2xlarge gpu 11 off'),
                ('enabled.natedev', 'off'),
                ('enabled.natedev', 'on'),
                ('cap.hana-gpu.hana', '0.43'),
                ('cap.hana-gpu.hana.gpu_tests', '0.75'),
                ('lanes.hana-gpu.hana', '0'),
                ('lanes.hana-gpu.hana.gpu_tests', 'unlimited'),
                ('lanes.hana-gpu.hana', 'unlimited'),
                ('lanes.natedev.hana', '0'),
                ('lanes.natedev.hana.gpu_tests', '3'),
                ('enabled.hana-gpu', 'on'),
                ('cap.claude-aws.claude_commands', '0.93'),
                ('lanes.claude-aws.claude_commands', '9'),
                ('enabled.claude-aws', 'on'),
                ('enabled.hana-aws', 'on'),
                ('enabled.mac', 'on'),
                ('enabled.mac-linux', 'off'),
            ])
            for change in journal.changes:
                if change.key.startswith('lanes.'):
                    action = f'Set the {change.key[6:]} lane limit to {change.value} on the Machines page'
                    self.assertIn(f'User-Approved: {action}', change.message)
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
                                        return_value=[the_list.ScannedListRow(bob, reassigned)]),
                      mock.patch.object(new_item, 'read_options', side_effect=AssertionError('Task already exists'))):
                    self.assertEqual(machines_page.ensure_deploy_task(state, 'c7a.2xlarge'), task.number)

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

    def test_saves_the_displayed_usage_setting(self) -> None:
        folder = self.fixture()
        with mock.patch.object(console_tune, 'publish_setting', return_value=console_tune.Saved()) as publish:
            for key, value, expected in (
                ('switch.aws.hana-gpu', 'on', ('cloud_gate', 'hana_gpu_route_enabled', 'on')),
                ('switch.local.mac-linux', 'off', ('build_targets', 'enabled.mac-linux', 'off')),
                ('cap.claude-aws.claude_commands', '0.93', ('build_targets', 'cap.claude-aws.claude_commands', '0.93')),
                ('cap.hana-gpu.hana', '0.32', ('build_targets', 'cap.hana-gpu.hana', '0.32')),
                ('cap.hana-gpu.hana.gpu_tests', '0.75', ('build_targets', 'cap.hana-gpu.hana.gpu_tests', '0.75')),
            ):
                with self.subTest(key=key):
                    result = machines_page.save(key, value, folder)
                    self.assertIsInstance(result, console_tune.Saved)
                    self.assertEqual(publish.call_args.args, expected)
                    self.assertIn('on the Machines page', cast(str, publish.call_args.kwargs['user_words']))
            publish.reset_mock()
            for value in ('11', '0.14', '2.01'):
                with self.subTest(value=value):
                    refused = machines_page.save('cap.hana-gpu.hana.gpu_tests', value, folder)
                    self.assertIsInstance(refused, console_tune.Refused)
            publish.assert_not_called()

    def test_local_columns_and_switches_follow_renamed_targets(self) -> None:
        folder = self.fixture()
        names = {'natedev': 'linux-worker', 'mac': 'native-worker', 'mac-linux': 'guest-worker'}
        for config_file in ('build_targets.conf', 'machines.conf'):
            path = folder / config_file
            _ = path.write_text(re.sub(r'\b(?:natedev|mac-linux|mac)\b', lambda match: names[match[0]], path.read_text()))
        with (folder / 'build_targets.conf').open('a', encoding='utf-8') as target_file:
            _ = target_file.write(
                '# text: 0, a positive integer, or unlimited\nlanes.linux-worker.new-work=unlimited\n'
                + '# text: 0, a positive integer, or unlimited\nlanes.linux-worker.with-override=2\n'
                + '# text: 0, a positive integer, or unlimited\nlanes.linux-worker.with-override.native-worker=3\n')
        registry = conf.read('build_targets')
        self.assertEqual(console_tune.editable_lanes(registry, console_tune.LanePage.BUILDS)
                         ['lanes.linux-worker.hana.gpu_tests'], '0')
        body = machines_page.render(folder).decode()
        self.assertIn('data-lane="lanes.linux-worker.hana" data-shown="unlimited"', body)
        self.assertIn('data-lane="lanes.linux-worker.new-work" data-shown="unlimited"', body)
        self.assertIn('aria-label="hana lanes on linux-worker" title="Enter a count or unlimited"', body)
        self.assertNotIn('data-lane="lanes.linux-worker.hana-extra"', body)
        self.assertNotIn('data-lane="lanes.linux-worker.with-override', body)
        with mock.patch.object(console_tune, 'publish_setting', return_value=console_tune.Saved()) as publish:
            for role, label, target, stem, key in (
                ('home', 'linux-worker', 'linux-worker', 'build_targets', 'enabled.linux-worker'),
                ('native', 'Native-worker', 'native-worker', 'mac_test', 'offload'),
                ('guest', 'guest-worker', 'guest-worker', 'build_targets', 'enabled.guest-worker'),
            ):
                with self.subTest(role=role):
                    self.assertIn(f'data-local-role="{role}"', body)
                    self.assertIn(f'aria-label="{label}" data-switch="local.{target}"', body)
                    result = machines_page.save(f'switch.local.{target}', 'off', folder)
                    self.assertIsInstance(result, console_tune.Saved)
                    self.assertEqual(publish.call_args.args, (stem, key, 'off'))

    def test_local_and_aws_switches_save_separately_when_names_match(self) -> None:
        folder = self.fixture()
        path = folder / 'build_targets.conf'
        _ = path.write_text(path.read_text().replace('natedev', 'merge') + 'enabled.claude-aws=on\n')
        body = machines_page.render(folder).decode()
        buttons = re.findall(r'aria-label="(merge|Merge test runs)" data-switch="([^"]+)"', body)
        self.assertCountEqual(buttons, [('merge', 'local.merge'), ('Merge test runs', 'aws.merge')])
        switch_ids = dict(buttons)
        with mock.patch.object(console_tune, 'publish_setting', return_value=console_tune.Saved()) as publish:
            for label, key in (('merge', 'enabled.merge'), ('Merge test runs', 'enabled.claude-aws')):
                with self.subTest(label=label):
                    publish.reset_mock()
                    result = machines_page.save(f'switch.{switch_ids[label]}', 'off', folder)
                    self.assertIsInstance(result, console_tune.Saved)
                    self.assertEqual([call.args for call in publish.call_args_list], [('build_targets', key, 'off')])
            publish.reset_mock()
            refused = machines_page.save('switch.merge', 'off', folder)
            self.assertIsInstance(refused, console_tune.Refused)
            publish.assert_not_called()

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

        for choice, action, name, expected in (
            (MERGE, 'off', 'c7a.4xlarge', [('c7a.4xlarge', False)]),
            (MERGE, 'add', 'c7a.2xlarge', [('c7a.4xlarge', False), ('c7a.2xlarge', True)]),
            (MERGE, 'remove', 'c7a.4xlarge', [('c7a.2xlarge', True)]),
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
        producer = new_item.Recipient(staff.StaffId('bob-fixture'), 'bob')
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
