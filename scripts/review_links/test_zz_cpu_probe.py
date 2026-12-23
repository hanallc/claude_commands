"""Run this module in scripts/review_links on the tip plus this test alone."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest

BASE = "f0ca034394a9a4db4d91e212c29246d54f0e4e3d"
TIP = "abe02f537bbf074c4b60ee260edbe842064f96aa"
SOURCE = Path(__file__).resolve().parents[2]


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(SOURCE), *args])


def available(commit: str) -> bool:
    return subprocess.run(["git", "-C", str(SOURCE), "cat-file", "-e", commit + "^{commit}"],
                          stderr=subprocess.DEVNULL).returncode == 0


def unpack(commit: str, folder: Path) -> None:
    folder.mkdir()
    with tempfile.TemporaryFile() as archive:
        _ = subprocess.run(["git", "-C", str(SOURCE), "archive", commit], stdout=archive, check=True)
        _ = archive.seek(0)
        _ = subprocess.run(["tar", "-xf", "-", "-C", str(folder)], stdin=archive, check=True)


def trees(root: Path) -> tuple[Path, Path]:
    before, after = root / "main", root / "tip"
    tip = TIP if available(TIP) else "HEAD"
    # A shallow checkout can contain the tip plus this test as its only new file.
    rows = git("ls-tree", "-r", tip).splitlines(keepends=True)
    tracked = b"".join(row for row in rows if not row.endswith(b"\tscripts/review_links/test_zz_cpu_probe.py\n"))
    if hashlib.sha256(tracked).hexdigest() != TIP_FILES:
        raise RuntimeError("Use the exact tip plus this test, or supply the tip commit.")
    unpack(tip, after)
    if available(BASE):
        unpack(BASE, before)
    else:
        # Apply the exact reverse diff in an unpacked folder without a repository.
        unpack(tip, before)
        _ = subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", "-"],
                           input=REVERSE_DIFF, cwd=before, check=True)
    return before, after


class CpuProbeTests(unittest.TestCase):
    def test_server_cpu(self) -> None:
        # The gate runs a failed module again. The second run reports the saved result at once.
        saved = Path("/dev/shm/l1104-cpu-probe.txt")
        if saved.exists():
            result = saved.read_text()
            saved.unlink()
            self.fail(result)
        with tempfile.TemporaryDirectory(prefix="cpu-test-") as scratch:
            root = Path(scratch)
            before, after = trees(root)
            probe = root / "probe.txt"
            _ = probe.write_text(PROBE)
            with subprocess.Popen([str(after / "scripts/lib/py"), str(probe), "--items", "2000",
                                   "--seconds", "150", str(before), str(after)],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                  start_new_session=True, cwd=root) as run:
                try:
                    output, _ = run.communicate(timeout=1140)
                except subprocess.TimeoutExpired:
                    os.killpg(run.pid, signal.SIGKILL)
                    output, _ = run.communicate()
                    output = "timeout\n" + output
                result = f"PROBE RESULT exit {run.returncode}\n{output}"
                _ = saved.write_text(result)
                self.fail(result)


TIP_FILES = "c6815c98155d2c3c6b437968e386b516fa3a00890700f8646150b5559d3e7ef4"
PROBE = r'''"""Measure server CPU for the same traffic and store changes in two source trees."""
import argparse
import json
import logging
import multiprocessing
import os
import random
import re
import resource
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from statistics import mean
from unittest.mock import patch

PARTS = ("idle", "accounts", "review")
REVISIONS = ("f0ca034394", "abe02f537b")
REPORT = re.compile(r"^(Review build|Studio render) (\d+).*?CPU ([\d.]+) s")


def seed_store(stack, tree, count):
    from scripts.production import change_routing, investigation, list_records, record_store, staff, the_list
    from scripts.review_links import review_links_test_support as support
    from scripts.lint.memory_test_support import write_config_fixture

    fixture = support.ReviewLinksServerFixture()
    stack.callback(fixture.doCleanups)
    case = fixture.review_fixture(changes=3)
    private = case.fixture.temporary
    config = private / "config"
    support.write_server_config(config)
    keeper = next(row.id for row in staff.snapshot().rows if row.name == "morty")
    write_config_fixture(config / "console.conf", f"page.list.owner={keeper}\n")
    stack.enter_context(patch.object(record_store, "configured_review_vaults", return_value=(private / "vault",)))
    change_routing.set_unrouted_alert_policy(change_routing.UnroutedAlertPolicy.LOG_ONLY)
    os.environ.update(CHANGE_REVIEW_DIR=str(private), MODELS_CONFIG_FILE=str(config / "models.conf"))
    for name in ("disks", "user_zone", "list_stop", "issue_score", "session_retries"):
        if (tree / "config" / (name + ".conf")).exists():
            write_config_fixture(config / (name + ".conf"))
    # Keep the fixture paths. Use the committed cache and server timings.
    live = (tree / "config/review_links.conf").read_text().splitlines()
    settings = {line.split("=", 1)[0]: line for line in live if "=" in line and not line.startswith("#")
                and (line.startswith("studio_cache_") or line.split("=", 1)[0].endswith(("_seconds", "_minutes")))}
    path = config / "review_links.conf"
    path.write_text("".join(settings.get(line.split("=", 1)[0], line) + "\n" for line in path.read_text().splitlines()))
    rng = random.Random(1104)
    topics = ("build times", "account changes", "the release log", "review cards", "the alert list")
    def title(n):
        return f"Check {rng.choice(topics)} on the dashboard for project {n}"
    item = the_list.add(keeper, title(1), owner=case.fixture.unit.id, source="nate", number=1, changes={
        "state": list_records.ItemState.WORKING,
        "latest_status": "The desktop check passed. The phone layout still needs a check with a long project name.",
        "next_step": "Compare the last two reports and confirm that the totals agree.",
        "done_when": "The same project and date appear on both screens after a refresh.",
        "evidence": "See the recorded comparison at https://example.invalid/reports/desktop."})
    store = list_records.item_store(keeper)
    with store.locked():
        for n in range(2, count + 1):
            row = replace(item, number=n, title=title(n))
            text = the_list._item_record(row)
            store.write(row.id, text.fields, text.body, new_record=True)
    the_list.refresh_list_projections()
    questions = []
    for n in range(count // 2 - 3):
        if n % 2:
            investigation.write_record(case.fixture.unit.id, f"Why did check {n} stop?",
                "Compare the last successful release with the failing run. Check the build log for a missing report.",
                waiting_why="The owner must identify the cause before the next release.")
        else:
            questions.append(case.question(f"Which layout should project {n} use?"))
    return case, keeper, questions


def change(case, keeper, questions, part, index):
    from scripts.production import the_list, staff, update_registration as registration
    from scripts.review_links import review_events
    series, action = divmod(index, 3)
    if action == 0:
        the_list.update(keeper, f"L{series+1}", {"latest_status":
            f"Comparison {part+1}.{series+1} passed. The owner can inspect the new report."}, source="morty")
    elif action == 1:
        case.question(f"Should the report show the totals for group {part+1}.{series+1}?")
    else:
        identities = registration.QuestionStaff.for_record(staff.snapshot())
        folder = registration.question_folder(case.fixture.production, identities)
        path = folder.path / questions[part + 3 * series].split("/")[-1]
        record = registration.read_question_record(path, case.fixture.showrunner_id)
        event = registration.question_review_event(record.item, datetime.now(timezone.utc), "nate",
                                                   "answer: Use the wide layout for the comparison.")
        fields = dict(record.item, closed_by="nate", review_log=review_events.encode((event,)))
        registration.write_question_record(replace(record, item=fields, status="closed"))


def server_process(root, channel):
    from scripts.review_links import serve
    from scripts.lib import conf
    reports = [[], []]
    ready = threading.Event()
    errors = []

    def fail(message):
        errors.append(message)
        ready.set()

    class Faults(logging.Handler):
        def emit(self, record):
            fail(record.getMessage())

    def report(line):
        match = REPORT.match(line)
        if match:
            reports[int(match[1] == "Studio render")].append(float(match[3]))
            if all(reports):
                ready.set()

    def snapshot():
        usage = resource.getrusage(resource.RUSAGE_SELF)
        return time.monotonic(), usage.ru_utime, usage.ru_stime, [list(rows) for rows in reports]

    def check():
        if errors:
            raise RuntimeError("; ".join(errors))

    try:
        sys.setswitchinterval(conf.read("review_links").number("thread_switch_seconds"))
        threading.excepthook = lambda exc: fail(f"{exc.thread.name}: {exc.exc_value}")
        for name in ("review_page", "studio_cache"):
            logging.getLogger("scripts.review_links." + name).addHandler(Faults(logging.WARNING))
        serve.journal_line = report
        with serve.ReviewLinksServer(("127.0.0.1", 0), root, initialize_review=True) as server:
            server.verified_tailscale_address = "127.0.0.1"
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                if not ready.wait(80):
                    raise RuntimeError(f"Missing startup reports: {reports}")
                check()
                for thread in server._startup_workers:
                    thread.join(30)
                    if thread.is_alive():
                        raise RuntimeError(f"Startup did not finish: {thread.name}")
                # Exclude startup and allow the file monitors to register the store.
                threading.Event().wait(3)
                check()
                channel.send(("ready", server.server_port, snapshot()))
                while (command := channel.recv()) != "stop":
                    check()
                    channel.send(("sample", snapshot()))
            finally:
                server.shutdown()
                worker.join()
        check()
    except BaseException:
        channel.send(("error", traceback.format_exc()))
        raise
    finally:
        channel.close()


def request(port, path, body=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=30)) as client:
        client.request("GET" if body is None else "POST", path, body,
                       {"Content-Type": "application/x-www-form-urlencoded"})
        reply = client.getresponse()
        data = reply.read()
        if reply.status != 200:
            raise RuntimeError(f"{path} gave HTTP {reply.status}: {data[:400]!r}")


def receive(pipe):
    message = pipe.recv()
    if message[0] == "error":
        raise RuntimeError(message[1])
    return message


def measure(args, tree):
    sys.path.insert(0, str(tree))
    from scripts.review_links import review_page
    if not Path(review_page.__file__).resolve().is_relative_to(tree):
        raise RuntimeError("Python imported another checkout")
    with ExitStack() as stack:
        case, keeper, questions = seed_store(stack, tree, args.items)
        context = multiprocessing.get_context("fork")
        parent, child = context.Pipe()
        process = context.Process(target=server_process, args=(case.root, child))
        process.start()
        child.close()
        try:
            _, port, initial = receive(parent)
            samples = []
            for phase, name in enumerate(PARTS):
                timeline = [(3 + 25*i, i) for i in range(int(args.seconds/25)+1) if 3 + 25*i < args.seconds]
                if phase:
                    timeline.extend((t, -1) for t in range(0, args.seconds, 15))
                parent.send("sample")
                _, before = receive(parent)
                for offset, index in sorted(timeline):
                    threading.Event().wait(max(0, before[0] + offset - time.monotonic()))
                    if index >= 0:
                        change(case, keeper, questions, phase, index)
                    else:
                        if phase == 2 and offset == 0:
                            request(port, review_page.PAGE_PATH)
                        request(port, "/console/news", "open=" + name)
                        request(port, "/console/for-you.json?view=console")
                        if phase == 2:
                            request(port, review_page.PAGE_PATH + "?version=1")
                threading.Event().wait(max(0, before[0] + args.seconds - time.monotonic()))
                parent.send("sample")
                _, after = receive(parent)
                wall, user, system = [after[i] - before[i] for i in range(3)]
                counts = [rows[len(old):] for rows, old in zip(after[3], before[3])]
                cpu = user + system
                samples.append((cpu / wall, counts))
                metrics = " ".join(f"{kind}={len(rows)} mean_CPU_s=" + (f"{mean(rows):.3f}" if rows else "n/a")
                                   for kind, rows in zip(("Review", "Studio"), counts))
                print(f"{args.revision} {name} CPU_s={cpu:.3f} user={user:.3f} system={system:.3f} wall_s={wall:.3f} {metrics}", flush=True)
            return samples, initial[3]
        finally:
            try:
                parent.send("stop")
            except (BrokenPipeError, OSError):
                pass
            parent.close()
            process.join(30)
            if process.is_alive():
                process.kill()
                process.join()
            if process.exitcode and sys.exc_info()[0] is None:
                raise RuntimeError(f"Server failed with exit {process.exitcode}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", type=int, required=True)
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--revision")
    parser.add_argument("--result", type=Path)
    parser.add_argument("trees", type=Path, nargs="+")
    args = parser.parse_args()
    if args.revision:
        args.result.write_text(json.dumps(measure(args, args.trees[0].resolve())))
        return
    if len(args.trees) != 2 or args.items < 12 or args.seconds < 4:
        parser.error("Supply two trees, at least 12 items and at least 4 seconds")
    results = []
    for revision, source in zip(REVISIONS, args.trees):
        tree = source.resolve()
        with tempfile.TemporaryDirectory(prefix="cpu-pair-") as folder:
            result = Path(folder) / "report.json"
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", HOME=folder, XDG_CACHE_HOME=folder,
                       XDG_CONFIG_HOME=folder, CLAUDE_PYTHON=sys.executable, PYTHONPATH=str(tree))
            subprocess.run([tree / "scripts/lib/py", Path(__file__).resolve(), "--items", str(args.items),
                            "--seconds", str(args.seconds), "--revision", revision, "--result", result, tree],
                           cwd=tree, env=env, check=True)
            results.append(json.loads(result.read_text()))
    (main_rows, _), (tip_rows, startup) = results
    print("One core (%)       main       tip   tip-main (points)")
    for name, (a, _), (b, _) in zip(PARTS, main_rows, tip_rows):
        print(f"{name:12} {100*a:10.3f} {100*b:9.3f} {100*(b-a):+12.3f}")
    costs = [mean([v for _, rows in tip_rows for v in rows[i]] or startup[i]) for i in range(2)]
    idle = tip_rows[0][0] * 3600
    hour = idle + 4 * sum(costs)
    print(f"Calculated tip idle hour: {idle:.3f} + 4 x ({costs[0]:.3f} Review + {costs[1]:.3f} Studio) = {hour:.3f} CPU s ({hour/36:.3f}% of one core).")
    print("Costs use the mean reported CPU per build. A worker with no measured builds uses its startup cost.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
'''
REVERSE_DIFF = b'diff --git a/config/review_links.conf b/config/review_links.conf\nindex 38b14d32b1ad79fc67a71e0a61a0d95007230ee9..e1b9da37098b5962356dc80bb3f1825f279545da 100644\n--- a/config/review_links.conf\n+++ b/config/review_links.conf\n@@ -57,7 +57,6 @@ studio_cache_warm_seconds=3600\n page_reader_minutes=5\n \n # With no reader, allow one background build per worker in this many minutes.\n-# The index repairs check each file at this interval. Between these checks, only a changed folder starts a repair.\n # range: 1..1440\n page_idle_build_minutes=15\n \ndiff --git a/docs/as-built/for-you.md b/docs/as-built/for-you.md\nindex 43594c45f3f6f438e0ea7db30d578bf779884673..28a82b43eaee4b44e6c4681cc7c706740baf4fc9 100644\n--- a/docs/as-built/for-you.md\n+++ b/docs/as-built/for-you.md\n@@ -123,7 +123,6 @@ A missing marker or a pending repair makes the refusal count partial.\n Background repair retries pending work and checks for restored records and stale or missing entries.\n \n A pending answer restored while the server runs appears after the next background repair pass.\n-A file change in the Review store starts this pass at the next five-second check.\n \n ### Unreadable refusal questions\n \ndiff --git a/docs/as-built/review-links.md b/docs/as-built/review-links.md\nindex 6cd2296bc71ffd5e81192d8bf617ac80f9bf2ade..0eba72a819013922eafdd43bd29e76392f5a785e 100644\n--- a/docs/as-built/review-links.md\n+++ b/docs/as-built/review-links.md\n@@ -1465,15 +1465,6 @@ Without a change or failure, the worker keeps the current result.\n Startup builds, explicit invalidations and builds that a read needs start at once.\n Both workers check the configuration stamp before they reuse the settings.\n \n-Three background repairs keep the List index, the refusal answer index and the Mockups answer files correct.\n-The server checks for work every five seconds. A repair runs at once in these cases:\n-\n-- A folder that the repair reads changed after its last run started.\n-- The last run left work, such as an unreadable record or an answer that waits for its next delivery attempt.\n-- `page_idle_build_minutes` passed after the last complete run.\n-\n-A new, replaced or removed file changes its folder. A file changed in place does not, so the full check after `page_idle_build_minutes` finds it.\n-\n With a reader, a source event wakes the worker to check stamps. A queue overflow signals both workers.\n The reader watches each symbolic link on a source path, including paths to missing targets.\n The workers use `source_link_scan_entries` in `review_links.conf` to limit a shared scan for symbolic links.\ndiff --git a/scripts/message/test_send_batches.py b/scripts/message/test_send_batches.py\nindex 3f96a4a5edd14952942d1668445c7974e20180eb..94773781378bc7b8e7cba1fb8c8b9f24d12a0c12 100644\n--- a/scripts/message/test_send_batches.py\n+++ b/scripts/message/test_send_batches.py\n@@ -1177,8 +1177,8 @@ class SendTests(SendFixture):\n             _ = hold.continuation_notice()\n             _ = self.paused_message("impl", "Late report.")\n             send.record_once(hold.continuation_key)\n-            self.outcome: send.Result = (send.UncertainRelayDelivery("failed", "fixture lost the reply") if delayed\n-                                         else send.Result("failed", "fixture could not deliver"))\n+            self.outcome = (send.UncertainRelayDelivery("failed", "fixture lost the reply") if delayed\n+                            else send.Result("failed", "fixture could not deliver"))\n             self.assertEqual(send.send(resume).outcome, "pending")\n             previous = self.followup_file().read_text()\n             self.assertEqual(previous.count("Late report."), 1)\ndiff --git a/scripts/production/the_list.py b/scripts/production/the_list.py\nindex bb4c5f4ea260843da32149788eaba465219b9bff..9ad758b22da27a8e85d8c4b86042ede4024edc55 100644\n--- a/scripts/production/the_list.py\n+++ b/scripts/production/the_list.py\n@@ -1697,19 +1697,6 @@ def list_link_version(folder: Path) -> ListLinkVersion:\n             _projection_allowance_stamp(), user_zone().key)\n \n \n-@record_store.shared_record_folders()\n-def list_index_version() -> tuple[ListLinkVersion, ...]:\n-    """Stamp the List root, each List folder and each index folder."""\n-    allowance, zone = _projection_allowance_stamp(), user_zone().key\n-\n-    def stamps(keeper: staff.StaffId) -> list[ListLinkVersion]:\n-        path = list_folder_identity(keeper)\n-        return [(record_store.file_stamp(path), record_store.file_stamp(_projection_folder(path)), allowance, zone)]\n-\n-    root = record_store.file_stamp(record_store.list_root())\n-    return (root, record_store.MISSING_STAMP, allowance, zone), *_display_list_folders(stamps)\n-\n-\n @dataclass(frozen=True)\n class ListProjectionScan:\n     rows: tuple[ListProjection, ...]\ndiff --git a/scripts/review_links/image_store.py b/scripts/review_links/image_store.py\nindex 1aebe8b028ab5a5207cdf7f3e034c44b6456a995..dfd316be47bbdb07ef0e2767f9431a45b4092833 100644\n--- a/scripts/review_links/image_store.py\n+++ b/scripts/review_links/image_store.py\n@@ -719,7 +719,6 @@ class AnswerInspection:\n class AnswerRetryScan:\n     saved_ids: frozenset[str]\n     retry_keys: dict[str, tuple[str, ...]]\n-    complete: bool\n \n \n @lru_cache(maxsize=2048)\n@@ -739,13 +738,11 @@ class AnswerMaintenance:\n         for identity in self.inspected.keys() - identities:\n             del self.inspected[identity]\n         retry_keys: dict[str, tuple[str, ...]] = {}\n-        complete = True\n         for identity in sorted(identities):\n             if stopping():\n-                complete = False\n                 break\n             try:\n-                complete = self._inspect(directory, identity) and complete\n+                self._inspect(directory, identity)\n                 inspection = self.inspected[identity]\n                 if isinstance(inspection.retry_keys, tuple):\n                     retry_keys[identity] = inspection.retry_keys\n@@ -753,11 +750,9 @@ class AnswerMaintenance:\n                 continue\n             except (OSError, ValueError, RecursionError) as error:\n                 print(f"review-links Mockups answer for {identity}: {error}", file=sys.stderr)\n-                complete = False\n-        return AnswerRetryScan(identities, retry_keys, complete)\n+        return AnswerRetryScan(identities, retry_keys)\n \n-    def _inspect(self, directory: Path, identity: str) -> bool:\n-        """Return False when the page files still need a repair."""\n+    def _inspect(self, directory: Path, identity: str) -> None:\n         source = _answers_path(directory, identity)\n         revision = _answer_file_revision(source)\n         previous = self.inspected.get(identity)\n@@ -765,12 +760,12 @@ class AnswerMaintenance:\n             del self.inspected[identity]\n             previous = None\n         if previous is not None and previous.retry_keys is InvalidAnswerRevision.INVALID:\n-            return True\n+            return\n \n         repair_index = not _feedback_index_valid(directory, identity)\n         repair_replacement = not _replacement_data_valid(directory, identity, revision)\n         if previous is not None and not repair_index and not repair_replacement:\n-            return True\n+            return\n         try:\n             saved = read_answers(directory, identity)\n         except (ValueError, RecursionError) as error:\n@@ -787,8 +782,6 @@ class AnswerMaintenance:\n                 self._repair(directory, saved, revision, repair_index, repair_replacement)\n             except (OSError, ValueError, RecursionError) as error:\n                 print(f"review-links Mockups index for {identity}: {error}", file=sys.stderr)\n-                return False\n-        return True\n \n     @staticmethod\n     def _repair(directory: Path, saved: ImageAnswers, revision: AnswerFileRevision,\ndiff --git a/scripts/review_links/images.py b/scripts/review_links/images.py\nindex 364e95ed0c429883e5ad0e3be9f86e2bfd12e495..b25cfb0beb11925e7d19a0919c8e3c1cb2d71b86 100644\n--- a/scripts/review_links/images.py\n+++ b/scripts/review_links/images.py\n@@ -1747,17 +1747,15 @@ class FeedbackRetry:\n \n def recover_answers(root: Path, retries: dict[tuple[str, str], FeedbackRetry],\n                     maintenance: image_store.AnswerMaintenance | None = None, *,\n-                    stopping: Callable[[], bool] = lambda: False) -> bool:\n-    """Send saved feedback through the same delivery path as a form. Return False while work is left."""\n+                    stopping: Callable[[], bool] = lambda: False) -> None:\n+    """Send saved feedback through the same delivery path as a form."""\n     directory = images_root(root)\n-    if stopping():\n-        return False\n-    if not directory.is_dir():\n-        return True\n+    if stopping() or not directory.is_dir():\n+        return\n     scan = (maintenance if maintenance is not None else image_store.AnswerMaintenance()).refresh(\n         directory, stopping=stopping)\n     if stopping():\n-        return False\n+        return\n     attempts = {(identity, key) for identity, keys in scan.retry_keys.items() for key in keys}\n     alerts = {(path.name, "alert"): path for path in directory.glob(".review-link-image-receipt-*.alert")}\n     attempts.update(alerts)\n@@ -1766,7 +1764,7 @@ def recover_answers(root: Path, retries: dict[tuple[str, str], FeedbackRetry],\n             del retries[address]\n     for identity, key in sorted(attempts):\n         if stopping():\n-            return False\n+            return\n         address = (identity, key)\n         previous = retries.get(address)\n         if previous is not None and monotonic() < previous.due:\n@@ -1787,7 +1785,6 @@ def recover_answers(root: Path, retries: dict[tuple[str, str], FeedbackRetry],\n         delay = (MOCKUPS_RECOVERY_INITIAL_SECONDS if previous is None\n                  else min(MOCKUPS_RECOVERY_MAX_SECONDS, previous.delay * 2))\n         retries[address] = FeedbackRetry(monotonic() + delay, delay)\n-    return scan.complete and not retries\n \n \n # The group index is as wide as its cells need above 900px, so no name or time wraps.\ndiff --git a/scripts/review_links/refusal_answer_index.py b/scripts/review_links/refusal_answer_index.py\nindex 9e3abd1081296918dd06c3b98286219195fb5aa7..82fedd0f7585d5a03ebef55915baf8abc26d8f8c 100644\n--- a/scripts/review_links/refusal_answer_index.py\n+++ b/scripts/review_links/refusal_answer_index.py\n@@ -13,7 +13,7 @@ from pathlib import Path\n from typing import cast\n \n from scripts.lib import atomic_file, file_lock\n-from scripts.production import change_review, change_routing, delivery_state, issues, record_store\n+from scripts.production import change_review, change_routing, delivery_state, issues\n \n FOLDER = ".refusal-answer-deliveries"\n REPAIRS = ".refusal-answer-index-repairs"\n@@ -271,20 +271,14 @@ class RefusalAnswerIndexMaintenance:\n         if discovered and repaired and not stopping() and not scanned.is_file():\n             _ = atomic_file.create_text_atomic(scanned, "")\n \n-    def folder_stamps(self) -> tuple[record_store.FileStamp, ...]:\n-        """Stamp the folders of the deliveries, the repair receipts and the index."""\n-        return tuple(record_store.file_stamp(folder) for folder in (self.root, self.root / REPAIRS, self.root / FOLDER))\n-\n-    def maintain(self, *, stopping: Callable[[], bool] = lambda: False) -> bool:\n-        """Read only new, changed, or damaged records. Return False while work is left."""\n+    def maintain(self, *, stopping: Callable[[], bool] = lambda: False) -> None:\n+        """Compare file metadata and read only new, changed, or damaged records."""\n         try:\n             if not stopping():\n                 self._retry_writes(stopping)\n                 self._refresh("discovery", stopping)\n-            return not stopping() and complete(self.root, [])\n         except OSError as error:\n             print(f"review-links refusal answer index maintenance: {error}", file=sys.stderr)\n-            return False\n \n \n def complete(root: Path, sources: list[Path]) -> bool:\ndiff --git a/scripts/review_links/repair_check.py b/scripts/review_links/repair_check.py\ndeleted file mode 100644\nindex 16dbd1568f610a511b0a6d5915281230d22bafb0..0000000000000000000000000000000000000000\n--- a/scripts/review_links/repair_check.py\n+++ /dev/null\n@@ -1,41 +0,0 @@\n-"""Decide when a background index repair must run."""\n-\n-from __future__ import annotations\n-\n-import math\n-import time\n-from collections.abc import Callable\n-from dataclasses import dataclass, field\n-\n-from scripts.review_links import studio_cache\n-\n-\n-@dataclass\n-class RepairCheck:\n-    """Skip a repair while its folders are unchanged. Run it again while work is left."""\n-\n-    read_stamps: Callable[[], object]\n-    _checked: object = field(default=None, init=False)\n-    _next_full_check: float = field(default=-math.inf, init=False)\n-\n-    def due(self) -> bool:\n-        """The full check finds a file that changed in place, because its folder stamp stays the same."""\n-        if self._checked is None or time.monotonic() >= self._next_full_check:\n-            return True\n-        return self._stamps() != self._checked\n-\n-    def run(self, repair: Callable[[], bool]) -> None:\n-        """Keep the stamps only when the repair reports no work left."""\n-        # A change during the repair differs from these stamps, so the next check runs again.\n-        before = self._stamps()\n-        self._checked = None\n-        if repair():\n-            self._next_full_check = time.monotonic() + studio_cache.idle_build_seconds()\n-            self._checked = before\n-\n-    def _stamps(self) -> object:\n-        """An unreadable folder or setting gives no stamp, so its repair stays due and reports the error."""\n-        try:\n-            return self.read_stamps()\n-        except (OSError, ValueError):\n-            return None\ndiff --git a/scripts/review_links/review_links_test_support.py b/scripts/review_links/review_links_test_support.py\nindex 8fe7683af18f7df98a858e5e9e2f56df15084091..5e8129fa9ef8e7baf58a50c7964ee3c8b7a14e3d 100644\n--- a/scripts/review_links/review_links_test_support.py\n+++ b/scripts/review_links/review_links_test_support.py\n@@ -2346,12 +2346,12 @@ await until(()=>page()?.readyState===\'complete\' && page().querySelector(\'[data-s\n                 check_routes(b"Sending answer.", 1, expect_partial=True)\n                 with (patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as repair,\n                       redirect_stderr(StringIO()) as log):\n-                    self.assertFalse(index.maintain())\n+                    index.maintain()\n                 self.assertEqual([call.args[0] for call in repair.call_args_list], [damaged, unreadable])\n                 self.assertIn("recursion", log.getvalue().lower())\n                 check_routes(b"Sending answer.", 1, expect_partial=True)\n                 _ = damaged.write_text("{}")\n-                _ = index.maintain()\n+                index.maintain()\n             check_routes(b"Sending answer.", 1)\n             error = "The owner is offline. " + \'\xc3\xa9"\\\\\' * 50_000 + "End of the error."\n             with status.locked():\n@@ -2377,14 +2377,14 @@ await until(()=>page()?.readyState===\'complete\' && page().querySelector(\'[data-s\n             good_closeout = closeout.read_bytes()\n             _ = closeout.write_text(json.dumps({"failed_delivery": {"attempt": attempt, "last_error": "Bad record."}}))\n             with redirect_stderr(StringIO()) as log:\n-                self.assertFalse(index.maintain())\n+                index.maintain()\n             self.assertIn("Invalid delivery field review_list", log.getvalue())\n             check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)\n             with patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as read_stale:\n                 self.assertEqual(self.request(detail_route).status, 404)\n             read_stale.assert_not_called()\n             _ = closeout.write_bytes(good_closeout)\n-            _ = index.maintain()\n+            index.maintain()\n             check_routes(failed_notice, 1)\n \n             # Restore a completed delivery at the same path, with its original modification time.\n@@ -2395,27 +2395,27 @@ await until(()=>page()?.readyState===\'complete\' && page().querySelector(\'[data-s\n             os.utime(restored, ns=(original.st_atime_ns, original.st_mtime_ns))\n             _ = restored.replace(canonical)\n             check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)\n-            _ = index.maintain()\n+            index.maintain()\n             check_routes(b\'data-count="0"\', 0)\n \n             # Restore the pending record after maintenance removes the index entry.\n             _ = restored.write_bytes(pending_delivery)\n             os.utime(restored, ns=(original.st_atime_ns, original.st_mtime_ns))\n             _ = restored.replace(canonical)\n-            _ = index.maintain()\n+            index.maintain()\n             check_routes(failed_notice, 1)\n             with patch.object(delivery_state, "read_fields", wraps=delivery_state.read_fields) as unchanged:\n-                _ = index.maintain()\n+                index.maintain()\n             unchanged.assert_not_called()\n \n             entry, = refusal_answer_index.entries(case.root, question.path, [])\n             entry.unlink()\n             with status.locked(), ThreadPoolExecutor(1) as worker, redirect_stderr(StringIO()) as log:\n-                self.assertFalse(worker.submit(index.maintain).result(TEST_HANG_GUARD_SECS))\n+                worker.submit(index.maintain).result(TEST_HANG_GUARD_SECS)\n                 self.assertFalse(entry.exists())\n             self.assertIn("A delivery write is in progress.", log.getvalue())\n             check_routes(for_you_page.PARTIAL_READ.encode(), 0, expect_partial=True)\n-            _ = index.maintain()\n+            index.maintain()\n             self.assertTrue(entry.is_file())\n             check_routes(failed_notice, 1, measure_index=True)\n \ndiff --git a/scripts/review_links/serve.py b/scripts/review_links/serve.py\nindex ada3c091a0542aff8b7b57e915c7ac5c49d324b6..8760f662e6f373d8c3d235a901c00529e559d37c 100644\n--- a/scripts/review_links/serve.py\n+++ b/scripts/review_links/serve.py\n@@ -69,7 +69,6 @@ from scripts.review_links import accounts_ready\n from scripts.review_links.accounts_ready import ModuleStampUnavailable, ReadyProgram\n from scripts.review_links import accounts_page, alerts_page, branch_page, change_page, change_browser, console, for_you, image_store, images, list_page, review_items, review_page\n from scripts.review_links import console_tune, full_cleanup, go_ledger, new_item, new_item_dialog, page_frame, pasted_image, placement_disk, question_record, reply_tokens, review_actions, review_link, review_save_bug, review_submissions, send_hold, settings_page, studio_cache, studio_page, unapplied_saves, workflow_page\n-from scripts.review_links.repair_check import RepairCheck\n from scripts.review_links.review_link import private_name, tailscale_ip as tailscale_ip\n from scripts.review_links import for_you_page, moved_saves, old_addresses, org_chart, pause_actions, record_table, refusal_answer_index, settings_zone\n from scripts.review_links.sequence_unlinks import HeldSequenceUnlink, SequenceUnlinkTarget\n@@ -7528,8 +7527,7 @@ class ReviewLinksServer(ThreadingHTTPServer):\n \n         self.receipt_reader: ReceiptReader = ReceiptReader()\n         self._list_projection_lock: threading.Lock = threading.Lock()\n-        self.list_projection_repair: threading.Thread | None = None\n-        self._list_projection_check: RepairCheck = RepairCheck(the_list.list_index_version)\n+        self._list_projection_thread: threading.Thread | None = None\n         self._stopping: threading.Event = threading.Event()\n         self._shutdown_timeout: float = settings.whole("page_request_timeout_seconds")\n         self._startup_workers: list[threading.Thread] = []\n@@ -7543,7 +7541,6 @@ class ReviewLinksServer(ThreadingHTTPServer):\n         self.delivery_status: change_page.DeliveryStatus = change_page.DeliveryStatus(self.root)\n         self.refusal_index: refusal_answer_index.RefusalAnswerIndexMaintenance = (\n             refusal_answer_index.RefusalAnswerIndexMaintenance(self.root))\n-        self.refusal_index_check: RepairCheck = RepairCheck(self.refusal_index.folder_stamps)\n         self._item_deliveries: dict[str, threading.Event] = {}\n         self._repair_deliveries: dict[list_page.RepairFeedbackDelivery, Future[change_page.DeliveryOutcome]] = {}\n         self._saved_repairs: dict[str, dict[str, object]] = {}\n@@ -7612,8 +7609,6 @@ class ReviewLinksServer(ThreadingHTTPServer):\n         self.image_answer_recovery: threading.Thread | None = None\n         self.image_answer_retries: dict[tuple[str, str], images.FeedbackRetry] = {}\n         self.image_answer_maintenance: image_store.AnswerMaintenance = image_store.AnswerMaintenance()\n-        self.image_answer_check: RepairCheck = RepairCheck(\n-            partial(record_store.file_stamp, images.images_root(self.root)))\n         self.verdict_recovery: threading.Thread | None = None\n         self.alert_recovery: threading.Thread | None = None\n         self.next_fault_retry: float = 0.0\n@@ -7651,7 +7646,7 @@ class ReviewLinksServer(ThreadingHTTPServer):\n             if mode is ServerMode.LIST_FIXTURE:\n                 with list_admission.operation(wait=False) as entered:\n                     if entered is list_admission.Admission.ADMITTED:\n-                        _ = self.publish_list_projections()\n+                        self.publish_list_projections()\n             try:\n                 _ = self.image_answer_maintenance.refresh(images.images_root(self.root))\n             except (OSError, ValueError) as error:\n@@ -8308,7 +8303,7 @@ class ReviewLinksServer(ThreadingHTTPServer):\n         with self._capture_workers_lock:\n             captures = tuple(self._capture_workers)\n         # Delivery recovery also writes receipts and closeout files.\n-        for worker in (self.refusal_index_recovery, self.list_projection_repair, *self._startup_workers,\n+        for worker in (self.refusal_index_recovery, self._list_projection_thread, *self._startup_workers,\n                        self.image_answer_recovery, self.studio_review_recovery, self.alert_recovery, self.verdict_recovery,\n                        self.question_resend, self.list_words_resend, self.review_words_recovery, *captures):\n             if worker is not None:\n@@ -8370,35 +8365,32 @@ class ReviewLinksServer(ThreadingHTTPServer):\n         except OSError as error:\n             print(f"review-links Review receipt expiry: {error}", file=sys.stderr)\n \n-    def publish_list_projections(self) -> bool:\n-        """Repair the index and publish draft keys only after a complete read. Return True for a complete read."""\n+    def publish_list_projections(self) -> None:\n+        """Repair the index and publish draft keys only after a complete read."""\n         scan = the_list.refresh_list_projections(stopping=self._stopping.is_set)\n         if self._stopping.is_set():\n-            return False\n+            return\n         ready = not scan.unindexed and not scan.unreadable\n         if ready or not self.delivered_draft_keys.ready:\n             self.delivered_draft_keys = DeliveredDraftKeys(frozenset(row.summary.key for row in scan.rows), ready)\n-        return ready\n \n     def refresh_list_projections(self) -> None:\n-        """Start one background index repair when a List folder changed or work is left."""\n-        def rebuild() -> bool:\n+        """Start one background index repair."""\n+        def rebuild() -> None:\n             try:\n                 with self.list_operation(wait=True) as entered:\n                     if entered is list_admission.Admission.ADMITTED:\n                         with self.list_store_access(wait=True):\n-                            return self.publish_list_projections()\n+                            self.publish_list_projections()\n             except (OSError, ValueError, RecursionError) as error:\n                 print(f"review-links List projection repair: {error}", file=sys.stderr)\n-            return False\n \n         with self._list_projection_lock:\n-            previous = self.list_projection_repair\n-            if (previous is not None and previous.is_alive()) or not self._list_projection_check.due():\n+            previous = self._list_projection_thread\n+            if previous is not None and previous.is_alive():\n                 return\n-            self.list_projection_repair = threading.Thread(\n-                target=self._list_projection_check.run, args=(rebuild,), name="List projection repair", daemon=True)\n-            self.list_projection_repair.start()\n+            self._list_projection_thread = threading.Thread(target=rebuild, name="List projection repair", daemon=True)\n+            self._list_projection_thread.start()\n \n     def resend_list_words(self) -> None:\n         """Release List admission between items so a stop waits for at most one item."""\n@@ -8483,16 +8475,15 @@ class ReviewLinksServer(ThreadingHTTPServer):\n         if now >= self.next_code_check:\n             settings = conf.read("review_links")\n             self.next_code_check = now + settings.number("code_check_seconds")\n-            if ((self.refusal_index_recovery is None or not self.refusal_index_recovery.is_alive())\n-                    and self.refusal_index_check.due()):\n-                self.refusal_index_recovery = self.start_recovery_thread("Refusal answer index repair", partial(\n-                    self.refusal_index_check.run, partial(self.refusal_index.maintain, stopping=self._stopping.is_set)))\n-            if ((self.image_answer_recovery is None or not self.image_answer_recovery.is_alive())\n-                    and self.image_answer_check.due()):\n+            if self.refusal_index_recovery is None or not self.refusal_index_recovery.is_alive():\n+                self.refusal_index_recovery = threading.Thread(\n+                    target=self.refusal_index.maintain, kwargs={"stopping": self._stopping.is_set},\n+                    name="Refusal answer index repair", daemon=True)\n+                self.refusal_index_recovery.start()\n+            if self.image_answer_recovery is None or not self.image_answer_recovery.is_alive():\n                 self.image_answer_recovery = self.recovery_thread("Image answer recovery", partial(\n-                    self.image_answer_check.run, partial(\n-                        images.recover_answers, self.root, self.image_answer_retries, self.image_answer_maintenance,\n-                        stopping=self._stopping.is_set)))\n+                    images.recover_answers, self.root, self.image_answer_retries, self.image_answer_maintenance,\n+                    stopping=self._stopping.is_set))\n             stamps = loaded_module_stamps()\n             path = first_changed_module(stamps, self.module_stamps)\n             if path is not None:\ndiff --git a/scripts/review_links/studio_cache.py b/scripts/review_links/studio_cache.py\nindex b2034185bf7058fbe78d1a8d65c6089e8275914c..ba2ae94e4b76d5f3ae7cada8c3b04792e66d3057 100644\n--- a/scripts/review_links/studio_cache.py\n+++ b/scripts/review_links/studio_cache.py\n@@ -866,10 +866,6 @@ def warm_minutes() -> float:\n     return _watch_settings().number("studio_cache_warm_minutes")\n \n \n-def idle_build_seconds() -> float:\n-    return 60 * _watch_settings().number("page_idle_build_minutes")\n-\n-\n @dataclass\n class PageReader:\n     """Wake the worker on the first read after a quiet period."""\n@@ -900,7 +896,7 @@ class PageReader:\n         with self._lock:\n             if self.last_build == -math.inf or self.active():\n                 return 0\n-        return max(0, self.last_build + idle_build_seconds() - time.monotonic())\n+        return max(0, self.last_build + 60 * _watch_settings().number("page_idle_build_minutes") - time.monotonic())\n \n     def idle_cause(self) -> str:\n         minutes = _watch_settings().number("page_idle_build_minutes")\ndiff --git a/scripts/review_links/test_branch_page.py b/scripts/review_links/test_branch_page.py\nindex 2805ccf736b77eee49e6b11439b8e7d0fc0090db..619e393b7ff9a2d362f4bbec4b96c758a6291e63 100644\n--- a/scripts/review_links/test_branch_page.py\n+++ b/scripts/review_links/test_branch_page.py\n@@ -29,7 +29,7 @@ from scripts.lib.git_test_support import fixture_git_environment\n from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS\n from scripts.production import staff\n from scripts.production.staff_test_support import fixture_member\n-from scripts.review_links import accounts_ready, branch_page, change_page, page_frame, serve\n+from scripts.review_links import branch_page, change_page, page_frame, serve\n from scripts.review_links.server_test_support import started_review_server\n \n \n@@ -742,7 +742,7 @@ class BranchPageTests(unittest.TestCase):\n                         self.assertEqual(deletions.call_count, 1)\n                         stamps = dict(server.module_stamps)\n                         with patch.object(serve, "loaded_module_stamps",\n-                                          return_value={Path(serve.__file__): accounts_ready.ModuleStampUnavailable.UNREADABLE}):\n+                                          return_value={Path(serve.__file__): serve.ModuleStampUnavailable.UNREADABLE}):\n                             server.next_code_check = 0\n                             serve.ReviewLinksServer.service_actions(server)\n                         self.assertEqual(server.module_stamps, stamps)\ndiff --git a/scripts/review_links/test_images.py b/scripts/review_links/test_images.py\nindex d990a2cd49ac1faf2514d19c5dcfb93fe6be1003..1e626b39ea19930da03903a69871b3aa226a0b82 100644\n--- a/scripts/review_links/test_images.py\n+++ b/scripts/review_links/test_images.py\n@@ -5690,7 +5690,7 @@ async function pasteImage(id, png, scenario) {\n                                     (35, 5, 75), (75, 6, 155), (155, 7, 315),\n                                     (315, 8, 615), (614, 8, 615), (615, 9, 915)):\n                 clock.return_value = now\n-                self.assertFalse(images.recover_answers(self.root, retries, maintenance))\n+                images.recover_answers(self.root, retries, maintenance)\n                 self.assertEqual(send.call_count, calls)\n                 self.assertEqual(retries[address].due, due)\n         self.assertFalse(first_index.exists())\ndiff --git a/scripts/review_links/test_org_chart.py b/scripts/review_links/test_org_chart.py\nindex 9b746054c355eea3f6daff9be0d45ee5c369dca2..cd817f6e44750813f43d8f023e53c146d888edf0 100644\n--- a/scripts/review_links/test_org_chart.py\n+++ b/scripts/review_links/test_org_chart.py\n@@ -615,7 +615,7 @@ class OrgChartTests(ListPageFixture):\n                         self.assertNotIn(b"data-script-version", html)\n                 _ = damaged_path.write_text(saved_damaged)\n                 _ = empty_log_path.write_text(saved_log)\n-                _ = server.publish_list_projections()\n+                server.publish_list_projections()\n                 with patch.object(Path, "open", counted_open):\n                     html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)\n                     self.assertIn(b"data-script-version", html)\n@@ -640,7 +640,7 @@ class OrgChartTests(ListPageFixture):\n                     previous = seen.read_bytes()\n                     _ = request("/console/news", body="open=studio")\n                     self.assertEqual(seen.read_bytes(), previous)\n-                _ = server.publish_list_projections()\n+                server.publish_list_projections()\n                 with patch.object(Path, "open", counted_open):\n                     html = request(serve.LEGACY_DELIVERED_PATH, legacy_refresh=True)\n                     self.assertIn(b"data-script-version", html)\ndiff --git a/scripts/review_links/test_repair_check.py b/scripts/review_links/test_repair_check.py\ndeleted file mode 100644\nindex 55c3b2193ac5fb222ec7150b2deeed514c21395c..0000000000000000000000000000000000000000\n--- a/scripts/review_links/test_repair_check.py\n+++ /dev/null\n@@ -1,73 +0,0 @@\n-"""Test when a background index repair runs."""\n-\n-from __future__ import annotations\n-\n-import tempfile\n-import time\n-import unittest\n-from collections.abc import Callable\n-from functools import partial\n-from pathlib import Path\n-from typing import override\n-from unittest.mock import patch\n-\n-from scripts.production import record_store\n-from scripts.review_links import studio_cache\n-from scripts.review_links.repair_check import RepairCheck\n-\n-\n-class RepairCheckTests(unittest.TestCase):\n-    folder: Path = Path()\n-    check: RepairCheck = RepairCheck(tuple)\n-\n-    @override\n-    def setUp(self) -> None:\n-        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "records"\n-        self.folder.mkdir()\n-        self.check = RepairCheck(partial(record_store.file_stamp, self.folder))\n-\n-    def test_a_repair_is_due_at_the_start_and_after_a_folder_change(self) -> None:\n-        self.assertTrue(self.check.due())\n-        self.check.run(lambda: True)\n-        self.assertFalse(self.check.due())\n-        (self.folder / "answer").touch()\n-        self.assertTrue(self.check.due())\n-\n-    def test_a_change_during_a_repair_makes_the_next_repair_due(self) -> None:\n-        def repair() -> bool:\n-            (self.folder / "answer").touch()\n-            return True\n-\n-        self.check.run(repair)\n-        self.assertTrue(self.check.due())\n-        self.check.run(lambda: True)\n-        self.assertFalse(self.check.due())\n-\n-    def test_a_repair_with_work_left_or_an_error_stays_due(self) -> None:\n-        self.check.run(lambda: True)\n-        self.check.run(lambda: False)\n-        self.assertTrue(self.check.due())\n-        self.check.run(lambda: True)\n-        with self.assertRaises(RuntimeError):\n-            self.check.run(self.fail_with(RuntimeError("The repair stopped.")))\n-        self.assertTrue(self.check.due())\n-\n-    def test_an_unreadable_folder_keeps_its_repair_due(self) -> None:\n-        check = RepairCheck(self.fail_with(PermissionError(self.folder)))\n-        check.run(lambda: True)\n-        self.assertTrue(check.due())\n-\n-    def test_a_full_check_is_due_after_the_configured_interval(self) -> None:\n-        with patch.object(time, "monotonic", return_value=100.0) as clock:\n-            self.check.run(lambda: True)\n-            clock.return_value = 99.0 + studio_cache.idle_build_seconds()\n-            self.assertFalse(self.check.due())\n-            clock.return_value += 1\n-            self.assertTrue(self.check.due())\n-\n-    @staticmethod\n-    def fail_with(error: Exception) -> Callable[[], bool]:\n-        def fail() -> bool:\n-            raise error\n-\n-        return fail\ndiff --git a/scripts/review_links/test_serve.py b/scripts/review_links/test_serve.py\nindex a2965496e76004180ee2e03033a2e15ee766b8f1..72f21250ccb918a098478883f5c695c926a3f0af 100644\n--- a/scripts/review_links/test_serve.py\n+++ b/scripts/review_links/test_serve.py\n@@ -3716,8 +3716,9 @@ class ServerAddressHealthTests(unittest.TestCase):\n         close = serve.ReviewLinksServer.server_close\n \n         def hold_repair(index: refusal_answer_index.RefusalAnswerIndexMaintenance, *,\n-                        stopping: Callable[[], bool] = lambda: False) -> bool:\n-            return release.wait(TEST_HANG_GUARD_SECS) and maintain(index, stopping=stopping)\n+                        stopping: Callable[[], bool] = lambda: False) -> None:\n+            if release.wait(TEST_HANG_GUARD_SECS):\n+                maintain(index, stopping=stopping)\n \n         def close_with_pending_repair(server: serve.ReviewLinksServer) -> None:\n             worker = server.refusal_index_recovery\ndiff --git a/scripts/review_links/test_serve_actions.py b/scripts/review_links/test_serve_actions.py\nindex a8087c8f7bf889a83aee390dd9cd17ac776ba191..25d99f1ec6694bd7a1fee7f771be85af77f155cd 100644\n--- a/scripts/review_links/test_serve_actions.py\n+++ b/scripts/review_links/test_serve_actions.py\n@@ -3073,7 +3073,7 @@ const until=async(test,message)=>{\n             partial = cast(dict[str, object], json.loads(self.request("/console/for-you.json").body))\n             self.assertIs(partial.get("partial"), True)\n             folder.unlink()\n-            self.assertTrue(index.maintain())\n+            index.maintain()\n             self.assertIn(b"Sending answer.", self.request(for_you_page.PAGE_PATH).body)\n             self.assertEqual(json.loads(self.request("/console/for-you.json").body)["count"], 1)\n \n@@ -3688,11 +3688,11 @@ const until=async(test,message)=>{\n         original = path.read_bytes()\n         _ = path.write_bytes(b\'---\\n\\xff\\n\')\n         with patch.object(self.server, \'root\', case.root):\n-            self.assertFalse(self.server.publish_list_projections())\n+            self.server.publish_list_projections()\n             response = self.request(studio_page.PAGE_PATH)\n             updates = self.request(f\'{list_page.PAGE_PATH}?{list_page.COUNTS_AND_LINKS_QUERY}\')\n             _ = path.write_bytes(original)\n-            self.assertTrue(self.server.publish_list_projections())\n+            self.server.publish_list_projections()\n             repaired = self.request(studio_page.PAGE_PATH)\n         self.assertEqual(response.status, 200)\n         self.assertIn(open_item.title.encode(), response.body)\n@@ -3706,46 +3706,6 @@ const until=async(test,message)=>{\n         self.assertIn(damaged.title.encode(), repaired.body)\n         self.assertNotIn(b\'<p data-list-source-failure\', repaired.body)\n \n-    def test_index_repairs_run_again_only_after_a_change_of_their_files(self) -> None:\n-        keeper = self.configure_list_keeper()\n-        server = self.server\n-        directory = images.images_root(server.root)\n-        directory.mkdir(exist_ok=True)\n-\n-        def tick() -> None:\n-            server.next_list_projection_check = server.next_code_check = 0\n-            serve.ReviewLinksServer.service_actions(server)\n-            for worker in (server.list_projection_repair, server.refusal_index_recovery, server.image_answer_recovery):\n-                if worker is not None:\n-                    worker.join(TEST_HANG_GUARD_SECS)\n-                    self.assertFalse(worker.is_alive())\n-\n-        with (patch.object(serve, "loaded_module_stamps", return_value={}),\n-              patch.object(the_list, "refresh_list_projections", wraps=the_list.refresh_list_projections) as list_index,\n-              patch.object(server.refusal_index, "maintain", wraps=server.refusal_index.maintain) as refusal_index,\n-              patch.object(images, "recover_answers", wraps=images.recover_answers) as image_answers):\n-            def runs() -> tuple[int, int, int]:\n-                before = list_index.call_count, refusal_index.call_count, image_answers.call_count\n-                tick()\n-                return (list_index.call_count - before[0], refusal_index.call_count - before[1],\n-                        image_answers.call_count - before[2])\n-\n-            # The first repairs write their own index files, so the second repairs check these writes.\n-            tick()\n-            tick()\n-            self.assertEqual(runs(), (0, 0, 0))\n-            item = the_list.add(keeper.id, "A List item", owner=list_records.UnassignedOwner.NATE,\n-                                source="nate", changes={})\n-            self.assertEqual(runs()[0], 1)\n-            self.assertIn(f"{keeper.id}/{item.id}", server.delivered_draft_keys.keys)\n-            tick()\n-            self.assertEqual(runs(), (0, 0, 0))\n-            _ = (server.root / f"{change_routing.DELIVERY_PREFIX}{\'0\' * 64}").write_text("{}")\n-            self.assertEqual(runs(), (0, 1, 0))\n-            (directory / "new-answer").touch()\n-            self.assertEqual(runs(), (0, 0, 1))\n-            self.assertEqual(runs(), (0, 0, 0))\n-\n     def test_studio_top_priority_post_names_the_item_and_refuses_other_requests(self) -> None:\n         morty, item = self.list_keeper_item("Make this the top item")\n         _, closed = self.list_keeper_item("A closed item")\ndiff --git a/scripts/review_links/test_serve_studio.py b/scripts/review_links/test_serve_studio.py\nindex dc36fd19d2c7af12199910fd0ca4a608d17c9f3a..c412ccad95819913a521ba3267224ec5fb7c4567 100644\n--- a/scripts/review_links/test_serve_studio.py\n+++ b/scripts/review_links/test_serve_studio.py\n@@ -1394,13 +1394,11 @@ saveListTag(key,edit,{},false).then(()=>submit(\'/results\',{method:\'POST\',body:JS\n \n         class HeldRepairServer(ReviewLinksTestServer):\n             @override\n-            def publish_list_projections(self) -> bool:\n+            def publish_list_projections(self) -> None:\n                 started.set()\n-                if not release.wait(TEST_HANG_GUARD_SECS):\n-                    return False\n-                ready = super().publish_list_projections()\n-                finished.set()\n-                return ready\n+                if release.wait(TEST_HANG_GUARD_SECS):\n+                    super().publish_list_projections()\n+                    finished.set()\n \n         with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),\n               HeldRepairServer(("127.0.0.1", 0), self.root, initialize_review=False) as server,\n@@ -1428,7 +1426,7 @@ saveListTag(key,edit,{},false).then(()=>submit(\'/results\',{method:\'POST\',body:JS\n         keeper = self.configure_list_keeper()\n         item = the_list.add(keeper.id, "A List item", owner=list_records.UnassignedOwner.NATE,\n                             source="nate", changes={})\n-        _ = self.server.publish_list_projections()\n+        self.server.publish_list_projections()\n         headers = {"Accept": "*/*"}\n         place = serve.LEGACY_DELIVERED_PATH\n         with patch.object(serve, "tailscale_ip", return_value="127.0.0.1"):\n@@ -1837,7 +1835,7 @@ saveListTag(key,edit,{},false).then(()=>submit(\'/results\',{method:\'POST\',body:JS\n                 if delivered_item:\n                     _ = the_list.update(keeper.id, item.id, {"state": list_records.ItemState.DELIVERED}, source="nate")\n         if delivered_item:\n-            _ = self.server.publish_list_projections()\n+            self.server.publish_list_projections()\n         if show_closed:\n             _ = settings_page.save_studio_closed(case.root, "on")\n             for number in range(600, 649):\n'
