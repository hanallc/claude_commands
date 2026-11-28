"""Check how the console reads its Undo time."""
from __future__ import annotations

from functools import partial
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib import atomic_file, conf
from scripts.review_links import page_frame, send_hold, settings_page
from scripts.review_links.browser_test_support import Chrome
from scripts.review_links.test_page_frame import check_native_recovery, native_page_server


def settings_config(root: Path) -> conf.ConfigRead:
    path = root / "config/review_links.conf"
    _ = write_config_fixture(path, "undo_seconds=10\nundo_seconds_choices=5,10,20,30\n")
    return conf.read(path)


class UndoTimeTests(TestCase):
    def test_settings_save_and_undo_reports_recover_after_restart(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as save_folder, TemporaryDirectory() as undo_folder:
            root = Path(save_folder)
            register = partial(settings_page.register_saves, root=root)
            check_native_recovery(self, root, settings_page.SAVE_TARGET, register, "request",
                                  partial(settings_page.save, root, config, "20", request_key="request"))
            root = Path(undo_folder)
            hold = settings_page.save(root, config, "20")["hold"]
            register = partial(settings_page.register_saves, root=root)
            check_native_recovery(self, root, page_frame.PageSaveTarget("settings", "undo", hold),
                                  register, hold, partial(settings_page.undo, root, hold, request_key=hold),
                                  expected="undone")
            self.assertEqual(settings_page.undo_seconds(root, config), 10)

    def test_save_and_undo_have_separate_receipts_after_a_lost_reply(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        root = Path(self.enterContext(TemporaryDirectory()))
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.NoMatchingSaveReceipt)
        with self.assertRaises(ValueError):
            _ = settings_page.save(root, config, "invalid", request_key="save")
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.NoMatchingSaveReceipt)
        saved = settings_page.save(root, config, "20", request_key="save")
        receipt = settings_page.visible_save_receipt(root, "save")
        self.assertIsInstance(receipt, settings_page.UndoReceipt)
        self.assertEqual(settings_page.visible_save_receipt(root, "save"), receipt)
        self.assertIsInstance(settings_page.visible_save_receipt(root, "other"), settings_page.NoMatchingSaveReceipt)
        self.assertFalse(settings_page.visible_undo(root, saved["hold"]))
        self.assertIs(settings_page.undo(root, saved["hold"]), send_hold.UndoResult.UNDONE)
        self.assertTrue(settings_page.visible_undo(root, saved["hold"]))
        self.assertFalse(settings_page.visible_undo(root, "other"))
        self.assertEqual(settings_page.undo_seconds(root, config), saved["previous"])

    def test_visible_save_receipt_does_not_hide_the_sync_error(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        root = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(atomic_file, "sync_folder", side_effect=OSError("fixture sync failure")):
            with self.assertRaises(settings_page.SaveSyncUnconfirmed) as result:
                _ = settings_page.save(root, config, "20", request_key="save")
        self.assertEqual(result.exception.visible["seconds"], 20)
        self.assertIsInstance(settings_page.visible_save_receipt(root, "save"), settings_page.UndoReceipt)
        self.assertFalse(settings_page.confirms_sync(root, "save", "save"))
        self.assertEqual(settings_page.undo_seconds(root, config), 20)
        target = settings_page.SAVE_TARGET
        attempt = "a" * 32
        write = atomic_file.write_text_atomic

        def fail_settings_sync(path: Path, data: str, *, new_file_mode: int | None = None) -> None:
            write(path, data, new_file_mode=new_file_mode)
            if path == root / settings_page.SETTINGS_FILE:
                raise atomic_file.AtomicDurabilityUnconfirmed("fixture sync failure")

        with (native_page_server(root) as server, patch.object(conf, "read", return_value=config),
              patch.object(atomic_file, "write_text_atomic", side_effect=fail_settings_sync),
              patch.object(settings_page, "_sync_folder", side_effect=OSError("fixture sync failure"))):
            fields = {"token": server.new_item_token, "seconds": "30"}
            self.assertEqual(server.submit(target, attempt, settings_page.PAGE_PATH, fields)[0], 503)
            self.assertEqual(server.report(target, attempt), {"outcome": "unknown"})
        with native_page_server(root) as restarted, patch.object(conf, "read", return_value=config):
            reply = restarted.report(target, attempt)
            self.assertEqual(reply["outcome"], "saved")

    def test_settings_http_reports_recover_if_the_core_finish_is_lost(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        config = settings_config(root)
        target = settings_page.SAVE_TARGET
        initial, undone, lost = ("a" * 32, "b" * 32, "c" * 32)
        real_write = atomic_file.write_text_atomic

        def write(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if path.parent.name == settings_page.SYNC_RECEIPTS:
                raise OSError("The legacy receipt could not be written.")
            real_write(path, text, new_file_mode=new_file_mode)

        with (native_page_server(root) as server, patch.object(server.review_attempts, "finish"),
              patch.object(atomic_file, "write_text_atomic", side_effect=write),
              patch.object(conf, "read", return_value=config)):
            fields = {"token": server.new_item_token, "seconds": "20"}
            status, saved = server.submit(target, initial, settings_page.PAGE_PATH, fields)
            self.assertEqual(status, 200, saved)
            hold = str(saved["hold"])
            control = page_frame.PageSaveTarget("settings", "undo", hold)
            self.assertEqual(server.submit(control, undone, f"/send-hold/{hold}/undo", {}),
                             (200, {"outcome": "undone"}))
            with patch.object(settings_page, "save", side_effect=OSError("The request did not write.")):
                self.assertEqual(server.submit(target, lost, settings_page.PAGE_PATH, fields)[0], 503)
        with native_page_server(root) as restarted:
            self.assertEqual(restarted.report(target, initial), {"outcome": "saved", "words_saved": False})
            self.assertEqual(restarted.report(control, undone), {"outcome": "undone"})
            self.assertEqual(restarted.report(target, lost)["outcome"], "missing")

    @skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings recovery test.")
    def test_settings_browser_restores_undo_after_a_lost_reply(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        config = settings_config(root)
        with (native_page_server(root) as server, patch.object(server.review_attempts, "finish"),
              patch.object(conf, "read", return_value=config)):
            browser = Chrome(root)
            self.addCleanup(browser.close)
            browser.navigate(server.origin + settings_page.PAGE_PATH)
            reply = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const form=document.querySelector('#undo-time');
 const fetchNative=window.fetch.bind(window);
 window.fetch=async(url,init)=>{
  const reply=await fetchNative(url,init);
  if(url===form.action && init?.method==='POST') throw new TypeError('The test cut the reply.');
  return reply;
 };
 const toast=new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   const button=document.querySelector('[data-send-undo] button');
   if(button?.textContent==='Undo'){observer.disconnect();resolve(button);}
  });
  observer.observe(document.body,{childList:true,subtree:true});
  setTimeout(()=>{observer.disconnect();resolve(null);},5000);
 });
 form.querySelector('button[value="20"]').click();
 const undo=await toast;
 if(!undo || form.querySelector('button[value="20"]').getAttribute('aria-pressed')!=='true')
  throw new Error('The recovered save did not show its Undo control.');
 const restored=new Promise(resolve=>{
  const pick=form.querySelector('button[value="10"]');
  const observer=new MutationObserver(()=>{
   if(pick.getAttribute('aria-pressed')==='true'){observer.disconnect();resolve(true);}
  });
  observer.observe(pick,{attributes:true,attributeFilter:['aria-pressed']});
  setTimeout(()=>{observer.disconnect();resolve(false);},5000);
 });
 undo.click();
 if(!await restored) throw new Error('The recovered Undo did not restore the previous time.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", reply, reply)

    @skipUnless(shutil.which("google-chrome"), "Chrome is required for the Settings sync test.")
    def test_settings_browser_shows_the_503_reason_until_a_confirmed_retry(self) -> None:
        """Check the notice when the default choice has no Undo control."""
        root = Path(self.enterContext(TemporaryDirectory()))
        config = settings_config(root)
        write = atomic_file.write_text_atomic
        writes = 0

        def sync(path: Path, content: str, *, new_file_mode: int | None = None) -> None:
            nonlocal writes
            write(path, content, new_file_mode=new_file_mode)
            if path == root / settings_page.SETTINGS_FILE:
                writes += 1
                if writes == 1:
                    raise atomic_file.AtomicDurabilityUnconfirmed("Settings directory sync failed.")

        with (native_page_server(root) as server, patch.object(conf, "read", return_value=config),
              patch.object(atomic_file, "write_text_atomic", side_effect=sync),
              patch.object(settings_page, "_sync_folder",
                           side_effect=settings_page.SettingsSyncUnconfirmed("Report directory sync failed."))):
            browser = Chrome(root)
            self.addCleanup(browser.close)
            browser.navigate(server.origin + settings_page.PAGE_PATH)
            reply = browser.command("Runtime.evaluate", {"awaitPromise": True, "expression": r"""
(async()=>{
 const form=document.querySelector('#undo-time'),pick=form.querySelector('button[value="10"]');
 const error=document.querySelector('#settings-error');
 const choose=()=>new Promise(resolve=>{
  const observer=new MutationObserver(()=>{
   if(!form.dataset.saving){observer.disconnect();resolve();}
  });
  observer.observe(form,{attributes:true,attributeFilter:['data-saving']});
  pick.click();
 });
 await choose();
 if(error.hidden || !error.textContent.includes('The server could not confirm the save.') ||
    document.querySelector('[data-send-undo]'))
  throw new Error('The default choice shows the sync error without Undo.');
 await choose();
 if(!error.hidden || pick.getAttribute('aria-pressed')!=='true' || document.querySelector('[data-send-undo]'))
  throw new Error('The confirmed retry clears the error and keeps the default choice.');
})();
"""}, browser.session)
            self.assertNotIn("exceptionDetails", reply, reply)
            self.assertEqual(writes, 2)

    def test_undo_time_uses_the_saved_choice_or_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.undo_seconds(root, config), 10)
            path = root / settings_page.SETTINGS_FILE
            _ = path.write_text('{"seconds":20}', encoding="utf-8")
            self.assertEqual(settings_page.undo_seconds(root, config), 20)
            for contents in ("{", "[]", '{"seconds":true}', '{"seconds":15}', '{"seconds":"20"}',
                             '{"seconds":10,"save_requests":null}'):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.undo_seconds(root, config), 10)
                    saved = settings_page.save(root, config, "20", request_key="save")
                    self.assertEqual((saved["seconds"], saved["previous"]), (20, 10))
