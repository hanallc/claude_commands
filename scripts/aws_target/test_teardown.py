"""Test target removal with a local AWS transport."""
from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
from unittest import mock
from typing import cast

from scripts.aws_target import admin_secrets, box, ledger, remote, teardown
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable
from scripts.aws_target.ledger_test_support import CostFixture
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.mac_test import mac_test


FIXTURE_ACCOUNT = '0' * 12


class ImageRemovalTests(CostFixture):
    def test_hana_snapshot_price_stays_until_snapshot_deletion_succeeds(self) -> None:
        region = 'us-east-2'
        old = teardown.hana_snapshot_cost_name(region, 'nixos-hana-old')
        protected = teardown.hana_snapshot_cost_name(region, 'nixos-hana-protected')
        book = ledger.CostLedger(self.state)
        at = 1760000000
        book.record_inventory(ledger.ResourceInventory(at - 1, (
            ledger.PricedResource(old, Decimal('0.30')),
            ledger.PricedResource(protected, Decimal('0.40')),
        ), 'Fixture snapshot prices', builder_removed=True))
        images = [{'ImageId': f'ami-{name}', 'Name': f'nixos-hana-{name}',
                   'Tags': [{'Key': 'BuildTarget', 'Value': 'aws-build'}],
                   'BlockDeviceMappings': [{'Ebs': {'SnapshotId': f'snap-{name}'}}]}
                  for name in ('old', 'protected')]
        deletes: list[str] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[6]
            reply: dict[str, object] = {}
            if operation == 'get-caller-identity':
                reply = {'Account': FIXTURE_ACCOUNT}
            elif operation == 'describe-images':
                reply = {'Images': images}
            elif operation == 'describe-instances':
                reply = {'Reservations': []}
            elif operation == 'deregister-image':
                images[:] = [row for row in images if row['ImageId'] != arguments[8]]
            elif operation == 'delete-snapshot':
                deletes.append(arguments[8])
                if len(deletes) == 1:
                    return subprocess.CompletedProcess(arguments, 1, '', 'fixture deletion failed')
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        api = AwsCli('fixture', region, 1, execute=execute)
        scope = teardown.TaggedHanaImages('BuildTarget', 'aws-build')
        with self.assertRaisesRegex(AwsUnavailable, 'fixture deletion failed'):
            _ = teardown.remove_hana_images(api, self.state, scope, keep_images=set(),
                keep_snapshots={'snap-protected'}, approve_destroy=True, clock=lambda: at)
        self.assertEqual({row.name for row in book.read_snapshot().inventories[-1].resources}, {old, protected})
        self.assertTrue(teardown.remove_hana_images(api, self.state, scope, keep_images=set(),
            keep_snapshots={'snap-protected'}, approve_destroy=True, clock=lambda: at))
        self.assertEqual(deletes, ['snap-old', 'snap-old'])
        self.assertEqual(book.read_snapshot().inventories[-1].resources,
                         (ledger.PricedResource(protected, Decimal('0.40')),))

    def test_hana_image_removal_retries_the_snapshot_after_deregistration(self) -> None:
        region = 'us-east-2'
        mappings = [{'Ebs': {'SnapshotId': snapshot}}
                    for snapshot in ('snap-old', 'snap-shared', 'snap-pending')]
        images = [{'ImageId': 'ami-old', 'Name': 'nixos-hana-old', 'BlockDeviceMappings': mappings,
                   'Tags': [{'Key': 'BuildTarget', 'Value': 'aws-build'}]},
                  {'ImageId': 'ami-untagged', 'Name': 'nixos-hana-untagged', 'BlockDeviceMappings': [mappings[1]]}]
        mutations: list[tuple[str, str]] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[6]
            reply: dict[str, object] = {}
            if operation == 'describe-images':
                reply = {'Images': images}
            elif operation == 'get-caller-identity':
                reply = {'Account': FIXTURE_ACCOUNT}
            elif operation == 'describe-instances':
                reply = {'Reservations': []}
            elif operation in ('deregister-image', 'delete-snapshot'):
                mutations.append((operation, arguments[8]))
                if operation == 'deregister-image':
                    del images[0]
                elif len(mutations) == 2:
                    return subprocess.CompletedProcess(arguments, 1, '', 'snapshot deletion failed')
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        api = AwsCli('fixture', region, 1, execute=execute)
        scope = teardown.TaggedHanaImages('BuildTarget', 'aws-build')
        path = self.state / 'hana/approved-hana-images' / f'{FIXTURE_ACCOUNT}-{region}.json'
        with self.assertRaisesRegex(AwsUnavailable, 'snapshot deletion failed'):
            _ = teardown.remove_hana_images(api, self.state, scope,
                                            keep_images=set(), keep_snapshots={'snap-pending'}, approve_destroy=True)
        self.assertTrue(ledger.mapping(remote.read_record(path)['ami-old'])['deregistered'])
        self.assertTrue(teardown.remove_hana_images(api, self.state, scope,
            keep_images=set(), keep_snapshots={'snap-pending'}, approve_destroy=True))
        self.assertEqual(json.loads(path.read_text()), {})
        self.assertEqual(mutations, [('deregister-image', 'ami-old'),
                                     ('delete-snapshot', 'snap-old'), ('delete-snapshot', 'snap-old')])

    def test_hana_setup_retries_only_recorded_creations_in_the_current_account_and_region(self) -> None:
        region = 'us-east-2'
        scope = teardown.RecordedHanaImages()
        legacy = self.state / 'hana/retiring-images.json'
        legacy.parent.mkdir()
        write_text_atomic(legacy, json.dumps({
            f'{region}:ami-legacy': {'region': region, 'image': 'ami-legacy',
                                    'snapshots': ['snap-legacy'], 'deregistered': True},
        }))
        tags = [{'Key': 'BuildTarget', 'Value': 'aws-build'}]
        images = [{'ImageId': image, 'Name': f'nixos-hana-{image}', 'Tags': tags,
                   'BlockDeviceMappings': [{'Ebs': {'SnapshotId': snapshot}}]}
                  for image, snapshot in (('ami-foreign', 'snap-foreign'), ('ami-adopted-snapshot', 'snap-adopted'),
                                          ('ami-old', 'snap-old'))]
        mutations: list[tuple[str, str]] = []
        account = FIXTURE_ACCOUNT

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[6]
            reply: dict[str, object] = {}
            if operation == 'get-caller-identity':
                reply = {'Account': account}
            elif operation == 'describe-images':
                reply = {'Images': images}
            elif operation == 'describe-instances':
                self.assertNotIn('ami-foreign', ' '.join(arguments))
                self.assertNotIn('ami-legacy', ' '.join(arguments))
                reply = {'Reservations': []}
            elif operation == 'deregister-image':
                mutations.append((operation, arguments[8]))
                images[:] = [row for row in images if row['ImageId'] != arguments[8]]
            elif operation == 'delete-snapshot':
                mutations.append((operation, arguments[8]))
                if mutations.count((operation, arguments[8])) == 1:
                    return subprocess.CompletedProcess(arguments, 1, '', 'snapshot deletion failed')
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        api = AwsCli('fixture', region, 1, execute=execute)
        creations = teardown.HanaImageCreations(self.state, api)
        creations.record_registration('ami-adopted-snapshot', 'snap-adopted')
        creations.record_upload('snap-old')
        creations.record_registration('ami-old', 'snap-old')
        account = '1' * 12
        other = teardown.HanaImageCreations(self.state, api)
        other.record_registration('ami-foreign', 'snap-foreign')
        account = FIXTURE_ACCOUNT
        other_region = teardown.HanaImageCreations(self.state, api.in_region('us-west-2'))
        other_region.record_registration('ami-foreign', 'snap-foreign')
        with self.assertRaisesRegex(AwsUnavailable, 'snapshot deletion failed'):
            _ = teardown.remove_hana_images(api, self.state, scope, keep_images=set(), keep_snapshots=set(),
                                            approve_destroy=True)
        self.assertTrue(teardown.remove_hana_images(api, self.state, scope, keep_images=set(),
                                                    keep_snapshots=set(), approve_destroy=True))
        self.assertEqual([row['ImageId'] for row in images], ['ami-foreign'])
        self.assertEqual(mutations, [('deregister-image', 'ami-adopted-snapshot'), ('deregister-image', 'ami-old'),
                                     ('delete-snapshot', 'snap-old'), ('delete-snapshot', 'snap-old')])

    def test_cpu_replacement_keeps_images_in_regions_without_a_ready_copy(self) -> None:
        home, unavailable = 'us-east-2', 'us-west-2'
        saved: dict[str, dict[str, object]] = {
            region: {'region': region, 'cpu_gate': True, 'image': 'ami-' + region, 'snapshots': []}
            for region in (home, unavailable)}
        path = self.state / 'regional-images.json'
        write_text_atomic(path, json.dumps(saved))

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(list(arguments[3:9]), ['--region', home, 'ec2', 'deregister-image', '--image-id',
                                                    'ami-' + home])
            return subprocess.CompletedProcess(arguments, 0, '{}', '')

        api = AwsCli('fixture', home, 1, execute=execute)
        self.assertFalse(teardown.remove_regional_images(api, self.state, teardown.SupersededCpuImages(frozenset())))
        self.assertEqual(remote.read_record(path), saved)
        self.assertTrue(teardown.remove_regional_images(api, self.state,
            teardown.SupersededCpuImages(frozenset({(home, 'ami-new')}))))
        self.assertEqual(json.loads(path.read_text()), {unavailable: saved[unavailable]})


