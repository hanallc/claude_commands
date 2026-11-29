"""Probe: find what the slow boot stub test runs on the AWS box. Not for main."""
from __future__ import annotations

import collections
import os
import re
import subprocess
import threading
import time
import unittest
from unittest import mock

from scripts.aws_target import test_gate_box as boxtests


class Probe(unittest.TestCase):
    def test_probe(self) -> None:
        samples: collections.Counter[str] = collections.Counter()
        long_lived: dict[str, int] = {}
        stop = threading.Event()
        me = os.getpid()

        def sample() -> None:
            while not stop.is_set():
                rows = subprocess.run(['ps', '-eo', 'pid=,ppid=,etimes=,pcpu=,args='], capture_output=True, text=True,
                                      check=False).stdout.splitlines()
                parent: dict[int, int] = {}
                line_of: dict[int, str] = {}
                for row in rows:
                    parts = row.split(None, 4)
                    if len(parts) < 5:
                        continue
                    parent[int(parts[0])] = int(parts[1])
                    line_of[int(parts[0])] = f'{parts[2]}s {parts[3]}% {parts[4][:160]}'
                for pid, line in line_of.items():
                    walk, seen = pid, 0
                    while walk in parent and walk != me and seen < 50:
                        walk, seen = parent[walk], seen + 1
                    if walk == me and pid != me and 'ps -eo' not in line:
                        name = re.sub(r'^\S+s \S+% ', '', line)[:120]
                        samples[name] += 1
                        long_lived[name] = max(long_lived.get(name, 0), int(line.split('s', 1)[0]))
                time.sleep(0.25)

        traces: list[str] = []
        real_run = subprocess.run

        def traced(*args: object, **kwargs: object) -> object:
            command = args[0] if args else kwargs.get('args')
            if isinstance(command, list) and command[:2] == ['bash', '-x']:
                env = dict(kwargs['env'])  # pyright: ignore[reportArgumentType]
                env['PS4'] = '+${EPOCHREALTIME} '
                kwargs['env'] = env
                reply = real_run(*args, **kwargs)  # pyright: ignore
                traces.append(reply.stderr)
                return reply
            return real_run(*args, **kwargs)  # pyright: ignore

        thread = threading.Thread(target=sample, daemon=True)
        thread.start()
        started = time.monotonic()
        case = boxtests.GateBoxTests('test_candidate_without_entry_point_publishes_named_refusal')
        result = unittest.TestResult()
        with mock.patch.object(boxtests.subprocess, 'run', side_effect=traced):
            case.run(result)
        seconds = time.monotonic() - started
        stop.set()
        thread.join()
        gaps: list[tuple[float, str]] = []
        for trace in traces:
            stamped = [(float(m.group(1)), line) for line in trace.splitlines()
                       if (m := re.match(r'\++(\d+\.\d+) ', line))]
            for (at, line), (after, _) in zip(stamped, stamped[1:]):
                gaps.append((after - at, line[:200]))
        gaps.sort(reverse=True)
        report = [f'seconds={seconds:.1f} failures={len(result.failures)} errors={len(result.errors)}',
                  f'env FONTCONFIG_FILE={os.environ.get("FONTCONFIG_FILE", "")!r}',
                  '--- top gaps']
        report += [f'{gap:.2f} {line}' for gap, line in gaps[:25]]
        report.append('--- most sampled descendants')
        report += [f'{count} max_age={long_lived[name]} {name}' for name, count in samples.most_common(30)]
        report += [str(item[1])[:1500] for item in result.failures + result.errors]
        self.fail('\n'.join(report))
