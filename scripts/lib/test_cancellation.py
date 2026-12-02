"""Check cancellation masks and deferral of stop requests."""
from __future__ import annotations

import ast
from collections.abc import Callable, Iterator, Sequence
from contextlib import nullcontext
from contextvars import copy_context
import dis
from pathlib import Path
import signal
import sys
import tempfile
from textwrap import dedent
import threading
from types import CodeType, FrameType
from typing import Protocol, cast
import unittest

from scripts.lib import cancellation
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


def named_attribute(node: ast.AST, module: str, name: str) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == name
            and isinstance(node.value, ast.Name) and node.value.id == module)


def cancellation_call(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and named_attribute(node.func, "cancellation", name)


type HandlerFunction = ast.FunctionDef | ast.AsyncFunctionDef


def raises_on_stop(function: HandlerFunction) -> bool:
    return any(isinstance(child, ast.Raise) or cancellation_call(child, "stop") for child in ast.walk(function))


def imported_names(nodes: list[ast.AST], package: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    bindings: dict[str, tuple[str, ...]] = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = tuple(alias.name.split("."))
                if alias.asname is None:
                    bindings[parts[0]] = parts[:1]
                else:
                    bindings[alias.asname] = parts
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            prefix = package[:len(package) - node.level + 1] if node.level else ()
            if node.module:
                prefix += tuple(node.module.split("."))
            for alias in node.names:
                bindings[alias.asname or alias.name] = (*prefix, alias.name)
    return bindings


def handler_name_parts(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute) and (parts := handler_name_parts(node.value)):
        return (*parts, node.attr)
    return ()


def imported_handler_raises(root: Path, parts: tuple[str, ...]) -> bool:
    if len(parts) < 3 or parts[0] != "scripts":
        return False
    module = root.joinpath(*parts[:-1])
    for path in (module.with_suffix(".py"), module / "__init__.py"):
        if path.is_file():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == parts[-1]
                       and raises_on_stop(node) for node in tree.body)
    return False


def has_raising_handler(nodes: list[ast.AST], root: Path, package: tuple[str, ...]) -> bool:
    functions = [node for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    local_names = {node.name for node in functions}
    raising_functions = {node.name for node in functions if raises_on_stop(node)}
    imports = imported_names(nodes, package)
    for node in nodes:
        if not isinstance(node, ast.Call) or not named_attribute(node.func, "signal", "signal"):
            continue
        handler = node.args[1] if len(node.args) >= 2 else next(
            (keyword.value for keyword in node.keywords if keyword.arg == "handler"), None)
        if isinstance(handler, ast.Lambda):
            return True
        if isinstance(handler, ast.Attribute):
            if named_attribute(handler, "signal", "default_int_handler"):
                return True
            if any(named_attribute(handler, "signal", name) for name in ("SIG_IGN", "SIG_DFL")):
                continue
        if not isinstance(handler, (ast.Name, ast.Attribute)):
            continue
        name = handler.id if isinstance(handler, ast.Name) else handler.attr
        if name in raising_functions:
            return True
        if name in local_names:
            continue
        parts = handler_name_parts(handler)
        if parts and parts[0] in imports and imported_handler_raises(root, (*imports[parts[0]], *parts[1:])):
            return True
    return False


def code_objects(code: CodeType) -> Iterator[CodeType]:
    yield code
    for constant in cast(tuple[object, ...], code.co_consts):
        if isinstance(constant, CodeType):
            yield from code_objects(constant)


class ExceptionRegion(Protocol):
    @property
    def start(self) -> int: ...

    @property
    def end(self) -> int: ...

    @property
    def target(self) -> int: ...


def unprotected_back_jumps(code: CodeType) -> Iterator[tuple[int, int]]:
    entries = cast(Sequence[ExceptionRegion], getattr(dis.Bytecode(code), "exception_entries"))
    if not entries:
        return
    instructions = {instruction.offset: instruction for instruction in dis.get_instructions(code)}
    for jump in instructions.values():
        if jump.opname != "JUMP_BACKWARD" or any(entry.start <= jump.offset < entry.end for entry in entries):
            continue
        target = cast(object, jump.argval)
        if not isinstance(target, int) or (header := instructions.get(target)) is None:
            continue
        # Source handlers start with PUSH_EXC_INFO. Compiler cleanup handlers do not.
        if not any(entry.start <= target < entry.end and instructions[entry.target].opname == "PUSH_EXC_INFO"
                   for entry in entries if entry.target in instructions):
            continue
        header_line = header.positions.lineno if header.positions else None
        if header_line is not None:
            jump_line = jump.positions.lineno if jump.positions else None
            yield header_line, jump_line or header_line


type Loop = ast.For | ast.AsyncFor | ast.While
type CodeScope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Module
type TraceFunction = Callable[[FrameType, str, object], TraceFunction | None]


def enclosing_blocks(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> Iterator[ast.AST]:
    while node in parents:
        node = parents[node]
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            return


def scope_key(scope: CodeScope) -> tuple[str, int]:
    if isinstance(scope, ast.Module):
        return "<module>", 1
    first = scope.decorator_list[0].lineno if scope.decorator_list else scope.lineno
    return scope.name, first


def defers_stops(node: ast.AST) -> bool:
    return isinstance(node, ast.With) and any(cancellation_call(item.context_expr, "deferred_stops") for item in node.items)


def module_stop_violations(tree: ast.Module, path: str, nodes: list[ast.AST]) -> Iterator[str]:
    parents = {child: node for node in nodes for child in ast.iter_child_nodes(node)}
    loops: dict[tuple[str, int], list[Loop]] = {}
    protected: set[Loop] = set()
    for node in nodes:
        if not isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.Yield, ast.YieldFrom)):
            continue
        blocks = list(enclosing_blocks(node, parents))
        scope = blocks[-1]
        assert isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
        deferred = any(defers_stops(block) for block in blocks)
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            if deferred:
                yield f"{path}:{node.lineno} ({scope_key(scope)[0]}): yield inside cancellation.deferred_stops()"
            continue
        loops.setdefault(scope_key(scope), []).append(node)
        if deferred and isinstance(first := node.body[0], ast.Expr) and cancellation_call(first.value, "check"):
            protected.add(node)

    for code in code_objects(compile(tree, path, "exec", dont_inherit=True)):
        candidates = loops.get((code.co_name, code.co_firstlineno), [])
        missing: set[int] = set()
        for header, jump in unprotected_back_jumps(code):
            loop = max((node for node in candidates if node.lineno <= min(header, jump)
                        and max(header, jump) <= (node.end_lineno or node.lineno)),
                       key=lambda node: (node.lineno, node.col_offset), default=None)
            if loop not in protected:
                missing.add(loop.lineno if loop is not None else header)
        for line in sorted(missing):
            yield f"{path}:{line} ({code.co_qualname}): loop needs cancellation.deferred_stops() and cancellation.check()"


class CancellationGuardTests(unittest.TestCase):
    def test_recognizes_method_and_keyword_handler_registrations(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = ("scripts", "fixture")
        imported = root.joinpath(*package, "handlers.py")
        imported.parent.mkdir(parents=True)
        _ = imported.write_text(dedent("""\
            def exit_for_signal(signum, frame):
                raise SystemExit

            def stop(signum, frame):
                pass
        """), encoding="utf-8")
        definitions = dedent("""\
            class Receiver:
                def terminate(self, signum, frame):
                    raise SystemExit

                def ignore(self, signum, frame):
                    pass

            def stop(signum, frame):
                cancellation.stop(SystemExit())
        """)
        for registration, raises in (
            ("signal.signal(signum, receiver.terminate)", True),
            ("signal.signal(signalnum=signum, handler=stop)", True),
            ("signal.signal(signum, handler=receiver.terminate)", True),
            ("signal.signal(signum, receiver.ignore)", False),
            ("import scripts.fixture.handlers as handlers\nsignal.signal(signum, handlers.exit_for_signal)", True),
            ("from scripts.fixture import handlers\nsignal.signal(signum, handlers.exit_for_signal)", True),
            ("from scripts.fixture.handlers import exit_for_signal\nsignal.signal(signum, exit_for_signal)", True),
            ("from .handlers import exit_for_signal\nsignal.signal(signum, exit_for_signal)", True),
            ("from . import handlers\nsignal.signal(signum, handlers.exit_for_signal)", True),
            ("def unrelated():\n    from scripts.fixture.handlers import stop\nsignal.signal(signum, stop)", True),
            (dedent("""\
                def unrelated():
                    from scripts.fixture.handlers import exit_for_signal

                def exit_for_signal(signum, frame):
                    pass

                signal.signal(signum, exit_for_signal)
            """), False),
        ):
            with self.subTest(registration=registration):
                tree = ast.parse(definitions + registration)
                self.assertEqual(has_raising_handler(list(ast.walk(tree)), root, package), raises)

    def test_signal_handlers_protect_loop_back_jumps(self) -> None:
        root = Path(__file__).resolve().parents[2]
        violations: list[str] = []
        for path in sorted((root / "scripts").rglob("*.py")):
            relative = path.relative_to(root)
            if path.name.startswith("test_") or path.name.endswith("_test_support.py") or "node_modules" in relative.parts:
                continue
            source = path.read_text(encoding="utf-8")
            if "signal.signal(" not in source:
                continue
            tree = ast.parse(source, filename=str(relative))
            nodes = list(ast.walk(tree))
            if has_raising_handler(nodes, root, relative.parent.parts):
                violations.extend(module_stop_violations(tree, str(relative), nodes))
        if violations:
            self.fail("\n" + "\n".join(violations))


class CancellationTests(unittest.TestCase):
    def test_signal_at_loop_back_jump_raises_at_check_and_runs_finally(self) -> None:
        events: list[str] = []
        request = SystemExit(128 + signal.SIGTERM)

        def run_loop() -> None:
            try:
                with cancellation.deferred_stops():
                    for _ in range(2):
                        cancellation.check()
                        events.append("body")
            finally:
                events.append("finally")

        def receive_stop(_number: int, _frame: FrameType | None) -> None:
            cancellation.stop(request)
            events.append("handler returned")

        back_jump = next(instruction.offset for instruction in dis.get_instructions(run_loop)
                         if instruction.opname == "JUMP_BACKWARD")

        def trace(frame: FrameType, event: str, _argument: object) -> TraceFunction | None:
            if frame.f_code is not run_loop.__code__:
                return None
            frame.f_trace_opcodes = True
            if event == "opcode" and frame.f_lasti == back_jump:
                events.append("back jump")
                signal.raise_signal(signal.SIGTERM)
            return trace

        previous_handler = signal.signal(signal.SIGTERM, receive_stop)
        previous_trace = cast(TraceFunction | None, sys.gettrace())
        try:
            sys.settrace(trace)
            with self.assertRaises(SystemExit) as caught:
                run_loop()
        finally:
            sys.settrace(previous_trace)
            _ = signal.signal(signal.SIGTERM, previous_handler)
        self.assertIs(caught.exception, request)
        self.assertEqual(events, ["body", "back jump", "handler returned", "finally"])

    def test_stop_raises_or_defers_for_the_current_mode(self) -> None:
        for deferred, waiting, expected in (
            (False, False, []),
            (True, False, ["stop returned"]),
            (True, True, []),
        ):
            with self.subTest(deferred=deferred, waiting=waiting):
                events: list[str] = []
                request = KeyboardInterrupt()

                def receive_stop() -> None:
                    cancellation.stop(request)
                    events.append("stop returned")

                with self.assertRaises(KeyboardInterrupt) as caught:
                    with cancellation.deferred_stops() if deferred else nullcontext():
                        if waiting:
                            cancellation.interruptible(receive_stop)
                        else:
                            receive_stop()
                self.assertIs(caught.exception, request)
                self.assertEqual(events, expected)

    def test_nested_wait_raises_pending_stop_and_region_exit_chains_error(self) -> None:
        request = SystemExit(143)
        error = ValueError("loop failed")

        def wait() -> None:
            self.fail("The wait started with a pending stop.")

        with self.assertRaises(SystemExit) as escaped:
            with cancellation.deferred_stops():
                cancellation.stop(request)
                with self.assertRaises(SystemExit) as caught:
                    with cancellation.deferred_stops():
                        cancellation.interruptible(wait)
                self.assertIs(caught.exception, request)
                cancellation.check()
                cancellation.stop(request)
                raise error
        self.assertIs(escaped.exception, request)
        self.assertIs(escaped.exception.__context__, error)
        cancellation.check()

    def test_stop_in_a_copied_thread_context_preserves_the_creators_stop(self) -> None:
        creator_request = SystemExit(128 + signal.SIGTERM)
        worker_request = KeyboardInterrupt()
        received: list[KeyboardInterrupt] = []

        def stop_worker() -> None:
            try:
                with cancellation.deferred_stops():
                    cancellation.stop(worker_request)
            except KeyboardInterrupt as request:
                received.append(request)

        with cancellation.deferred_stops():
            cancellation.stop(creator_request)
            worker = threading.Thread(target=copy_context().run, args=(stop_worker,), daemon=True)
            worker.start()
            worker.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(worker.is_alive())
            with self.assertRaises(SystemExit) as caught:
                cancellation.check()
        self.assertIs(caught.exception, creator_request)
        self.assertEqual(received, [worker_request])

    def test_masked_thread_blocks_cancellation_and_preserves_the_creators_mask(self) -> None:
        before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        masks: list[frozenset[int]] = []

        def read_mask() -> None:
            masks.append(frozenset(signal.pthread_sigmask(signal.SIG_BLOCK, set())))

        worker = threading.Thread(target=read_mask, daemon=True)
        cancellation.start_masked_thread(worker)
        worker.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(worker.is_alive())
        self.assertTrue(worker.daemon)
        self.assertEqual(masks, [before | {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}])
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, set()), before)

    def test_masked_thread_keeps_the_callers_non_daemon_setting(self) -> None:
        masks: list[frozenset[int]] = []
        worker = threading.Thread(
            target=lambda: masks.append(frozenset(signal.pthread_sigmask(signal.SIG_BLOCK, set()))),
            daemon=False)
        cancellation.start_masked_thread(worker)
        worker.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(worker.is_alive())
        self.assertFalse(worker.daemon)
        self.assertTrue(set(cancellation.CANCELLATION_SIGNALS).issubset(masks[0]))
