"""Read plain and compressed transcripts through the same interface."""
from collections.abc import Generator
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from hashlib import sha256
import io
import json
from pathlib import Path
import errno
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import BinaryIO, TypedDict, cast
from uuid import uuid4

from scripts.agents import catch_up
from scripts.lib import transcripts
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lib.transcripts import codex_transcript_homes, compressed_transcript_lines, open_transcript, transcript_paths
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member
from scripts.usage import transcript_retention


class TranscriptTests(unittest.TestCase):
    def test_config_dirs_keeps_aliases_and_the_configured_override(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            default = home / ".claude"
            default.mkdir()
            alias = home / ".claude2"
            alias.symlink_to(default, target_is_directory=True)
            (home / ".claude3").touch()
            missing = home / "missing"
            (home / ".claude4").symlink_to(missing, target_is_directory=True)
            with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_CONFIG_DIR": "~/.claude2"}):
                self.assertEqual(transcripts.config_dirs(), [default, alias])
                os.environ["CLAUDE_CONFIG_DIR"] = "~/missing"
                self.assertEqual(transcripts.config_dirs(), [default, alias, missing])

                stat = Path.stat

                def read_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
                    if path == default:
                        raise OSError(errno.EIO, "Fixture account stat failed")
                    return stat(path, follow_symlinks=follow_symlinks)

                with mock.patch.object(Path, "stat", autospec=True, side_effect=read_stat):
                    self.assertEqual(transcripts.config_dirs(), [alias, missing])

    def test_transcript_lines_reads_plain_and_compressed_files_without_temp_storage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = b'{"message":"one"}\n{"message":"two"}'
            plain = root / "plain.jsonl"
            archived = root / "archived.jsonl"
            _ = plain.write_bytes(content)
            _ = archived.write_bytes(content)
            compressed = compressed_copy(archived)
            missing = str(root / "missing")
            with (
                mock.patch.dict(os.environ, {key: missing for key in ("TMPDIR", "TMP", "TEMP")}),
                mock.patch.object(tempfile, "tempdir", None),
                mock.patch.object(tempfile, "_candidate_tempdir_list", return_value=[missing]),
            ):
                with self.assertRaises(FileNotFoundError):
                    _ = tempfile.gettempdir()
                for path in (plain, archived, compressed):
                    with self.subTest(path=path.name):
                        self.assertEqual(list(transcripts.transcript_lines(path)), content.splitlines(keepends=True))

    def test_transcript_lines_names_a_corrupt_archive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            archive = path.with_suffix(".jsonl.zst")
            _ = archive.write_bytes(b"invalid compressed data")
            with self.assertRaises(OSError) as failure:
                _ = list(transcripts.transcript_lines(path))
            self.assertIn(str(archive), str(failure.exception))
            self.assertIsInstance(failure.exception.__cause__, subprocess.CalledProcessError)

    def test_compressed_lines_stream_in_order_and_report_a_decoder_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            content = b'{"message":"one"}\n{"message":"two"}'
            _ = path.write_bytes(content)
            archive = compressed_copy(path)
            self.assertEqual(list(compressed_transcript_lines(archive)), content.splitlines(keepends=True))
            _ = archive.write_bytes(b"invalid compressed data")
            with self.assertRaises(subprocess.CalledProcessError):
                _ = list(compressed_transcript_lines(archive))

    def test_missing_transcript_raises_file_not_found_for_plain_and_compressed_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("missing.jsonl", "missing.jsonl.zst"):
                with self.subTest(name=name):
                    with self.assertRaises(FileNotFoundError):
                        with open_transcript(root / name):
                            self.fail("The reader opened a missing transcript.")

    def test_missing_plain_transcript_with_a_looping_archive_reports_eloop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            plain = Path(directory) / "session.jsonl"
            archive = plain.with_suffix(".jsonl.zst")
            archive.symlink_to(archive.name)
            with self.assertRaises(OSError) as failure:
                with open_transcript(plain):
                    self.fail("The reader opened a looping archive.")
            self.assertEqual(failure.exception.errno, errno.ELOOP)

    def test_plain_and_compressed_streams_keep_bytes_offsets_and_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "session.jsonl"
            content = b'{"message":"one"}\n{"message":"two"}\n'
            _ = path.write_bytes(content)
            for storage in ("plain", "compressed", "both"):
                with self.subTest(storage=storage):
                    source = compressed_copy(path) if storage == "compressed" else path
                    if storage == "both":
                        _ = path.write_bytes(content)
                    with mock.patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve:
                        self.assertEqual(transcript_paths(root), [source])
                    resolve.assert_not_called()
                    for name in {path, source}:
                        with open_transcript(name) as stream:
                            self.assertEqual(stream.read(3), content[:3])
                            _ = stream.seek(0)
                            self.assertEqual(list(stream), content.splitlines(keepends=True))
                            self.assertEqual(stream.tell(), len(content))
            user_home = root / "home"
            user_home.mkdir()
            numbered = user_home / ".codex2"
            numbered.mkdir()
            alias = user_home / ".codex7"
            alias.symlink_to(numbered, target_is_directory=True)
            different = root / "different-home"
            different.mkdir()
            linked = user_home / ".codex8"
            linked.symlink_to(different, target_is_directory=True)
            tenth = user_home / ".codex10"
            tenth.mkdir()
            (user_home / ".codex4").touch()
            (user_home / ".codex-cache").mkdir()
            extra = root / "staff-home"
            extra.mkdir()
            selected = root / "selected-home"
            selected.symlink_to(numbered, target_is_directory=True)
            default = user_home / ".codex"
            with mock.patch.dict(os.environ, {"HOME": str(user_home), "CODEX_HOME": ""}):
                self.assertEqual(codex_transcript_homes(), [default, numbered, linked, tenth])
                self.assertEqual(codex_transcript_homes((extra, extra)), [extra, default, numbered, linked, tenth])
                with mock.patch.dict(os.environ, {"CODEX_HOME": str(selected)}):
                    self.assertEqual(codex_transcript_homes((numbered, extra)), [selected, extra, default, linked, tenth])


class _PageEntry(TypedDict):
    native_id: str
    offset: int
    size: int
    path: str
    raw_path: str


def _jsonl(record: dict[str, object]) -> bytes:
    return (json.dumps(record) + "\n").encode("utf-8")


def _native_read_rows(reader: catch_up.TakeoverReader, page: transcripts.NativeHistoryPage, index: int
                      ) -> tuple[bytes, bytes]:
    call_id = f"read-{index}"
    first_line = page.path.read_text().partition("\n")[0]
    if reader.family == "claude":
        return (
            _jsonl({"type": "assistant", "sessionId": reader.native_id, "message": {"content": [
                {"type": "tool_use", "name": "Read", "id": call_id, "input": {"file_path": str(page.path), "limit": 1}},
            ]}}),
            _jsonl({"type": "user", "sessionId": reader.native_id, "message": {"content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": f"     1\t{first_line}"},
            ]}}),
        )
    return (
        _jsonl({"type": "response_item", "payload": {
            "type": "function_call", "name": "read_file", "call_id": call_id,
            "arguments": json.dumps({"path": str(page.path), "limit": 1}),
        }}),
        _jsonl({"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": call_id, "output": f"L1: {first_line}",
        }}),
    )


