"""List 950: AWS is off by default, so each AWS call of the scaler code must be in a scaler policy.

A new call fails this test until it is in SCALER_CALLS and a stack template allows it.
deploy.py, teardown.py and box.py run with the administrator
profile, and plan_run.py runs with the plan identity; this test does not cover them.
"""
from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path
from typing import cast

from scripts.aws_target import deploy

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'scripts/aws_target'
TEMPLATE = ROOT / 'docs/plans/builds-aws/cloudformation.json'
CALL_METHODS = frozenset(('call', '_run', 'ec2_dry_run'))

# Each AWS CLI operation of each module that runs with the scaler credentials (credentials_profile).
SCALER_CALLS: dict[str, frozenset[tuple[str, str]]] = {
    'aws_cli.py': frozenset(),
    'aws_target.py': frozenset({('ce', 'get-cost-and-usage'), ('ec2', 'describe-images'),
                                ('ec2', 'describe-spot-price-history'), ('ec2', 'get-spot-placement-scores'),
                                ('service-quotas', 'get-service-quota')}),
    'cloud_gate.py': frozenset({('configure', 'export-credentials'), ('ec2', 'describe-instances'),
                                ('ec2', 'describe-spot-price-history'), ('ec2', 'run-instances'),
                                ('ec2', 'terminate-instances'), ('s3api', 'get-object'),
                                ('s3api', 'list-objects-v2'), ('s3api', 'put-object')}),
    'gpu_size_trial.py': frozenset({
        ('configure', 'export-credentials'), ('ec2', 'describe-instance-type-offerings'),
        ('ec2', 'describe-instance-types'), ('ec2', 'describe-instances'), ('ec2', 'describe-spot-price-history'),
        ('ec2', 'run-instances'), ('s3', 'cp'), ('s3api', 'abort-multipart-upload'), ('s3api', 'complete-multipart-upload'),
        ('s3api', 'create-bucket'), ('s3api', 'create-multipart-upload'), ('s3api', 'get-bucket-tagging'),
        ('s3api', 'get-object'), ('s3api', 'head-bucket'), ('s3api', 'head-object'), ('s3api', 'list-objects-v2'),
        ('s3api', 'put-bucket-encryption'), ('s3api', 'put-bucket-lifecycle-configuration'),
        ('s3api', 'put-bucket-policy'), ('s3api', 'put-bucket-tagging'), ('s3api', 'put-object'),
        ('s3api', 'put-public-access-block'), ('s3api', 'upload-part-copy'),
        ('sts', 'get-caller-identity'),
    }),
    'quota_requests.py': frozenset({('service-quotas', 'list-requested-service-quota-change-history-by-quota')}),
}

SERVICE_PREFIXES = {'s3api': 's3', 'service-quotas': 'servicequotas'}
IAM_ACTIONS: dict[tuple[str, str], tuple[str, ...]] = {
    ('configure', 'export-credentials'): (),
    ('s3', 'cp'): ('s3:PutObject', 's3:AbortMultipartUpload'),
    ('s3api', 'complete-multipart-upload'): ('s3:PutObject',),
    ('s3api', 'create-bucket'): ('s3:CreateBucket', 's3:TagResource'),
    ('s3api', 'create-multipart-upload'): ('s3:PutObject',),
    ('s3api', 'head-bucket'): ('s3:ListBucket',),
    ('s3api', 'head-object'): ('s3:GetObject',),
    ('s3api', 'list-objects-v2'): ('s3:ListBucket',),
    ('s3api', 'put-bucket-encryption'): ('s3:PutEncryptionConfiguration',),
    ('s3api', 'put-bucket-lifecycle-configuration'): ('s3:PutLifecycleConfiguration',),
    ('s3api', 'put-public-access-block'): ('s3:PutBucketPublicAccessBlock',),
    ('s3api', 'upload-part-copy'): ('s3:GetObject', 's3:PutObject'),
    ('sts', 'get-caller-identity'): (),
}


def aws_calls(path: Path) -> frozenset[tuple[str, str]]:
    """Each (service, operation) that the module passes to an AwsCli call as literal text."""
    found: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr not in CALL_METHODS:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            continue
        operation = node.args[0].value
        service = 'ec2'
        for keyword in node.keywords:
            if keyword.arg == 'service' and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                service = keyword.value.value
        if '-' in operation or service in ('s3', 'lambda'):
            found.add((service, operation))
    return frozenset(found)


def iam_actions(service: str, operation: str) -> tuple[str, ...]:
    """Return the IAM actions that the scaler needs for the operation."""
    if (service, operation) in IAM_ACTIONS:
        return IAM_ACTIONS[service, operation]
    return (SERVICE_PREFIXES.get(service, service) + ':' + ''.join(part.capitalize() for part in operation.split('-')),)