class RoutingRemovalTests(CostFixture):
    def test_routing_supplies_the_user_runtime_directory(self) -> None:
        execute = mock.Mock(side_effect=[subprocess.CompletedProcess([], 0, output, '')
                                         for output in ('enabled\n', 'active\n', '')])
        admin = cast(admin_secrets.AdminSecretSession, mock.create_autospec(admin_secrets.AdminSecretSession, instance=True))
        api = AwsCli('fixture', conf.read(self.settings).text('region'), 1, execute=execute)
        removal = teardown.TargetRemoval(self.settings, self.state, Path(), admin, api, execute)
        paths = mac_test.StatePaths(self.state, 'aws', platform='linux')
        with (mock.patch.dict(os.environ), mock.patch.object(box, 'builder_state_paths', return_value=paths)):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            self.assertTrue(removal.routing())
        for call in execute.call_args_list:
            environment = cast(dict[str, str], call.kwargs.get('env', {}))
            self.assertEqual(environment.get('XDG_RUNTIME_DIR'), f'/run/user/{os.getuid()}')
        timeout = conf.read(self.settings).whole('deployment_timeout_s')
        self.assertEqual(execute.call_args_list, [
            mock.call(['systemctl', '--user', *arguments, 'aws-target.service'],
                      capture_output=True, text=True, timeout=timeout, check=False, env=mock.ANY)
            for arguments in (['is-enabled'], ['is-active'], ['disable', '--now'])
        ])


