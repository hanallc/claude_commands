"""Read plain and compressed transcripts through the same interface."""
from pathlib import Path
import errno
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts.lib import operation_deadline, transcripts
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lib.transcripts import codex_transcript_homes, compressed_transcript_lines, open_transcript, transcript_paths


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

    def test_compressed_offset_skips_the_prefix_in_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.jsonl"
            prefix = b"{}\n" * 1000
            _ = path.write_bytes(prefix + b'{"message":"next"}\n')
            archive = compressed_copy(path)
            checks = 0

            def check() -> None:
                nonlocal checks
                checks += 1
                if checks > 10:
                    raise TimeoutError("The scan used its time on the prefix.")

            with mock.patch.object(operation_deadline, "check", check):
                self.assertEqual(list(transcripts.transcript_lines(archive, offset=len(prefix))),
                                 [b'{"message":"next"}\n'])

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
