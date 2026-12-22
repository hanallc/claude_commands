"""Build the two cargo-style files and their Nix closure once per revision."""
from collections.abc import Callable
from pathlib import Path
import sys
import os
import re
import shutil
import subprocess
import tarfile
import tempfile


STYLE = 'style'
BASE = 'style_base'
NAMES = (STYLE, BASE)
KEY = 'cargo_style_commit'
REPO = Path.home() / 'rust/cargo-liner'
PROGRAM = 'cargo-style'
TICKET = 'libcargo_style_ticket.so'


def checked(commit: str) -> str:
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError(f'{KEY} must name a full cargo-liner commit')
    return commit


def pin(repo: Path, revision: str) -> str:
    from scripts.lib import conf

    # Older revisions use the controller pin.
    git = ['git', '--no-replace-objects', '-C', str(repo)]
    name = 'config/style_reader.conf'
    if subprocess.check_output([*git, 'ls-tree', revision, '--', name]):
        with tempfile.NamedTemporaryFile(suffix='.conf') as file:
            _ = subprocess.run([*git, 'show', revision + ':' + name], stdout=file, check=True)
            config = conf.read(Path(file.name))
            if KEY in config.keys():
                return checked(config.text(KEY, recover_invalid=False))
    return checked(conf.read_or_repository('style_reader').text(KEY))


def commits(repo: Path, revision: str, base: str = '') -> dict[str, str]:
    changed = pin(repo, revision)
    result = {STYLE: changed}
    if base and (other := pin(repo, base)) != changed:
        result[BASE] = other
    return result


def build(source: Path, output: Path) -> None:
    from scripts.build_queue.queue_place import admitted_step

    for name, manifest, packages in (
        (PROGRAM, 'Cargo.toml', ['-p', PROGRAM]),
        (TICKET, 'crates/cargo-style/src/ticket/extension/Cargo.toml', []),
    ):
        target = source.parent / name
        argv = ['cargo', '+stable', 'build', '--manifest-path', str(source / manifest), *packages, '--release', '--locked']
        with admitted_step(REPO, argv) as place:
            process = place.popen(argv, cwd=source, env={**os.environ, 'CARGO_TARGET_DIR': str(target)})
            if status := process.wait():
                raise ValueError(f'cargo-style build failed for {name} (exit {status})')
        _ = shutil.copy2(target / 'release' / name, output / name)


def export_closure(output: Path) -> None:
    roots: set[str] = set()
    for name in (PROGRAM, TICKET):
        headers = subprocess.check_output(['readelf', '-l', '-d', output / name], text=True)
        for line in headers.splitlines():
            if any(tag in line for tag in ('Requesting program interpreter', '(RPATH)', '(RUNPATH)')):
                roots.update(re.findall(r'/nix/store/[a-z0-9]{32}-[A-Za-z0-9+._?=-]+', line))
    if not roots:
        raise ValueError('cargo-style has no Nix interpreter or library path')
    paths = subprocess.check_output(['nix-store', '-q', '--requisites', *sorted(roots)], text=True).splitlines()
    with (output / 'closure').open('wb') as stream:
        _ = subprocess.run(['nix-store', '--export', *paths], stdout=stream, check=True)


def path(state: Path, commit: str) -> Path:
    return state / PROGRAM / (checked(commit) + '.tar.gz')


def prepare_gate(source: Path) -> None:
    from scripts.build_targets import target_config
    from scripts.lib import conf

    # Read the selected copy before admission. An old tree can lack the key.
    file = source / 'config/style_reader.conf'
    settings = conf.read(file) if file.is_file() else None
    if settings is None or KEY not in settings.keys():
        settings = conf.read_or_repository('style_reader')
    _ = pack(target_config.ssh_target_state_directory('aws'), settings.text(KEY, recover_invalid=False))


def pack(state: Path, commit: str, repo: Path = REPO, *,
         builder: Callable[[Path, Path], None] | None = None) -> Path:
    final = path(state, commit)
    if final.is_file():
        return final
    from scripts.lib import scratch
    from scripts.lib.file_lock import exclusive
    from scripts.lib.python_startup import runtime_test_proof
    from scripts.build_queue.queue_place import QueuePlaceRefused

    if builder is None:
        if runtime_test_proof.within_test_limit() or 'BUILDLOG_LIVE_MEMORY_TRIPWIRE' in os.environ:
            raise ValueError('A test cannot build cargo-style. Supply a fixture pack or a test builder.')
        builder = build
    print(f'Waiting for the cargo-style build for {commit}', file=sys.stderr, flush=True)
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive(final.with_suffix('.lock')):
            if final.is_file():
                return final
            with scratch.temporary_folder('cargo-style') as work:
                return make_pack(work, final, commit, repo, builder)
    except (OSError, subprocess.SubprocessError, QueuePlaceRefused, scratch.ScratchError, tarfile.TarError) as error:
        raise ValueError(f'cargo-style build failed for {commit}: {error}') from error


def make_pack(work: Path, final: Path, commit: str, repo: Path,
              builder: Callable[[Path, Path], None]) -> Path:
    source = work / 'source'
    output = work / 'output'
    output.mkdir()
    git = ['git', '--no-replace-objects', '-C', str(repo)]
    if subprocess.run([*git, 'cat-file', '-e', commit + '^{commit}'], stderr=subprocess.DEVNULL).returncode:
        _ = subprocess.run([*git, 'fetch', '--no-tags', 'origin', commit], check=True)
    archive = work / 'source.tar'
    _ = subprocess.run([*git, 'archive', '--output', archive, commit], check=True)
    with tarfile.open(archive) as tree:
        tree.extractall(source, filter='data')
    builder(source, output)
    export_closure(output)
    temporary = work / final.name
    with tarfile.open(temporary, 'w:gz', compresslevel=1) as bundle:
        for name in (PROGRAM, TICKET, 'closure'):
            bundle.add(output / name, arcname=name)
    pending = final.with_suffix('.partial')
    try:
        _ = shutil.copyfile(temporary, pending)
        return pending.replace(final)
    finally:
        pending.unlink(missing_ok=True)


if __name__ == '__main__':
    from scripts.build_targets import target_config
    from scripts.lib import conf

    print(pack(target_config.ssh_target_state_directory('aws'), conf.read_or_repository('style_reader').text(KEY)))