def _statements(node: object) -> list[dict[str, object]]:
    if isinstance(node, dict):
        row = cast(dict[str, object], node)
        if 'Action' in row:
            return [row]
        return [statement for value in row.values() for statement in _statements(value)]
    if isinstance(node, list):
        return [statement for value in cast(list[object], node) for statement in _statements(value)]
    return []


def scaler_allowed_actions() -> frozenset[str]:
    """Return the actions that the stack template grants to the scaler."""
    allowed: set[str] = set()
    resources = cast(dict[str, dict[str, object]], json.loads(TEMPLATE.read_text())['Resources'])
    for resource in resources.values():
        properties = cast(dict[str, object], resource.get('Properties', {}))
        if resource.get('Type') != 'AWS::IAM::ManagedPolicy' or {'Ref': 'ScalerUser'} not in cast(list[object], properties.get('Users', [])):
            continue
        for statement in _statements(properties.get('PolicyDocument')):
            if statement.get('Effect') != 'Allow':
                continue
            actions = statement['Action']
            allowed.update(cast(list[str], actions) if isinstance(actions, list) else (cast(str, actions),))
    return frozenset(allowed)


class ScalerPermissionTests(unittest.TestCase):
    def test_each_scaler_module_makes_only_its_listed_aws_calls(self) -> None:
        for name, expected in SCALER_CALLS.items():
            with self.subTest(module=name):
                self.assertEqual(aws_calls(PACKAGE / name), expected)

    def test_each_listed_scaler_call_is_allowed_by_a_scaler_policy(self) -> None:
        allowed = scaler_allowed_actions()
        for name, calls in SCALER_CALLS.items():
            for service, operation in sorted(calls):
                with self.subTest(module=name, operation=operation):
                    for action in iam_actions(service, operation):
                        self.assertIn(action, allowed)


class LaunchStopPermissionTests(unittest.TestCase):
    def test_only_home_expiry_can_attach_the_count_block(self) -> None:
        resources = cast(dict[str, dict[str, object]], json.loads(TEMPLATE.read_text())['Resources'])
        expiry = _statements(resources['GateExpiryRole'])
        iam = [row for row in expiry if 'iam:' in str(row['Action'])]
        self.assertEqual(iam, [{
            'Effect': 'Allow', 'Action': ['iam:AttachUserPolicy'],
            'Resource': {'Fn::GetAtt': ['ScalerUser', 'Arn']},
            'Condition': {'ArnEquals': {'iam:PolicyARN': {'Ref': 'GateLaunchStopPolicy'}}},
        }])
        for action in ('ec2:DescribeInstances', 'ec2:TerminateInstances'):
            self.assertTrue(any(row.get('Effect') == 'Allow' and action in cast(list[str], row['Action'])
                                for row in expiry))
        for row in _statements(deploy.region_gate_template()):
            self.assertNotIn('iam:', str(row['Action']))
        self.assertTrue({'ec2:DescribeInstances', 'ec2:TerminateInstances'} <= scaler_allowed_actions())

    def test_budget_reset_can_only_detach_its_own_block(self) -> None:
        resources = cast(dict[str, dict[str, object]], json.loads(TEMPLATE.read_text())['Resources'])
        roles = _statements(resources['BudgetRole'])
        detach, = [row for row in roles if 'iam:DetachUserPolicy' in cast(list[str], row['Action'])]
        self.assertEqual(detach['Resource'], {'Fn::GetAtt': ['ScalerUser', 'Arn']})
        self.assertEqual(detach['Condition'], {'ArnEquals': {'iam:PolicyARN': {'Ref': 'BudgetBlockPolicy'}}})
        budget = cast(dict[str, object], resources['BudgetEnforcement']['Properties'])
        self.assertEqual(cast(dict[str, object], budget['Definition'])['IamActionDefinition'], {
            'PolicyArn': {'Ref': 'BudgetBlockPolicy'}, 'Users': [{'Ref': 'ScalerUser'}],
        })
        launch_stop = cast(dict[str, object], resources['GateLaunchStopPolicy']['Properties'])
        self.assertNotIn('Users', launch_stop)
        self.assertEqual(_statements(launch_stop['PolicyDocument']), [{
            'Effect': 'Deny', 'Action': ['ec2:StartInstances', 'ec2:RunInstances'], 'Resource': '*',
        }])
        self.assertTrue({('iam', 'detach-user-policy'), ('iam', 'list-attached-user-policies'), ('lambda', 'invoke')}
                        <= aws_calls(PACKAGE / 'deploy.py'))


if __name__ == '__main__':
    _ = unittest.main()
