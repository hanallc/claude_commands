"""Resume messages keep the worker's live detached runs."""
from __future__ import annotations

import unittest

from scripts.lib.resume_message import (AccountMove, BusyPass, NO_OWN_PASS, PaneWorkerResume, ResumeWorkers,
                                        WorkersHeld, resume_message)
from scripts.production import staff


class DirectorResumeTests(unittest.TestCase):
    def test_paused_director_reads_pending_messages_and_starts_no_work(self) -> None:
        text = resume_message("maintenance", pause=staff.Paused("2026-12-03", "operator", "wait for review"),
                              move=AccountMove("claude1", "claude2"), own_pass=BusyPass("own-pass"),
                              workers=ResumeWorkers(panes=(PaneWorkerResume(staff.StaffId("worker-one"), BusyPass("dispatch-one")),)))
        self.assertIn("You were stopped and resumed because maintenance.", text)
        self.assertIn("You were moved from claude1 to claude2.", text)
        self.assertIn("You are paused: wait for review.", text)
        self.assertIn("Start no work until the pause ends.", text)
        self.assertIn("Run `~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py pending`", text)
        self.assertNotIn("Continue where you stopped", text)
        self.assertNotIn("Continue pass", text)
        self.assertNotIn("worker-one", text)

    def test_a_busy_pass_with_no_reason_gives_no_empty_reason(self) -> None:
        text = resume_message("", move=AccountMove("claude1", "claude4"), own_pass=BusyPass("own-pass"))
        self.assertIn("You were stopped and resumed. You were moved from claude1 to claude4.\nContinue pass own-pass", text)
        self.assertNotIn("because", text)

    def test_active_director_keeps_the_existing_opening(self) -> None:
        self.assertEqual(resume_message("maintenance", pause=staff.Active()),
            '<system-reminder source="script"> You were stopped and resumed because maintenance. Continue where you stopped. '
            + "First run `~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py pending` "
            + "for messages kept while you were down, then continue from there; if you were waiting on the user, keep waiting. "
            + "Background commands can still be running or can have finished. "
            + "Follow ~/.claude/docs/direct/restart_takeover.md before repeating one. </system-reminder>")

    def test_paused_codex_director_checks_pending_messages_by_thread_id(self) -> None:
        pause = staff.Paused("2026-12-03", "operator", "wait for review")
        text = resume_message("maintenance", pause=pause, backend="codex")
        self.assertIn('Run `~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py pending "codex:$CODEX_THREAD_ID"`', text)
        self.assertNotIn("send.py pending`", text)
        self.assertIn("Messages held for the pause stay held.", text)


class DetachedResumeTests(unittest.TestCase):
    def test_busy_and_idle_workers_receive_the_detached_run_context(self) -> None:
        context = "Detached run test-run remains live. Result: /scratch/test-run.json."
        for own in (BusyPass("dispatch-one"), NO_OWN_PASS):
            with self.subTest(own=own):
                text = resume_message("quota", move=AccountMove("codex1", "codex2"), own_pass=own, detached=context)
                self.assertIn(context, text)
                self.assertIn("moved from codex1 to codex2", text)
                self.assertNotIn("ended with no result", text)
                if isinstance(own, BusyPass):
                    self.assertIn("Continue pass dispatch-one", text)


class HeldWorkersTests(unittest.TestCase):
    def test_held_workers_give_the_notice_and_no_worker_line(self) -> None:
        notice = "Codex workers have no capacity. Send no assign."
        resumable = resume_message("restart", workers=ResumeWorkers(
            panes=(PaneWorkerResume(staff.StaffId("worker-one"), BusyPass("dispatch-one")),)))
        self.assertIn("Worker worker-one: busy dispatch dispatch-one", resumable)
        for detached in ("", "Detached run test-run remains live."):
            with self.subTest(detached=detached):
                text = resume_message("restart", workers=WorkersHeld(notice), detached=detached)
                self.assertIn("Continue where you stopped.", text)
                self.assertIn(notice, text)
                self.assertIn(detached, text)
                self.assertNotIn("Worker ", text)
                self.assertNotIn("Resume your workers", text)
