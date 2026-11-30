"""Failed commands retain the cause from both captured output streams."""

import ast
import re
import subprocess
import tempfile
from pathlib import Path
import unittest

from scripts.lib.process_failure import failure_detail


STREAM_FALLBACK = re.compile(r"^([A-Za-z_][A-Za-z_0-9.]*)\.(stderr|stdout)\.strip\(\) or "
                             + r"\1\.(stderr|stdout)\.strip\(\)(?:$| or )")


def scans_stream_fallbacks(path: Path) -> bool:
    """Select the Python files that are not test modules or the shared failure module."""
    return path.suffix == ".py" and not path.name.startswith("test_") and path.name != "process_failure.py"


def may_be_a_stripped_stream(node: ast.expr) -> bool:
    """Select operands that can match a stripped stream in the text check."""
    if isinstance(node, ast.BoolOp):
        return True
    if not isinstance(node, ast.Call) or node.args or node.keywords:
        return False
    method = node.func
    return (isinstance(method, ast.Attribute) and method.attr == "strip"
            and isinstance(method.value, ast.Attribute) and method.value.attr in ("stderr", "stdout"))


def tree_stream_fallbacks(tree: ast.AST) -> list[int]:
    """Give the line of each failure expression that discards one captured stream for the other."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or)
                and may_be_a_stripped_stream(node.values[0]) and may_be_a_stripped_stream(node.values[1])):
            matched = STREAM_FALLBACK.match(ast.unparse(node))
            if matched and matched[2] != matched[3]:
                lines.append(node.lineno)
    return lines


def stream_fallback_copies(folder: Path) -> list[tuple[Path, int]]:
    """Find failure expressions that discard one captured stream for the other."""
    return [(path.relative_to(folder), line) for path in sorted(folder.rglob("*.py")) if scans_stream_fallbacks(path)
            for line in tree_stream_fallbacks(ast.parse(path.read_text(), filename=str(path)))]


class ProcessFailureTests(unittest.TestCase):
    def test_scan_detects_either_fallback_order_and_ignores_output_conditions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for first, second in (("stderr", "stdout"), ("stdout", "stderr")):
                with self.subTest(first=first):
                    _ = (folder / "caller.py").write_text(
                        f"detail = result.{first}.strip() or result.{second}.strip()\n"
                        + "if result.returncode or result.stdout.strip() or result.stderr.strip(): pass\n"
                    )
                    _ = (folder / "test_caller.py").write_text(
                        "detail = result.stderr.strip() or result.stdout.strip()\n"
                    )
                    _ = (folder / "process_failure.py").write_text(
                        "detail = result.stderr.strip() or result.stdout.strip()\n"
                    )
                    self.assertEqual(stream_fallback_copies(folder), [(Path("caller.py"), 1)])

    def test_both_streams_are_labelled_with_stderr_before_stdout(self) -> None:
        result = subprocess.CompletedProcess(
            ["validate"], 7, stdout="\ncheck failed\nassertion details\n",
            stderr="  memory wait\nstill waiting\n",
        )
        self.assertEqual(
            failure_detail(result),
            "stderr: memory wait\nstill waiting\nstdout: check failed\nassertion details",
        )

    def test_an_empty_stream_is_omitted_without_losing_the_other_stream(self) -> None:
        for stdout, stderr, expected in (
            ("failed check\n", " \n", "stdout: failed check"),
            ("\n\t", "failed command\n", "stderr: failed command"),
        ):
            with self.subTest(stdout=stdout, stderr=stderr):
                result = subprocess.CompletedProcess(["validate"], 3, stdout=stdout, stderr=stderr)
                self.assertEqual(failure_detail(result), expected)

    def test_no_output_reports_the_failed_exit_code(self) -> None:
        result = subprocess.CompletedProcess(["validate"], 17, stdout="\n", stderr=" ")
        self.assertEqual(failure_detail(result), "exit 17")

    def test_requested_tail_limits_each_stream_independently(self) -> None:
        result = subprocess.CompletedProcess(
            ["validate"], 1, stdout="old check\nfailed check\ncheck detail\n",
            stderr="old wait\nlatest wait\nwait detail\n",
        )
        self.assertEqual(
            failure_detail(result, lines=2),
            "stderr: latest wait\nwait detail\nstdout: failed check\ncheck detail",
        )

    def test_default_tail_retains_only_the_last_twenty_lines(self) -> None:
        output = "\n".join(f"check {number}" for number in range(25))
        result = subprocess.CompletedProcess(["validate"], 1, stdout=output, stderr="")
        self.assertEqual(
            failure_detail(result),
            "stdout: " + "\n".join(f"check {number}" for number in range(5, 25)),
        )


if __name__ == "__main__":
    _ = unittest.main()
