"""Scaffolding resumes only destinations owned by an unfinished generation."""
from __future__ import annotations

from pathlib import Path
from typing import override

from scripts.lib.rerun_test_support import ScriptRepositoryTestCase


class RustGenerationRerunTests(ScriptRepositoryTestCase):
    template_origin: Path = Path()
    template: Path = Path()
    template_workflow: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.template_origin = self.root / "template-origin"
        self.template = self.home / "rust/rust-template"
        workflow = Path(".github/workflows/ci.yml.liquid")
        self.template_workflow = self.template / workflow
        _ = self.git("init", "--quiet", "-b", "main", str(self.template_origin))
        _ = self.write(self.template_origin / "cargo-generate.toml", '[template]\ncargo_generate_version = "=0.27.1"\n')
        _ = self.write(self.template_origin / workflow, """jobs:
  format:
    env:
      FMT_NIGHTLY: nightly-2026-08-14
  mend:
    steps:
      - name: Install cargo-mend
        run: cargo install cargo-mend --version 0.23.0 --locked
""")
        _ = self.write(self.template_origin / "src/main.rs", "fn main() {}\n")
        _ = self.git("-C", str(self.template_origin), "add", ".")
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "-m", "Create the template")
        _ = self.git("clone", "--quiet", str(self.template_origin), str(self.template))
        _ = self.write(self.home / ".claude/templates/settings_local.json", "{}\n")
        self.environment["TEST_REMOTE"] = str(self.remote)
        self.environment["TEST_CARGO_CALLS"] = str(self.root / "cargo-calls")
        self.environment["TEST_FMT_INSTALLED"] = "1"
        self.environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "lib/python_startup")
        for command in ("cargo-generate", "cargo-mend", "taplo"):
            _ = self.stub(command, "pass\n")
        _ = self.stub("cargo", '''import os, shlex, sys
from pathlib import Path
from scripts.lib.rerun_test_support import initialize_repository
args = sys.argv[1:]
with Path(os.environ["TEST_CARGO_CALLS"]).open("a") as handle:
    handle.write(shlex.join(args) + "\\n")
    if args[:2] == ["install", "cargo-mend"]:
        handle.write("RUSTC_BOOTSTRAP=" + os.environ.get("RUSTC_BOOTSTRAP", "") + "\\n")
if args[0] == "generate":
    name = args[args.index("--name") + 1]
    dest = Path(args[args.index("--destination") + 1]) / name
    template = Path(args[args.index("--path") + 1])
    dest.mkdir()
    (dest / "src").mkdir()
    (dest / "src/main.rs").write_bytes((template / "src/main.rs").read_bytes())
    (dest / "Cargo.toml").write_text('[package]\\nname = "' + name + '"\\nversion = "0.1.0"\\n')
    if "--vcs" not in args:
        initialize_repository(dest, Path(os.environ["TEST_REMOTE"]), os.environ)
elif args[0] == "add":
    failure = Path(os.environ["HOME"]) / "fail-add"
    if failure.exists():
        failure.unlink()
        sys.exit(86)
    manifest = Path("Cargo.toml")
    text = manifest.read_text()
    if "bevy =" not in text:
        manifest.write_text(text + '[dependencies]\\nbevy = "0"\\n')
elif args[0] == "generate-lockfile":
    Path("Cargo.lock").write_text("# stub lock\\n")
elif args[0] not in ("clippy", "install") and not args[0].startswith("+nightly-"):
    sys.exit("unexpected cargo command")
''')
        _ = self.stub("rustup", '''import os, shlex, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["TEST_CARGO_CALLS"]).open("a") as handle:
    handle.write(shlex.join(["rustup", *args]) + "\\n")
    if args[0] == "which":
        handle.write("RUSTUP_AUTO_INSTALL=" + os.environ.get("RUSTUP_AUTO_INSTALL", "") + "\\n")
if args[0] == "which":
    sys.exit(0 if os.environ["TEST_FMT_INSTALLED"] == "1" else 1)
if args[:2] not in (["toolchain", "install"], ["component", "add"]):
    sys.exit("unexpected rustup command")
''')

    def member_arguments(self) -> tuple[str, ...]:
        _ = self.write(self.repo / "Cargo.toml", '[workspace]\nmembers = ["crates/*"]\n[workspace.package]\nrepository = "https://example.invalid/local"\n[workspace.dependencies]\n')
        self.seed()
        return ("member", "--workspace-root", str(self.repo), "--keywords", "test", "--categories", "development-tools", "--shared-dep")

    def test_an_interrupted_manifest_publish_preserves_the_workspace_for_rerun(self) -> None:
        arguments = self.member_arguments()
        manifest = self.repo / "Cargo.toml"
        original = manifest.read_bytes()
        self.stop_command("mv", target=str(manifest))
        stopped = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertEqual(manifest.read_bytes(), original)
        finished = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual(manifest.read_text().count('member = { path = "crates/member" }'), 1)

    def hide_tool(self, tool: str) -> None:
        bash_env = self.write(self.root / "missing-tool.sh", '''command() {
    if [[ "${1:-}" == -v && "${2:-}" == "$TEST_MISSING_TOOL" ]]; then
        return 1
    fi
    builtin command "$@"
}
''')
        self.environment["BASH_ENV"] = str(bash_env)
        self.environment["TEST_MISSING_TOOL"] = tool

    def test_a_standalone_project_installs_the_pinned_cargo_mend_when_missing(self) -> None:
        self.hide_tool("cargo-mend")
        _ = self.environment.pop("RUSTC_BOOTSTRAP", None)
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cargo_calls = (self.root / "cargo-calls").read_text().splitlines()
        installs = [call for call in cargo_calls if call.startswith("install ")]
        self.assertEqual(installs, ["install cargo-mend --version 0.23.0 --locked"])
        install_index = cargo_calls.index(installs[0])
        self.assertEqual(cargo_calls[install_index - 1], "rustup component add rustc-dev llvm-tools-preview")
        self.assertEqual(cargo_calls[install_index + 1], "RUSTC_BOOTSTRAP=1")

    def test_cargo_mend_install_uses_the_workflow_version(self) -> None:
        self.hide_tool("cargo-mend")
        changed_workflow = self.template_workflow.read_text().replace("--version 0.23.0", "--version 0.24.2")
        _ = self.write(self.template_workflow, changed_workflow)
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cargo_calls = (self.root / "cargo-calls").read_text().splitlines()
        self.assertIn("install cargo-mend --version 0.24.2 --locked", cargo_calls)

    def test_cargo_mend_install_requires_the_workflow_version(self) -> None:
        self.hide_tool("cargo-mend")
        _ = self.write(self.template_workflow, "jobs: {}\n")
        self.assert_missing_template_pin(self.template_workflow, "cargo-mend", "sample", "--no-bevy")
        self.assertNotIn("install cargo-mend", (self.root / "cargo-calls").read_text())

    def test_cargo_generate_install_uses_the_template_version(self) -> None:
        self.hide_tool("cargo-generate")
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cargo_calls = (self.root / "cargo-calls").read_text().splitlines()
        self.assertEqual(cargo_calls[0], "install cargo-generate --version 0.27.1 --locked")

    def test_cargo_generate_install_requires_the_template_version(self) -> None:
        self.hide_tool("cargo-generate")
        config = self.template / "cargo-generate.toml"
        _ = self.write(config, '[template]\n[other]\ncargo_generate_version = "=0.27.1"\n')
        self.assert_missing_template_pin(config, "cargo_generate_version", "sample", "--no-bevy")
        self.assertFalse((self.root / "cargo-calls").exists())

    def test_workspace_formatting_uses_the_workflow_toolchain(self) -> None:
        self.environment["TEST_FMT_INSTALLED"] = "0"
        result = self.script("new_rust_project/rust_generate.sh", *self.member_arguments())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cargo_calls = (self.root / "cargo-calls").read_text().splitlines()
        fmt_index = cargo_calls.index("+nightly-2026-08-14 fmt -p member")
        self.assertEqual(cargo_calls[fmt_index - 3:fmt_index], [
            "rustup which --toolchain nightly-2026-08-14 rustfmt",
            "RUSTUP_AUTO_INSTALL=0",
            "rustup toolchain install nightly-2026-08-14 --profile minimal --component rustfmt",
        ])

    def test_workspace_formatting_requires_the_workflow_toolchain(self) -> None:
        _ = self.write(self.template_workflow, "jobs: {}\n")
        self.assert_missing_template_pin(self.template_workflow, "FMT_NIGHTLY", *self.member_arguments())
        self.assertNotIn(" fmt ", (self.root / "cargo-calls").read_text())

    def assert_missing_template_pin(self, path: Path, pin: str, *arguments: str) -> None:
        result = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Error: {path}: expected one exact {pin} pin", result.stderr.splitlines())

    def test_generation_uses_the_fast_forwarded_template(self) -> None:
        _ = self.write(self.template / ".git/info/exclude", "/target/\n")
        ignored = self.write(self.template / "target/local.txt", "local content\n")
        updated_source = 'fn main() { println!("updated"); }\n'
        _ = self.write(self.template_origin / "src/main.rs", updated_source)
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "-am", "Update the template")
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        local_head = self.git("-C", str(self.template), "rev-parse", "HEAD").stdout
        origin_head = self.git("-C", str(self.template_origin), "rev-parse", "HEAD").stdout
        self.assertEqual(local_head, origin_head)
        self.assertEqual((self.home / "rust/sample/src/main.rs").read_text(), updated_source)
        self.assertEqual(ignored.read_text(), "local content\n")

    def test_generation_allows_a_file_to_replace_a_tracked_template_directory(self) -> None:
        _ = self.write(self.template_origin / "docs/guide.md", "Template guide\n")
        _ = self.git("-C", str(self.template_origin), "add", "docs")
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "-m", "Add the template guide")
        _ = self.git("-C", str(self.template), "pull", "--quiet", "--ff-only", "origin", "main")

        _ = self.git("-C", str(self.template_origin), "rm", "--quiet", "docs/guide.md")
        _ = self.write(self.template_origin / "docs", "Template notes\n")
        _ = self.git("-C", str(self.template_origin), "add", "docs")
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "-m", "Replace the guide directory")

        _ = self.write(self.template / ".git/info/exclude", "/docs/local.txt\n")
        ignored = self.write(self.template / "docs/local.txt", "Local notes\n")
        self.assert_template_update_refused("the update would replace a local path: docs")
        self.assertEqual(ignored.read_text(), "Local notes\n")
        ignored.unlink()

        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        local_head = self.git("-C", str(self.template), "rev-parse", "HEAD").stdout
        origin_head = self.git("-C", str(self.template_origin), "rev-parse", "HEAD").stdout
        self.assertEqual(local_head, origin_head)
        self.assertEqual((self.template / "docs").read_text(), "Template notes\n")
        self.assertTrue((self.home / "rust/sample/src/main.rs").is_file())

    def test_generation_uses_a_template_with_local_changes(self) -> None:
        untracked = self.write(self.template / "local.txt", "local content\n")
        source = "fn main() { /* Local change */ }\n"
        _ = self.write(self.template / "src/main.rs", source)
        self.assert_generation_uses_local_template("the checkout has local changes", source)
        self.assertEqual(untracked.read_text(), "local content\n")

    def test_generation_refuses_to_replace_an_ignored_template_file(self) -> None:
        path = "rust-toolchain.toml"
        _ = self.write(self.template / ".git/info/exclude", f"/{path}\n")
        ignored = self.write(self.template / path, '[toolchain]\nchannel = "stable"\n')
        _ = self.write(self.template_origin / path, '[toolchain]\nchannel = "1.100.1"\n')
        _ = self.git("-C", str(self.template_origin), "add", path)
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "-m", "Pin the template toolchain")
        self.assert_template_update_refused(f"the update would replace a local path: {path}")
        self.assertEqual(ignored.read_text(), '[toolchain]\nchannel = "stable"\n')

    def test_generation_uses_a_diverged_template(self) -> None:
        source = "fn main() { /* Local commit */ }\n"
        _ = self.write(self.template / "src/main.rs", source)
        _ = self.git("-C", str(self.template), "commit", "--quiet", "-am", "Add a local commit")
        _ = self.git("-C", str(self.template_origin), "commit", "--quiet", "--allow-empty", "-m", "Add a remote commit")
        self.assert_generation_uses_local_template("the checkout diverged from origin/main", source)

    def test_generation_uses_a_template_ahead_of_origin(self) -> None:
        source = "fn main() { /* Local commit */ }\n"
        _ = self.write(self.template / "src/main.rs", source)
        _ = self.git("-C", str(self.template), "commit", "--quiet", "-am", "Add a local commit")
        self.assert_generation_uses_local_template("the checkout is ahead of origin/main", source)

    def test_generation_uses_the_local_template_when_fetch_fails(self) -> None:
        _ = self.git("-C", str(self.template), "remote", "set-url", "origin", str(self.root / "missing-origin"))
        self.assert_generation_uses_local_template("cannot fetch origin/main", "fn main() {}\n")

    def assert_generation_uses_local_template(self, state: str, expected_source: str) -> None:
        local_head = self.git("-C", str(self.template), "rev-parse", "HEAD").stdout
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        dest = self.home / "rust/sample"
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [f"Using {self.template}: {state}"])
        self.assertIn(f"Project: {dest}", result.stdout.splitlines())
        self.assertFalse((self.home / "rust/.sample.rust-generate").exists())
        cargo_calls = (self.root / "cargo-calls").read_text().splitlines()
        self.assertEqual(sum(line.startswith("generate ") for line in cargo_calls), 1)
        self.assertEqual((dest / "src/main.rs").read_text(), expected_source)
        self.assertEqual(self.git("-C", str(self.template), "rev-parse", "HEAD").stdout, local_head)

    def test_generation_refuses_a_template_without_a_git_checkout(self) -> None:
        _ = (self.template / ".git").rename(self.root / "template-git")
        self.assert_template_update_refused("cannot read the Git checkout")

    def assert_template_update_refused(self, cause: str) -> None:
        result = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.splitlines(), [f"Error: {self.template}: {cause}"])
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.home / "rust/.sample.rust-generate").exists())
        self.assertFalse((self.root / "cargo-calls").exists())
        self.assertFalse((self.home / "rust/sample").exists())

    def test_an_interrupted_settings_publish_leaves_no_partial_destination_and_reruns(self) -> None:
        settings = '{"permissions": {"allow": ["Read"]}}\n'
        _ = self.write(self.home / ".claude/templates/settings_local.json", settings)
        self.stop_command("mv", target=".claude/settings.local.json")
        stopped = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertNotEqual(stopped.returncode, 0)
        dest = self.home / "rust/sample"
        self.assertFalse((dest / ".claude/settings.local.json").exists())
        finished = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertEqual((dest / ".claude/settings.local.json").read_text(), settings)
        self.assertNotIn("rust-generate", self.git("-C", str(dest), "ls-files").stdout)

    def test_an_interrupted_project_publish_removes_the_stage_and_reruns(self) -> None:
        dest = self.home / "rust/sample"
        self.stop_command("mv", target=str(dest))
        stopped = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertNotEqual(stopped.returncode, 0)
        self.assertEqual(list(dest.parent.glob(".sample.rust-generate-work*")), [])
        finished = self.script("new_rust_project/rust_generate.sh", "sample", "--no-bevy")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertEqual((dest / "src/main.rs").read_text(), "fn main() {}\n")
        self.assertEqual(list(dest.parent.glob(".sample.rust-generate-work*")), [])

    def test_an_options_record_cannot_claim_a_foreign_standalone_destination(self) -> None:
        self.assert_foreign_destination_refused(("sample",), self.home / "rust/sample")

    def test_an_options_record_cannot_claim_a_foreign_workspace_member(self) -> None:
        arguments = self.member_arguments()
        self.assert_foreign_destination_refused(arguments, self.repo / "crates/member")

    def assert_foreign_destination_refused(self, arguments: tuple[str, ...], dest: Path) -> None:
        # The state is durable, but no generated directory has been published.
        self.stop_command("mv", target=str(dest.parent / f".{dest.name}.rust-generate"), after=True)
        stopped = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertFalse(dest.exists())
        _ = self.write(dest / "Cargo.toml", '[package]\nname = "foreign"\n')
        _ = self.write(dest / "src/keep.rs", "foreign bytes\n")
        before = {path.relative_to(dest): path.read_bytes() for path in dest.rglob("*") if path.is_file()}
        refused = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already exists", refused.stderr)
        self.assertEqual({path.relative_to(dest): path.read_bytes() for path in dest.rglob("*") if path.is_file()}, before)

    def test_a_generated_standalone_project_resumes_dependencies_and_its_initial_commit(self) -> None:
        _ = self.write(self.home / "fail-add", "stop\n")
        stopped = self.script("new_rust_project/rust_generate.sh", "sample")
        self.assertNotEqual(stopped.returncode, 0)
        dest = self.home / "rust/sample"
        self.assertTrue((dest / "Cargo.toml").exists())
        self.fail_git("commit", after=True)
        stopped = self.script("new_rust_project/rust_generate.sh", "sample")
        self.assertNotEqual(stopped.returncode, 0)
        finished = self.script("new_rust_project/rust_generate.sh", "sample")
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertEqual(self.git("-C", str(dest), "rev-list", "--count", "HEAD").stdout.strip(), "1")
        self.assertEqual((dest / ".git/info/exclude").read_text().count("settings.local.json\n"), 1)
        self.assertEqual((dest / "Cargo.toml").read_text().count("bevy ="), 1)
        self.assertEqual(sum(line.startswith("generate ") for line in (self.root / "cargo-calls").read_text().splitlines()), 1)
        self.assertFalse((dest.parent / ".sample.rust-generate").exists())
        self.assertFalse((dest / ".rust-generate-owner").exists())
        self.assertNotIn("rust-generate", self.git("-C", str(dest), "ls-files").stdout)

    def test_a_generated_workspace_member_resumes_after_its_commit_without_committing_twice(self) -> None:
        arguments = self.member_arguments()
        self.fail_git("commit", after=True)
        stopped = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(stopped.returncode, 0)
        committed = self.git("rev-parse", "HEAD").stdout
        finished = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, committed)
        self.assertEqual(self.git("rev-list", "--count", "HEAD").stdout.strip(), "2")
        self.assertNotIn("rustup toolchain install ", (self.root / "cargo-calls").read_text())
        self.assertEqual((self.repo / "Cargo.toml").read_text().count('member = { path = "crates/member" }'), 1)
        self.assertFalse((self.repo / "crates/.member.rust-generate").exists())
        self.assertFalse((self.repo / "crates/member/.rust-generate-owner").exists())
        self.assertNotIn("rust-generate", self.git("ls-files").stdout)

    def test_a_completed_standalone_project_finishes_interrupted_ownership_cleanup(self) -> None:
        self.assert_completed_cleanup_resumes(("sample",), self.home / "rust/sample", 1)

    def test_a_completed_workspace_member_finishes_interrupted_ownership_cleanup(self) -> None:
        self.assert_completed_cleanup_resumes(self.member_arguments(), self.repo / "crates/member", 2)

    def assert_completed_cleanup_resumes(self, arguments: tuple[str, ...], dest: Path, expected_commits: int) -> None:
        token = dest / ".rust-generate-owner"
        record = dest.parent / f".{dest.name}.rust-generate"
        self.stop_command("rm", target=str(token), after=True)
        stopped = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertNotEqual(stopped.returncode, 0)
        self.assertFalse(token.exists())
        self.assertEqual(record.read_text().splitlines()[-1], "completed")
        commit_repo = dest if (dest / ".git").exists() else self.repo
        committed = self.git("-C", str(commit_repo), "rev-parse", "HEAD").stdout
        cargo_calls = (self.root / "cargo-calls").read_bytes()
        finished = self.script("new_rust_project/rust_generate.sh", *arguments)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertFalse(token.exists())
        self.assertFalse(record.exists())
        self.assertEqual(self.git("-C", str(commit_repo), "rev-parse", "HEAD").stdout, committed)
        self.assertEqual(self.git("-C", str(commit_repo), "rev-list", "--count", "HEAD").stdout.strip(), str(expected_commits))
        self.assertEqual((self.root / "cargo-calls").read_bytes(), cargo_calls)

    def test_an_existing_destination_without_generation_ownership_is_still_refused(self) -> None:
        dest = self.home / "rust/sample"
        _ = self.write(dest / "keep.txt", "user content\n")
        result = self.script("new_rust_project/rust_generate.sh", "sample")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertEqual((dest / "keep.txt").read_text(), "user content\n")