class HistoryTests(StaffTestCase):
    def test_plain_history_id_keeps_long_option_syntax(self) -> None:
        project = Path.home() / ".claude/projects/history-option"
        project.mkdir(parents=True)
        _ = (project / "history.jsonl").write_bytes(_jsonl({
            "type": "user", "timestamp": "2026-12-06T12:00:00Z", "message": {"content": "Keep this prompt."},
        }))
        config = self.root / "catch-up-config"
        config.mkdir()
        _ = (config / "catch_up.conf").write_text(
            "# whole: 1..\nblocks=10\n# whole: 1..\nmessage_chars=200\n"
            + "# whole: 1..\nwindow_bytes=1024\n# whole: 1..\ntool_chars=120\n")
        checkout = Path(catch_up.__file__).resolve().parents[2]
        proof = f"""
import sys
sys.path.insert(0, {str(checkout)!r})
from scripts.agents import catch_up
for module in ("scripts.lib.machines", "scripts.lib.atomic_file", "scripts.production.staff"):
    assert module not in sys.modules, module
status = catch_up.main(["history", "--blocks=5"])
for module in ("scripts.lib.machines", "scripts.production.staff"):
    assert module not in sys.modules, module
raise SystemExit(status)
"""
        result = subprocess.run([sys.executable, "-I", "-c", proof], capture_output=True, text=True, check=False,
                                env={**os.environ, "CONF_DIR": str(config), "USER_ZONE": "UTC"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Keep this prompt.", result.stdout)

    def test_remote_history_commands_use_the_private_state_root(self) -> None:
        source_state = self.root / "source-state"
        destination_state = self.root / "destination-state"
        source_home = self.root / "source-home"
        source_config = self.root / "source-config"
        destination_config = self.root / "destination-config"
        source_host, destination_host = "source-fixture", "destination-fixture"
        platform = "darwin" if sys.platform == "darwin" else "linux"
        line_chars = 128
        for config, first, second, page_bytes in (
            (source_config, source_host, destination_host, 4096),
            (destination_config, destination_host, source_host, 1024),
        ):
            config.mkdir()
            _ = (config / "machines.conf").write_text(
                f"aliases={first} {second}\n{first}.platform={platform}\n{first}.hosts={first}\n"
                + f"{second}.platform={platform}\n{second}.hosts={second}\n")
            _ = (config / "transcript_retention.conf").write_text(
                "# whole: 1..\ncompress_after_days=14\n# whole: 1..\ndelete_after_days=60\n"
                + "# whole: 1..\nsample_files=20\n# whole: 1..\nsample_bytes=1048576\n"
                + f"# whole: 1..\nhistory_page_bytes={page_bytes}\n# whole: 1..\nnative_line_chars={line_chars}\n")
        (source_home / ".claude").mkdir(parents=True)
        (source_home / ".claude/scripts").symlink_to(Path(catch_up.__file__).resolve().parents[1], target_is_directory=True)
        ssh = self.root / "history-ssh" / "ssh"
        ssh.parent.mkdir()
        checkout = Path(catch_up.__file__).resolve().parents[2]
        source_root = source_state / "transcript-history"
        _ = ssh.write_text(f"""#!{sys.executable}
import os, runpy, shlex, sys
from pathlib import Path
from unittest.mock import patch
assert sys.argv[1:-1] == ["-o", "BatchMode=yes", {source_host!r}]
command = shlex.split(sys.argv[-1])
assert command[0].startswith("$HOME/") and command[1].startswith("$HOME/")
os.environ["HOME"] = {str(source_home)!r}
os.environ["XDG_STATE_HOME"] = {str(self.root / 'source-xdg')!r}
os.environ["CONF_DIR"] = {str(source_config)!r}
sys.path.insert(0, {str(checkout)!r})
from scripts.lib.transcripts import HistoryStore
sys.argv = [os.path.expandvars(command[1]), *command[2:]]
with patch.object(HistoryStore, "account_root", return_value=Path({str(source_root)!r})):
    runpy.run_path(sys.argv[0], run_name="__main__")
""")
        ssh.chmod(0o700)
        native_id = str(uuid4())
        name = f"i1716-{uuid4()}-3-remote"
        owner = fixture_member("showrunner", name=f"{name}-owner")
        unit = fixture_member("unit", name=f"{name}-unit", parent=owner.id)
        member = str(fixture_member("worker", name=name, parent=unit.id).id)
        source = self.root / f"{native_id}.jsonl"
        content = _jsonl({"type": "assistant", "message": {"content": "History on the source host. " * 50}})
        _ = source.write_bytes(content)
        origin = transcripts.HistoryStore(source_root, local_host=source_host)
        with mock.patch.dict(os.environ, {"CONF_DIR": str(source_config)}):
            head = origin.index(transcripts.TranscriptSource(source_host, "claude", native_id, source),
                                state=transcripts.TranscriptState.SEALED)
        head_text = f"{head.host}:{head.digest}"
        env = {"CONF_DIR": str(destination_config), "XDG_STATE_HOME": str(self.root / "destination-xdg"),
               "PATH": f"{ssh.parent}{os.pathsep}{os.environ['PATH']}"}
        destination = transcripts.HistoryStore(destination_state / "transcript-history", local_host=destination_host)
        _ = self.enterContext(mock.patch.object(transcripts.HistoryStore, "account_root", return_value=destination.root))
        with mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(catch_up.main(["--history", "prepare", head_text, member, native_id]), 0)
            with self.assertRaises(SystemExit) as refused:
                _ = catch_up.main(["--history", "--store", str(self.root / "other"), "pin", head_text, member])
            self.assertEqual(refused.exception.code, 2)
        with origin.cleanup_lock(), destination.cleanup_lock():
            origin.require_reference(member, head)
            destination.require_reference(member, head)
        packet = cast(dict[str, str], json.loads(output.getvalue()))
        entry = cast(_PageEntry, json.loads(Path(packet["inventory"]).read_bytes()))
        self.assertEqual(Path(entry["raw_path"]).read_bytes(), content)
        page_text = Path(entry["path"]).read_text()
        self.assertIn("History on the source host.", page_text)
        self.assertLessEqual(max(map(len, page_text.splitlines())), line_chars)
        source.unlink()
        with mock.patch.dict(os.environ, env):
            _ = transcript_retention.run(dry_run=False)
        with self.assertRaises(FileNotFoundError):
            _ = Path(entry["raw_path"]).read_bytes()
        with self.assertRaises(FileNotFoundError):
            _ = Path(entry["path"]).read_bytes()
        gap = cast(dict[str, str], json.loads(Path(packet["inventory"]).read_bytes()))
        self.assertIn(source_host, gap["gap"])
        with mock.patch.dict(os.environ, env):
            self.assertEqual(catch_up.main(["--history", "stage", head_text, native_id]), 4)

    def test_cross_family_history_keeps_pages_and_proves_native_read_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origin = transcripts.HistoryStore(root / "origin", local_host="origin")
            destination = transcripts.HistoryStore(root / "destination", local_host="destination")
            claude_id, codex_id = (f"i1716-{uuid4()}-3-{family}" for family in ("claude", "codex"))
            old = root / f"{claude_id}.jsonl"
            new = root / f"{codex_id}.jsonl"
            first = b'{"type":"assistant","message":{"content":[{"type":"tool_use","input":{"text":"old"}}]}}\n'
            limits = transcripts.history_page_limits()
            attachment = ("界" * limits.page_bytes).encode("utf-8")
            middle = b'{"type":"future","attachment":{"reference":"artifact.png","data":"' + attachment + b'"}}\n'
            last = b'{"type":"compacted","payload":{"encrypted_content":"opaque"}}\n'
            saved_result = root / claude_id / "tool-results" / "toolu_saved.txt"
            saved_result.parent.mkdir(parents=True)
            saved_body = ("saved output Ω\n" * 10000).encode("utf-8")
            result_target = root / "saved-result.txt"
            _ = result_target.write_bytes(saved_body)
            saved_result.symlink_to(result_target)
            ordinary_record = _jsonl({
                "type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": "toolu_ordinary",
                    "content": f"Example output\nSaved to: {saved_result.with_name('unwritten.txt')}\n",
                }]},
            })
            saved_record = _jsonl({
                "type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": "toolu_saved",
                    "content": f"<persisted-output>\nOutput too large. Full output saved to: {saved_result}\n"
                    + "</persisted-output>",
                }]},
            })
            middle += ordinary_record + saved_record
            _ = old.write_bytes(first + middle[:50])
            source = transcripts.TranscriptSource(origin.host, "claude", claude_id, old)
            prefix = origin.index(source, state=transcripts.TranscriptState.GROWING)
            indexed = origin.load_manifest(prefix)
            self.assertEqual(indexed.end, len(first))
            self.assertEqual(indexed.coverage, transcripts.CompletePrefix(len(middle[:50]), sha256(middle[:50]).hexdigest()))
            requests: list[tuple[int, ...]] = []

            @contextmanager
            def transfer(identity: transcripts.ManifestId, extents: tuple[transcripts.TranscriptExtent, ...]
                         ) -> Generator[BinaryIO]:
                offsets = tuple(extent.offset for extent in extents)
                requests.append(offsets)
                with tempfile.TemporaryFile() as data:
                    for chunk in origin.export_extents(identity, offsets):
                        _ = data.write(chunk)
                    _ = data.seek(0)
                    yield data

            member = f"i1716-{uuid4()}-3-member"

            destination.import_manifest(prefix, indexed.to_bytes())
            prestaged = destination.stage(prefix, member, transfer=transfer, mode=transcripts.HistoryViewMode.PRESTAGE)
            self.assertEqual(b"".join(page.raw_path.read_bytes() for page in prestaged.pages), first)
            self.assertEqual(requests, [tuple(extent.offset for extent in indexed.extents)])
            with old.open("ab") as stream:
                _ = stream.write(middle[50:])
            sealed = origin.index(source, state=transcripts.TranscriptState.SEALED, prefix=prefix)
            sealed_manifest = origin.load_manifest(sealed)
            self.assertEqual(sealed_manifest.extents[:len(indexed.extents)], indexed.extents)
            _ = compressed_copy(old)
            destination.import_manifest(sealed, sealed_manifest.to_bytes())
            _ = new.write_bytes(last)
            head = destination.index(transcripts.TranscriptSource(destination.host, "codex", codex_id, new),
                                     state=transcripts.TranscriptState.SEALED, predecessor=sealed)
            staged = destination.stage(head, member, transfer=transfer)
            result_extents = tuple(part for result in sealed_manifest.tool_results for part in result.extents)
            missing = (*sealed_manifest.extents[len(indexed.extents):], *result_extents)
            self.assertEqual(requests[-1], tuple(extent.offset for extent in missing))
            self.assertEqual(b"".join(page.raw_path.read_bytes() for page in staged.pages
                                     if page.content is transcripts.NativeTranscriptPage.TRANSCRIPT),
                             first + middle + last)
            self.assertEqual(b"".join(page.raw_path.read_bytes() for page in staged.pages
                                     if isinstance(page.content, transcripts.SavedToolResult)), saved_body)
            entries = [cast(_PageEntry, json.loads(line)) for line in staged.inventory.read_bytes().splitlines()]
            sources = {claude_id: first + middle, codex_id: last}
            for entry, page in zip(entries, staged.pages, strict=True):
                content = saved_body if isinstance(page.content, transcripts.SavedToolResult) else sources[entry["native_id"]]
                offset, size = entry["offset"], entry["size"]
                self.assertEqual(Path(entry["raw_path"]).read_bytes(), content[offset:offset + size])
                self.assertIn(page.path, page.path.parent.glob(f"*{page.path.suffix}"))
                self.assertLessEqual(max(map(len, page.path.read_text().splitlines())), limits.native_line_chars)
            warm = destination.stage(head, member, transfer=transfer)
            self.assertEqual(warm, staged)
            self.assertEqual(requests[-1], ())
            separate = destination.stage(head, f"i1716-{uuid4()}-3-member", transfer=transfer)
            self.assertEqual(requests[-1], tuple(extent.offset for extent in (*sealed_manifest.extents, *result_extents)))
            self.assertNotEqual(separate.inventory.parent, staged.inventory.parent)

            work = root / "work.txt"
            _ = work.write_bytes(b"Finish the current assignment.\n")
            receipt = root / "receipt.json"
            _ = receipt.write_bytes(b'{"status":"accepted"}\n')
            work_evidence, receipt_evidence = (
                catch_up.TakeoverEvidence(path, sha256(path.read_bytes()).hexdigest())
                for path in (work, receipt)
            )
            passage_size = limits.page_bytes + 24
            passages = (catch_up.TakeoverPassage(sealed, len(first), 6),
                        catch_up.TakeoverPassage(sealed, len(first), passage_size))
            proof_record = root / "takeover.json"
            owner = fixture_member("showrunner", name=f"{member}-owner")
            unit = fixture_member("unit", name=f"{member}-unit", parent=owner.id)
            for family, backend in (("claude", staff.ClaudeBackend()), ("codex", staff.CodexBackend(root / "codex"))):
                with self.subTest(family=family):
                    native_id = str(uuid4())
                    reader = fixture_member("worker", name=f"{member}-{family}", parent=unit.id,
                                            runtime_id=native_id, backend=backend)
                    destination.publish_reference(str(reader.id), head)
                    reader_kind = "claude" if family == "claude" else "codex"
                    claim = catch_up.TakeoverReader(reader.id, reader_kind, native_id)
                    proof = catch_up.TakeoverProof(claim, (work_evidence,), (receipt_evidence,), passages)
                    if family == "claude":
                        rollout = Path.home() / ".claude/projects/history" / f"{native_id}.jsonl"
                        initial = b""
                    else:
                        rollout = root / "codex/sessions" / f"rollout-{native_id}.jsonl"
                        initial = _jsonl({"type": "session_meta", "payload": {"id": native_id}})
                    rollout.parent.mkdir(parents=True, exist_ok=True)
                    with mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "codex")}):
                        calls = [_native_read_rows(claim, page, index)
                                 for index, page in enumerate(staged.proof_pages())]
                        _ = rollout.write_bytes(initial + b"".join(call + response for call, response in calls[:-1])
                                                + calls[-1][0])
                        with self.assertRaisesRegex(transcripts.HistoryGap, "native Read evidence is missing"):
                            _ = catch_up.verify_takeover(destination, staged, proof, proof_record, transfer=transfer)
                        with rollout.open("ab") as stream:
                            _ = stream.write(calls[-1][1])
                        saved_page = next(page for page in staged.pages if isinstance(page.content, transcripts.SavedToolResult)
                                          and page not in staged.proof_pages())
                        with rollout.open("ab") as stream:
                            _ = stream.write(b"".join(_native_read_rows(claim, saved_page, len(calls))))
                        different_owner = replace(claim, member=staff.StaffId(str(uuid4())))
                        with self.assertRaisesRegex(transcripts.HistoryGap, "does not own session"):
                            _ = catch_up.verify_takeover(destination, staged, replace(proof, reader=different_owner),
                                                         proof_record, transfer=transfer)
                        if family == "codex":
                            wrong_family = replace(claim, family="claude")
                            claude_rollout = Path.home() / ".claude/projects/history" / f"{native_id}.jsonl"
                            _ = claude_rollout.write_bytes(b"".join(
                                row for index, page in enumerate(staged.proof_pages())
                                for row in _native_read_rows(wrong_family, page, index)))
                            with self.assertRaisesRegex(transcripts.HistoryGap, "does not own a claude session"):
                                _ = catch_up.verify_takeover(destination, staged, replace(proof, reader=wrong_family),
                                                             proof_record, transfer=transfer)
                        packet = catch_up.verify_takeover(destination, staged, proof, proof_record, transfer=transfer)
                    self.assertEqual(json.loads(proof_record.read_bytes()), packet)
                    offsets = {entry["path"]: entry["offset"] for entry in entries}
                    self.assertEqual(packet["pages_requested"], [
                        {"manifest": f"{page.manifest.host}:{page.manifest.digest}", "offset": offsets[str(page.path)],
                         "path": str(page.path)} for page in staged.proof_pages()
                    ] + [{"manifest": f"{sealed.host}:{sealed.digest}", "offset": offsets[str(saved_page.path)],
                          "path": str(saved_page.path)}])
                    self.assertEqual(packet["work"], [str(work)])
                    self.assertEqual(packet["receipts"], [str(receipt)])
                    self.assertEqual(packet["passages"], [
                        {"manifest": f"{sealed.host}:{sealed.digest}", "offset": len(first), "size": 6,
                         "text": middle[:6].decode("utf-8")},
                        {"manifest": f"{sealed.host}:{sealed.digest}", "offset": len(first), "size": passage_size,
                         "text": middle[:passage_size].decode("utf-8", errors="backslashreplace")},
                    ])

            saved_result.unlink()
            missing_result = origin.index(source, state=transcripts.TranscriptState.SEALED)
            with self.assertRaisesRegex(transcripts.HistoryGap, saved_result.name):
                origin.load_manifest(missing_result).require_sealed()
            with self.assertRaisesRegex(transcripts.HistorySourceDeleted, saved_result.name):
                _ = destination.stage(head, member, transfer=transfer)
            for page in staged.pages:
                if isinstance(page.content, transcripts.SavedToolResult):
                    with self.assertRaises(FileNotFoundError):
                        _ = page.raw_path.read_bytes()

    def test_history_stages_complete_non_json_and_empty_transcripts(self) -> None:
        store = transcripts.HistoryStore(self.root / "history", local_host="fixture")
        original_id = str(uuid4())
        original = self.root / f"{original_id}.jsonl"
        original_bytes = b'{"type":"assistant"}\n'
        _ = original.write_bytes(original_bytes)
        predecessor = store.index(transcripts.TranscriptSource(store.host, "claude", original_id, original),
                                  state=transcripts.TranscriptState.SEALED)
        for content in (b"complete plain text\n", b""):
            with self.subTest(content=content):
                native_id = str(uuid4())
                path = self.root / f"{native_id}.jsonl"
                _ = path.write_bytes(content)
                source = transcripts.TranscriptSource(store.host, "codex", native_id, path)
                head = store.index(source, state=transcripts.TranscriptState.SEALED, predecessor=predecessor)
                history = store.stage(head, native_id)
                self.assertEqual(b"".join(page.raw_path.read_bytes() for page in history.pages), original_bytes + content)
                if not content:
                    empty_head = store.index(source, state=transcripts.TranscriptState.SEALED)
                    empty_history = store.stage(empty_head, native_id)
                    self.assertEqual(empty_history.inventory.read_bytes(), b"")

    def test_history_scopes_explicit_empty_access_and_member_ids(self) -> None:
        store = transcripts.HistoryStore(self.root / "history", local_host="fixture")
        native_id = str(uuid4())
        path = self.root / f"{native_id}.jsonl"
        content = b'{"type":"assistant"}\n'
        _ = path.write_bytes(content)
        source = transcripts.TranscriptSource(store.host, "claude", native_id, path)
        head = store.index(source, state=transcripts.TranscriptState.SEALED)
        store.publish_reference("", head)
        with store.cleanup_lock():
            store.require_reference("", head)
        empty_access = store.stage(head, "")
        named_access = store.stage(head, native_id)
        self.assertNotEqual(empty_access.inventory.parent, named_access.inventory.parent)
        self.assertEqual(b"".join(page.raw_path.read_bytes() for page in empty_access.pages), content)

    def test_index_requires_the_source_host_and_matching_prefix(self) -> None:
        store = transcripts.HistoryStore(self.root / "history", local_host="fixture")
        native_id = str(uuid4())
        path = self.root / f"{native_id}.jsonl"
        _ = path.write_bytes(b'{"type":"assistant"}\n')
        source = transcripts.TranscriptSource(store.host, "claude", native_id, path)
        prefix = store.index(source, state=transcripts.TranscriptState.GROWING)
        with self.assertRaisesRegex(ValueError, "index the transcript on other-fixture"):
            _ = store.index(replace(source, host="other-fixture"), state=transcripts.TranscriptState.SEALED)
        with self.assertRaisesRegex(ValueError, "prefix belongs to a different or sealed transcript"):
            _ = store.index(replace(source, native_id=str(uuid4())), state=transcripts.TranscriptState.SEALED,
                            prefix=prefix)

    def test_history_blocks_torn_changed_and_deleted_sources(self) -> None:
        for failure in ("torn", "changed prefix", "truncated observed tail", "changed observed tail",
                        "explicit deletion", "changed sealed bytes"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                store = transcripts.HistoryStore(root / "history", local_host="fixture")
                native_id = f"i1716-{uuid4()}-3-codex"
                member = f"i1716-{uuid4()}-3-member"
                path = root / f"{native_id}.jsonl"
                source = transcripts.TranscriptSource(store.host, "codex", native_id, path)
                record = b'{"type":"unknown","text":"original"}\n'
                tail = record[:-3] if failure in ("truncated observed tail", "changed observed tail") else b""
                _ = path.write_bytes(record + tail)
                prefix = store.index(source, state=transcripts.TranscriptState.GROWING)
                if failure == "torn":
                    _ = path.write_bytes(record + record[:-3])
                elif failure == "changed prefix":
                    _ = path.write_bytes(record.replace(b"original", b"modified"))
                elif failure == "truncated observed tail":
                    _ = path.write_bytes(record)
                elif failure == "changed observed tail":
                    _ = path.write_bytes(record + record.replace(b"original", b"modified"))
                head = store.index(source, state=transcripts.TranscriptState.SEALED, prefix=prefix)
                reasons = {"torn": "torn transcript record", "changed prefix": "indexed prefix changed",
                           "truncated observed tail": "observed transcript tail is missing or changed",
                           "changed observed tail": "observed transcript tail is missing or changed",
                           "explicit deletion": str(path), "changed sealed bytes": "transcript bytes differ"}
                if failure in ("explicit deletion", "changed sealed bytes"):
                    staged = store.stage(head, member)
                    if failure == "explicit deletion":
                        path.unlink()
                        store.reconcile_deleted_views(catch_up.check_remote_history_source)
                        for page in staged.pages:
                            with self.assertRaises(FileNotFoundError):
                                _ = page.path.read_bytes()
                        entry = cast(dict[str, str], json.loads(staged.inventory.read_bytes()))
                        self.assertIn(str(path), entry["gap"])
                    else:
                        _ = path.write_bytes(record.replace(b"original", b"modified"))
                with self.assertRaises(transcripts.HistoryGap) as caught:
                    _ = store.stage(head, member)
                gap = cast(dict[str, str], json.loads((store.root / "gaps" / f"{head.digest}.json").read_bytes()))
                self.assertIn(reasons[failure], str(caught.exception))
                self.assertIn(reasons[failure], gap["reason"])
