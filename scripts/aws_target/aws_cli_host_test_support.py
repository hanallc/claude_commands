"""Run AWS CLI commands one at a time in the interpreter of the installed CLI.

The real CLI test starts this file with the interpreter of the installed aws program.
It loads the CLI once, then runs each request through awscli.clidriver.main.
Each request carries the full environment and the arguments of one command.
This file imports nothing from the repository, because it runs outside its interpreter.
"""
from collections.abc import Callable
import contextlib
from importlib import import_module
import io
import json
import os
import runpy
import sys
import traceback
from typing import TypedDict, cast


class Request(TypedDict):
    arguments: list[str]
    environment: dict[str, str]


def _captured() -> tuple[io.BytesIO, io.TextIOWrapper]:
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="utf-8", errors="replace", write_through=True)


def _run(arguments: list[str], environment: dict[str, str]) -> dict[str, object]:
    cli_main = cast(Callable[[], object], getattr(import_module("awscli.clidriver"), "main"))
    os.environ.clear()
    os.environ.update(environment)
    sys.argv = ["aws", *arguments]
    out_raw, out = _captured()
    err_raw, err = _captured()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        sys.stdin = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        try:
            code = cli_main()
        except SystemExit as error:
            if error.code is None or isinstance(error.code, int):
                code = error.code or 0
            else:
                print(error.code, file=sys.stderr)
                code = 1
        except Exception:
            traceback.print_exc()
            code = 1
    return {"code": code if isinstance(code, int) else 1,
            "stdout": out_raw.getvalue().decode("utf-8", errors="replace"),
            "stderr": err_raw.getvalue().decode("utf-8", errors="replace")}


def main() -> int:
    requests = os.fdopen(os.dup(0), "r", encoding="utf-8")
    replies = os.fdopen(os.dup(1), "w", encoding="utf-8")
    # Text that the CLI writes to the real descriptors cannot reach the reply stream.
    empty = os.open(os.devnull, os.O_RDWR)
    _ = os.dup2(empty, 0)
    _ = os.dup2(empty, 1)
    _ = runpy.run_path(sys.argv[1], run_name="aws_cli_host")
    _ = replies.write("ready\n")
    replies.flush()
    for line in requests:
        request = cast(Request, json.loads(line))
        _ = replies.write(json.dumps(_run(request["arguments"], request["environment"])) + "\n")
        replies.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