class GateBucketRemovalTests(CostFixture):
    def check_bucket_removal(self, *, resume: bool = False) -> None:
        home = conf.read(self.settings).text('region')
        deployment = 'fixture'
        bucket = 'cloud-claude-gate-' + deployment
        contents = {'requests/fixture.json', 'source/fixture.pack'}
        calls: list[str] = []
        emptied: list[set[str]] = []
        status = 'DELETE_IN_PROGRESS' if resume else 'CREATE_COMPLETE'

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal status
            operation = arguments[6]
            calls.append(operation)
            if arguments[5] == 's3api':
                self.assertEqual(arguments[arguments.index('--bucket') + 1], bucket)
                self.assertEqual(arguments[arguments.index('--expected-bucket-owner') + 1], FIXTURE_ACCOUNT)
            reply: dict[str, object] = {}
            if operation == 'describe-stacks':
                stack: dict[str, object] = {'StackName': 'fixture', 'StackId': 'fixture', 'StackStatus': status}
                if status != 'DELETE_IN_PROGRESS':
                    stack['Outputs'] = [{'OutputKey': 'GateBucket', 'OutputValue': bucket}]
                reply = {'Stacks': [stack]}
                if status == 'DELETE_IN_PROGRESS':
                    status = 'DELETE_FAILED'
            elif operation == 'describe-stack-events':
                self.assertEqual(status, 'DELETE_FAILED')
                reply = {'StackEvents': [{'LogicalResourceId': 'GateBucket', 'ResourceStatus': 'DELETE_FAILED',
                    'ResourceStatusReason': 'The bucket you tried to delete is not empty'}]}
            elif operation == 'get-bucket-tagging':
                reply = {'TagSet': [{'Key': 'GateDeployment', 'Value': deployment}]}
            elif operation == 'list-objects-v2':
                reply = {'Contents': [{'Key': key} for key in sorted(contents)]}
            elif operation == 'delete-objects':
                payload = ledger.mapping(cast(object, json.loads(arguments[arguments.index('--delete') + 1])))
                keys = {ledger.text(row, 'Key') for row in ledger.rows(payload, 'Objects')}
                self.assertEqual(keys, contents)
                emptied.append(keys)
                contents.clear()
            elif operation == 'delete-stack':
                self.assertFalse(contents)
                if status == 'CREATE_COMPLETE':
                    contents.add('source/late.pack')
                    status = 'DELETE_FAILED'
                else:
                    status = 'DELETE_COMPLETE'
            else:
                raise AssertionError(arguments)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        api = AwsCli('fixture', home, 1, execute=execute)
        admin = cast(admin_secrets.AdminSecretSession, mock.create_autospec(admin_secrets.AdminSecretSession, instance=True))
        removal = teardown.TargetRemoval(self.settings, self.state, Path(), admin, api, execute)
        removal.identity = replace(removal.identity, stack_id='fixture', deployment_id=deployment, account_id=FIXTURE_ACCOUNT)
        self.assertTrue(removal.foundation())
        self.assertFalse(contents)
        self.assertEqual(calls.count('delete-stack'), 1 if resume else 2)
        self.assertEqual(calls.count('describe-stack-events'), 1)
        self.assertEqual(calls.count('get-bucket-tagging'), 1 if resume else 2)
        expected = [{'requests/fixture.json', 'source/fixture.pack'}]
        if not resume:
            expected.append({'source/late.pack'})
        self.assertEqual(emptied, expected)

    def test_down_empties_the_home_gate_bucket_and_retries_after_a_late_write(self) -> None:
        self.check_bucket_removal()

    def test_down_reads_fresh_bucket_output_after_a_resumed_delete_fails(self) -> None:
        self.check_bucket_removal(resume=True)

    def test_down_refuses_a_gate_bucket_for_another_deployment(self) -> None:
        stack: dict[str, object] = {'Outputs': [{'OutputKey': 'GateBucket', 'OutputValue': 'cloud-claude-gate-old'}]}
        with self.assertRaisesRegex(ValueError, 'GateBucket differs from the saved deployment'):
            _ = teardown.verified_gate_bucket(stack, 'current')

    def test_gate_bucket_drain_refuses_a_replacement_tag_or_owner(self) -> None:
        for owner_matches in (True, False):
            with self.subTest(owner_matches=owner_matches):
                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    self.assertEqual(arguments[5:11], ['s3api', 'get-bucket-tagging', '--bucket',
                        'cloud-claude-gate-current', '--expected-bucket-owner', FIXTURE_ACCOUNT])
                    if not owner_matches:
                        return subprocess.CompletedProcess(arguments, 1, '', 'AccessDenied')
                    return subprocess.CompletedProcess(arguments, 0,
                        json.dumps({'TagSet': [{'Key': 'GateDeployment', 'Value': 'old'}]}), '')

                api = AwsCli('fixture', conf.read(self.settings).text('region'), 1, execute=execute)
                expected_type = ValueError if owner_matches else AwsUnavailable
                expected_reason = 'live gate bucket tag differs' if owner_matches else 'AccessDenied'
                with self.assertRaisesRegex(expected_type, expected_reason):
                    teardown.empty_gate_bucket(api, 'cloud-claude-gate-current',
                                               deployment='current', account_id=FIXTURE_ACCOUNT)

    def test_gate_bucket_removal_uses_at_most_500_keys_per_batch(self) -> None:
        region = conf.read(self.settings).text('region')
        deployment = 'a' * 32
        bucket = 'cloud-claude-gate-' + deployment
        contents = [f'source/fixture-{index:04d}.pack' for index in range(1001)]
        sizes: list[int] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments[arguments.index('--expected-bucket-owner') + 1], FIXTURE_ACCOUNT)
            if 'get-bucket-tagging' in arguments:
                return subprocess.CompletedProcess(arguments, 0,
                    json.dumps({'TagSet': [{'Key': 'GateDeployment', 'Value': deployment}]}), '')
            if 'list-objects-v2' in arguments:
                self.assertIn('--no-paginate', arguments)
                limit = int(arguments[arguments.index('--max-keys') + 1])
                self.assertEqual(limit, 500)
                reply = {'Contents': [{'Key': key} for key in contents[:limit]]}
                return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
            self.assertIn('delete-objects', arguments)
            payload = arguments[arguments.index('--delete') + 1]
            keys = ledger.rows(ledger.mapping(cast(object, json.loads(payload))), 'Objects')
            sizes.append(len(keys))
            self.assertEqual([ledger.text(key, 'Key') for key in keys], contents[:len(keys)])
            del contents[:len(keys)]
            return subprocess.CompletedProcess(arguments, 0, '{}', '')

        teardown.empty_gate_bucket(AwsCli('fixture', region, 1, execute=execute), bucket,
                                   deployment=deployment, account_id=FIXTURE_ACCOUNT)
        self.assertEqual(sizes, [500, 500, 1])
        self.assertFalse(contents)
