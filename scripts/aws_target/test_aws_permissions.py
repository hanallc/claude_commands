"""Check the AWS calls and the grants for the scaler and cost reader.

A new call must appear in the expected calls and have a grant in a stack template.
The account charge function serves the hourly refresh and the approved setup probe.
"""
from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / 'scripts/aws_target'
TEMPLATES = (ROOT / 'docs/plans/builds-aws/cloudformation.json', ROOT / 'docs/plans/builds-aws/hana-cloudformation.json')
CALL_METHODS = frozenset(('call', '_run', 'ec2_dry_run'))

# Each AWS CLI operation of each module that runs with the scaler credentials (credentials_profile).
SCALER_CALLS: dict[str, frozenset[tuple[str, str]]] = {
    'aws_cli.py': frozenset({('ec2', 'describe-instances')}),
    'aws_target.py': frozenset({('ec2', 'describe-spot-price-history'), ('ec2', 'describe-volumes'),
                                ('ec2', 'get-spot-placement-scores'), ('service-quotas', 'get-service-quota')}),
    'cloud_gate.py': frozenset({('configure', 'export-credentials'), ('ec2', 'describe-instances'),
                                ('ec2', 'describe-spot-price-history'), ('ec2', 'run-instances'),
                                ('ec2', 'terminate-instances'), ('s3api', 'get-object'),
                                ('s3api', 'list-objects-v2'), ('s3api', 'put-object')}),
    'gpu_size_trial.py': frozenset({('configure', 'export-credentials'), ('ec2', 'describe-instance-type-offerings'),
                                    ('ec2', 'describe-instances'), ('ec2', 'describe-spot-price-history'),
                                    ('ec2', 'run-instances'), ('s3api', 'list-objects-v2'), ('s3api', 'put-object'),
                                    ('service-quotas', 'get-service-quota')}),
    'hana_provider.py': frozenset({('configure', 'export-credentials')}),
    'hana_transport.py': frozenset({('configure', 'export-credentials'), ('s3api', 'put-object')}),
    'quota_requests.py': frozenset({('service-quotas', 'list-requested-service-quota-change-history-by-quota')}),
}
COST_READER_CALLS = {'aws_target.py': frozenset({('ce', 'get-cost-and-usage')})}

# Operations that make no AWS request, so no policy needs them.
LOCAL_OPERATIONS = frozenset({('configure', 'export-credentials')})
SERVICE_PREFIXES = {'s3api': 's3', 'service-quotas': 'servicequotas'}
IAM_ACTIONS = {('s3api', 'list-objects-v2'): 's3:ListBucket'}


def aws_calls(path: Path) -> frozenset[tuple[str, str]]:
    """Each (service, operation) that the module passes to an AwsCli call as literal text."""
    found: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr not in CALL_METHODS:
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            continue
        operation = node.args[0].value
        if '-' not in operation:
            continue
        service = 'ec2'
        for keyword in node.keywords:
            if keyword.arg == 'service' and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                service = keyword.value.value
        found.add((service, operation))
    return frozenset(found)


def iam_action(service: str, operation: str) -> str:
    """The IAM action of one AWS CLI operation."""
    if (service, operation) in IAM_ACTIONS:
        return IAM_ACTIONS[service, operation]
    return SERVICE_PREFIXES.get(service, service) + ':' + ''.join(part.capitalize() for part in operation.split('-'))


def _statements(node: object) -> list[dict[str, object]]:
    if isinstance(node, dict):
        row = cast(dict[str, object], node)
        if 'Action' in row:
            return [row]
        return [statement for value in row.values() for statement in _statements(value)]
    if isinstance(node, list):
        return [statement for value in cast(list[object], node) for statement in _statements(value)]
    return []


def allowed_actions(node: object) -> frozenset[str]:
    allowed: set[str] = set()
    for statement in _statements(node):
        if statement.get('Effect') != 'Allow':
            continue
        actions = statement['Action']
        allowed.update(cast(list[str], actions) if isinstance(actions, list) else (cast(str, actions),))
    return frozenset(allowed)


def scaler_allowed_actions() -> frozenset[str]:
    """Each action that an Allow statement of a scaler user policy names in the stack templates."""
    allowed: set[str] = set()
    for template in TEMPLATES:
        resources = cast(dict[str, dict[str, object]], json.loads(template.read_text())['Resources'])
        for resource in resources.values():
            properties = cast(dict[str, object], resource.get('Properties', {}))
            if resource.get('Type') != 'AWS::IAM::ManagedPolicy' or {'Ref': 'ScalerUser'} not in cast(list[object], properties.get('Users', [])):
                continue
            allowed.update(allowed_actions(properties.get('PolicyDocument')))
    return frozenset(allowed)


class ScalerPermissionTests(unittest.TestCase):
    def test_each_scaler_module_makes_only_its_listed_aws_calls(self) -> None:
        for name, expected in SCALER_CALLS.items():
            with self.subTest(module=name):
                self.assertEqual(aws_calls(PACKAGE / name), expected | COST_READER_CALLS.get(name, frozenset()))

    def test_each_listed_scaler_call_is_allowed_by_a_scaler_policy(self) -> None:
        allowed = scaler_allowed_actions()
        for name, calls in SCALER_CALLS.items():
            for service, operation in sorted(calls - LOCAL_OPERATIONS):
                with self.subTest(module=name, operation=operation):
                    self.assertIn(iam_action(service, operation), allowed)

    def test_cost_explorer_calls_use_the_cost_reader_grant(self) -> None:
        resources = cast(dict[str, dict[str, object]], json.loads(TEMPLATES[0].read_text())['Resources'])
        properties = cast(dict[str, object], resources['CostReaderUser']['Properties'])
        calls = {iam_action(service, operation) for name in SCALER_CALLS
                 for service, operation in aws_calls(PACKAGE / name) if service == 'ce'}
        self.assertEqual(calls, allowed_actions(properties['Policies']))
        self.assertFalse(calls & scaler_allowed_actions())


if __name__ == '__main__':
    _ = unittest.main()
