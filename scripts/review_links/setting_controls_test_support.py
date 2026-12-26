"""Supply common fixtures and check the shared switch markup in console tests."""

from html.parser import HTMLParser
from pathlib import Path
import shutil
from typing import override
from unittest import TestCase

from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.review_links import setting_controls


MODEL_CONFIG_FIXTURE = """[roles]
producer=claude:fable:medium
showrunner=claude:opus:high
unit=claude:opus:medium
designer=codex:astra:xhigh
design_reviewer=codex:astra:xhigh

[compact_windows]
unit=283800

[claude.agents]
fable=medium,high
opus=medium,high,xhigh
sonnet=medium,high

[claude.families]
fable=fable
opus=opus
sonnet=sonnet

[codex.agents]
gpt-6.2-astra=medium,xhigh
gpt-6.2-sol=medium,high

[codex.families]
astra=gpt-6.2-astra
sol=gpt-6.2-sol
"""

CLI_CONFIG_FIXTURE = "interactive.family=codex\ninteractive.codex.model=sol:high\n"


def write_model_config_fixture(folder: Path) -> None:
    """Supply the model catalog and CLI family for console tests."""
    _ = (folder / "models.conf").write_text(MODEL_CONFIG_FIXTURE, encoding="utf-8")
    _ = (folder / "cli.conf").write_text(CLI_CONFIG_FIXTURE, encoding="utf-8")


def write_accounts_console_config(folder: Path) -> dict[str, str]:
    """Seed the Accounts server with private settings."""
    folder.mkdir(parents=True, exist_ok=True)
    write_model_config_fixture(folder)
    files = {
        "accounts": """# whole: 1..
github_unlock_notice_days=3
# whole: 1..
group_stop_drain_seconds=10
# whole: 1..
rate.lookback_minutes=60
# whole: 1..
rate.last_rise_reach_minutes=120
# whole: 1..
rate.restart_usage_report_delay_minutes=5
# whole: 1..
usage_stale_minutes=10
# range: 0..100
move.next_percent=0
""",
        "review_links": """# range: 1..60
page_refresh_seconds=15
# range: 0..60
page_typing_quiet_seconds=2
# range: 1..10
accounts_move_refresh_seconds=2
# whole: 1..120
page_request_timeout_seconds=30
# whole: 0..120
accounts_moves_shown_after_end_minutes=10
# whole: 0..100
accounts_fable_dim_left_percent=1
# whole: 0..100
accounts_quota_warning_percent=5
# whole: 0..100
accounts_quota_urgent_percent=2
# whole: 1..
accounts_quota_same_window_seconds=3600
# whole: 1..
change_image_unclaimed_days=10
# range: 0..
accounts_page_seconds=30
# range: 1..1440
page_reader_minutes=5
# range: 1..1440
page_idle_build_minutes=15
# range: 0..
code_check_seconds=5
# range: 0..
snapshot_retention_seconds=604800
# range: 0..
snapshot_sweep_seconds=3600
# range: 0..
tailscale_check_seconds=60
# range: 0..
tailscale_timeout_seconds=10
# whole: 0..65535
server_port=0
review_attachments_root=review-attachments
# whole: 1..4
new_item.max_images=4
# whole: 1..5242880
new_item.max_image_bytes=5242880
# whole: 1..12582912
new_item.max_total_image_bytes=12582912
# whole: 1..65536
new_item.max_page_data_bytes=65536
# whole: 1..48
new_item.max_page_rows=48
# whole: 1..16
new_item.max_page_sections=16
# whole: 1..128
new_item.max_page_section_rows=128
# whole: 1..524288
new_item.max_bug_page_state_bytes=524288
# whole: 1..8192
new_item.max_page_url_chars=8192
# whole: 1..1048576
new_item.max_capture_bytes=1048576
# whole: 1..1048576
new_item.max_capture_document_bytes=1048576
# whole: 240..4096
new_item.max_capture_width=4096
# whole: 200..2160
new_item.max_capture_height=2160
# whole: 1..8
page_capture.max_active=8

# Limit the time in seconds for Firefox to take one page screenshot.
# whole: 1..120
page_capture.limit_seconds=15
""",
        "console": """# range: 0..120
status.round_trip_limit_seconds=1
# range: 0..120
status.render_limit_seconds=1
# range: 0..120
status.reading_delay_seconds=1
# range: 0..120
status.accounts.age_limit_seconds=45
""",
        "machines": ("aliases=natedev mac\nnatedev.platform=linux\nmac.platform=darwin\n"
                     + "natedev.hosts=natedev\nmac.hosts=fixture-mac\n"),
        "staff": ("# range: 0.01..60\noperation_lock_seconds=5\n"
                  + "# range: 0.01..60\nremote_seconds=5\n"
                  + f"producer_workspace=producers\nproducer_folder_root={folder / 'docs'}\n"),
        "build_folders": (f"roots.build={folder / 'build'}\nroots.session={folder / 'sessions'}\n"
                          + f"roots.workspace={folder / 'worktrees'}\n"
                          + "# range: 0..\nlocks.probe_wait_seconds=0.25\n"
                          + "# range: 0.001..\nlocks.probe_retry_seconds=0.005\n"),
        "showrunners": "",
        "statusline": "",
        "user_zone": "zone=America/New_York\n",
    }
    for name, content in files.items():
        _ = (folder / f"{name}.conf").write_text(content, encoding="utf-8")
    return {"CONF_DIR": str(folder), "MODELS_CONFIG_FILE": str(folder / "models.conf"),
            "USER_ZONE": "America/New_York"}


def copy_console_config_fixture(source: Path, folder: Path) -> Path:
    """Copy the other settings and supply private model and CLI settings."""
    def copy_file(original: str, target: str) -> str:
        path = Path(original)
        if path.suffix == ".conf":
            return str(copy_config_file_fixture(path, Path(target)))
        return shutil.copy2(original, target)

    _ = shutil.copytree(source, folder, copy_function=copy_file,
                        ignore=shutil.ignore_patterns("models.conf", "cli.conf"))
    write_model_config_fixture(folder)
    return folder


class SwitchMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.switches: list[tuple[str, dict[str, str | None]]] = []
        self.styles: list[str] = []
        self.in_style: bool = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.in_style = tag == "style"
        attributes = dict(attrs)
        if attributes.get("role") == "switch":
            self.switches.append((tag, attributes))

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self.in_style = False

    @override
    def handle_data(self, data: str) -> None:
        if self.in_style:
            self.styles.append(data)


def assert_shared_switches(test: TestCase, page: bytes, *,
                           has_switches: bool | None = True, renderer_calls: int | None = None) -> None:
    """Check that the rendered page uses only the shared switch and its style."""
    markup = SwitchMarkup()
    markup.feed(page.decode())
    markup.close()
    if has_switches is not None:
        test.assertEqual(bool(markup.switches), has_switches)
    if renderer_calls is not None:
        test.assertEqual(len(markup.switches), renderer_calls, "Each switch must come from the shared renderer.")
    for tag, attrs in markup.switches:
        with test.subTest(switch=attrs.get("aria-label")):
            test.assertEqual((tag, attrs.get("class")), ("button", "setting-switch"))
            test.assertIn(attrs.get("aria-checked"), ("true", "false"))
            test.assertNotIn("style", attrs)

    styles = "".join(markup.styles)
    shared_count = styles.count(setting_controls.SWITCH_STYLE)
    if has_switches is not None or markup.switches:
        test.assertEqual(shared_count, int(bool(markup.switches)))
    else:
        test.assertLessEqual(shared_count, 1)
