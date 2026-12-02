"""Push/pull orchestration and the safety invariants.

Invariants enforced here, not in the CLI:
- ``~/.claude/projects`` is never mutated in place — remapping happens in a
  staging temp dir, and the only writes to real session dirs go through
  ``rsync -u`` (newer file wins, never deletes). The pull cache, a private
  copy of the remote's sessions, is the only thing mirrored with ``--delete``.
- Refuse to sync while Claude Code is running (it flushes sessions to disk
  on exit), unless ``force=True``.
- The first pull that would merge into existing local sessions offers a
  tarball backup first (via the ``confirm`` callback).
"""

from __future__ import annotations

import difflib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from claude_hop.config import Config, Remote, resolve_remote
from claude_hop.projects import (
    GitState,
    OutsideReport,
    cluster_prefixes,
    find_outside_home,
    git_warnings,
)
from claude_hop.remap import REMAP_FORMAT, PathMapper, encode_path, remap_file, remap_tree
from claude_hop.transport import Transport

_PULL_MARKER = ".claude-hop-pulled"

RUNNING_MSG = (
    "Claude Code appears to be running — it flushes sessions to disk on exit, "
    "so the latest work would be missed. Quit it first, or pass --force."
)


class SyncError(Exception):
    """A sync could not proceed."""


def claude_running() -> bool:
    """Best-effort check for a running `claude` CLI process."""
    try:
        out = subprocess.run(
            ["pgrep", "-fl", "claude"], capture_output=True, text=True
        ).stdout
    except FileNotFoundError:
        return False
    return any(
        re.search(r"(^|/)claude(\s|$)", line.split(maxsplit=1)[-1])
        for line in out.splitlines()
    )


@dataclass
class ChangeSummary:
    new: int = 0
    updated: int = 0


@dataclass
class SyncReport:
    changes: list[str]  # rsync --itemize-changes lines
    dry_run: bool
    backup: Path | None = None
    skipped: list[str] = field(default_factory=list)  # dest was newer (--verbose)
    git: list[tuple[str, GitState]] = field(default_factory=list)  # advisory
    summary: dict[str, ChangeSummary] = field(init=False)

    def __post_init__(self) -> None:
        self.summary = summarize_changes(self.changes)

    @property
    def total_files(self) -> int:
        return sum(s.new + s.updated for s in self.summary.values())


def summarize_changes(changes: list[str]) -> dict[str, ChangeSummary]:
    """Group rsync itemized file changes by top-level project directory."""
    per_project: dict[str, ChangeSummary] = {}
    for line in changes:
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            continue
        flags, path = parts
        if len(flags) < 2 or flags[1] != "f":  # only files, not dirs/links
            continue
        project = path.split("/", 1)[0]
        summary = per_project.setdefault(project, ChangeSummary())
        if "+" in flags:  # e.g. ">f+++++++++" = file did not exist on target
            summary.new += 1
        else:
            summary.updated += 1
    return per_project


def pull_cache_dir(remote: Remote, local_home: Path) -> Path:
    """Where full pulls from ``remote`` keep its sessions between runs.
    Keyed by host and home, so renaming a remote keeps its cache and
    pointing it at another machine never reuses the old one. Deleting it
    is always safe: the next pull fetches everything again."""
    base = os.environ.get("XDG_CACHE_HOME", "")
    if not os.path.isabs(base):  # the XDG spec says to ignore relative values
        base = str(local_home / ".cache")
    key = hashlib.sha256(f"{remote.host}\0{remote.home}".encode()).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", remote.host or "local")
    return Path(base) / "claude-hop" / "pull" / f"{safe}-{key}"


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError(f"another pull is using {path.parent}; wait for it") from None
        yield


def _folds(directory: Path) -> bool:
    """Whether names in ``directory`` that differ only in case collide."""
    with tempfile.NamedTemporaryFile(prefix="Case-Probe-", dir=directory) as probe:
        return os.path.exists(os.path.join(directory, os.path.basename(probe.name).swapcase()))


def _clash(paths: Iterable[str]) -> bool:
    """Whether two of ``paths`` differ only in case or Unicode form."""
    distinct = set(paths)
    return len({unicodedata.normalize("NFD", p).casefold() for p in distinct}) < len(distinct)


def _open_cache(
    stack: ExitStack,
    remote: Remote,
    local_home: Path,
    transport: Transport,
    mapper: PathMapper,
) -> Path | None:
    """Lock and return the pull cache for ``remote``, or None when its
    filesystem can't hold the remote's tree: a ``--delete`` mirror of dirs
    that differ only in case would keep dropping one side's files."""
    cache = pull_cache_dir(remote, local_home)
    dest = _projects_dir(local_home)
    cache.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    raw, live = (cache / "raw").resolve(), dest.resolve()
    if raw.is_relative_to(live) or live.is_relative_to(raw):
        raise SyncError(f"the pull cache {cache} overlaps the session store {dest}")
    stack.enter_context(_locked(cache / "lock"))
    for leftover in cache.glob("claude-hop-*"):  # staging of an interrupted pull
        shutil.rmtree(leftover, ignore_errors=True)
    if _folds(cache):
        paths = transport.list_projects()
        if raw.is_dir():  # an old spelling on disk counts: rsync would keep it
            paths += [str(p.relative_to(raw)) for p in raw.rglob("*")]

        def mapped(p: str) -> str:
            project, sep, rest = p.partition("/")
            return mapper.remap_dirname(project) + sep + rest

        if _clash(paths) or _clash({mapped(p) for p in paths}):
            shutil.rmtree(raw, ignore_errors=True)
            return None
    return cache


def _merge_filter(
    cache: Path, mapper: PathMapper, raw: Path, staging: Path, dest: Path, verbose: bool
) -> tuple[Callable[[Path, Path], bool], Callable[[], None]]:
    """Which cached files a pull has to stage, and how to record a merge.

    Staging everything and letting ``rsync -u`` pick is always right, just
    slow. A file is left out only when rsync would skip it anyway: the
    local copy is newer (to the second, as rsync compares), or it has the
    same mtime and the cached file and the mappings are the ones the last
    completed merge saw, so the local copy already is its remapped form.
    """
    record = cache / "merged.json"
    fingerprint = {"format": REMAP_FORMAT, "pairs": [list(p) for p in mapper.pairs]}
    merged: dict | None = None
    try:
        state = json.loads(record.read_text())
        if state["mapper"] == fingerprint and isinstance(state["files"], dict):
            merged = state["files"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    seen: dict[str, list[int]] = {}

    def wanted(src: Path, out: Path) -> bool:
        s = src.stat()
        rel = str(src.relative_to(raw))
        seen[rel] = [s.st_size, s.st_mtime_ns]
        if merged is None:
            return True
        try:
            d = os.lstat(dest / out.relative_to(staging))
        except OSError:
            return True
        if not stat.S_ISREG(d.st_mode):
            return True
        ours, theirs = d.st_mtime_ns // 10**9, s.st_mtime_ns // 10**9
        if ours > theirs:
            return verbose  # rsync -u keeps the local copy; staged only to list it
        return ours < theirs or merged.get(rel) != seen[rel]

    def save() -> None:
        tmp = record.with_name(record.name + ".tmp")
        tmp.write_text(json.dumps({"mapper": fingerprint, "files": seen}))
        os.replace(tmp, record)

    return wanted, save


def _noop(_msg: str) -> None:
    pass


def _outside_home_error(
    report: OutsideReport, remote: Remote, local_home: Path, *, pull: bool
) -> SyncError:
    """Refusal message with a ready-to-paste mapping snippet built from
    VALIDATED paths only; unvalidated projects are listed, never suggested."""
    verb = "pull" if pull else "push"
    lines = [
        f"{len(report.names)} project(s) are outside the home directory — "
        f"the generic home remap can't place them for {remote.name!r}:"
    ]
    for name in sorted(report.validated):
        lines.append(f"  {name}")
    for name in report.undetermined:
        lines.append(f"  {name}  (path could not be determined)")
    for name in report.ambiguous:
        lines.append(f"  {name}  (session cwd doesn't match the directory name — resolve manually)")
    if report.validated:
        lines += ["", "add a mapping, e.g.:", ""]
        lines.append(f"[remotes.{remote.name}.mappings]")
        for prefix in cluster_prefixes(report.validated.values()):
            base = os.path.basename(prefix)
            if pull:  # validated paths are remote-side: map a local prefix to them
                lines.append(f'"{str(local_home).rstrip("/")}/{base}" = "{prefix}"')
            else:  # validated paths are local: land them under the remote home
                lines.append(f'"{prefix}" = "{remote.home.rstrip("/")}/{base}"')
        lines.append("")
    lines.append(f"or re-run with --force to {verb} them unchanged.")
    return SyncError("\n".join(lines))


def _skipped_newer(transport: Transport, src: str, dst: str) -> list[str]:
    """Files a just-finished -u merge skipped because dst was newer.

    Run AFTER the real transfer: a dry-run with the same flags minus -u
    would now transfer exactly the files -u refused (everything else was
    just synced and compares equal)."""
    skipped = []
    for line in transport.rsync(src, dst, dry_run=True, newer_wins=False):
        parts = line.split(maxsplit=1)
        if len(parts) == 2 and len(parts[0]) >= 2 and parts[0][1] == "f":
            skipped.append(parts[1])
    return skipped


def _projects_dir(local_home: Path) -> Path:
    return local_home / ".claude" / "projects"


def resolve_projects(selectors: Sequence[str]) -> list[str]:
    """Turn CLI project selectors into encoded project directory names.

    A selector starting with "-" is an encoded name as shown by ``status``;
    anything else is a filesystem path. Relative paths resolve against the
    current directory; symlinks are kept as typed, because Claude Code keys
    sessions by the literal cwd. Order is preserved, duplicates dropped.
    """
    names: dict[str, None] = {}
    for sel in selectors:
        sel = sel.strip()
        if not sel:
            continue
        if sel.startswith("-"):
            names.setdefault(sel)
            continue
        path = sel if os.path.isabs(sel) else os.path.join(os.getcwd(), sel)
        names.setdefault(encode_path(os.path.normpath(path)))
    return list(names)


def _unknown_projects_error(missing: list[str], known: set[str]) -> SyncError:
    parts = []
    for name in missing:
        close = difflib.get_close_matches(name, known, n=1)
        parts.append(name + (f" (did you mean {close[0]}?)" if close else ""))
    return SyncError(
        "unknown local project(s): " + "; ".join(parts) + " — run claude-hop status for the list"
    )


def push(
    cfg: Config,
    *,
    remote: str | None = None,
    local_home: str | Path | None = None,
    projects: Sequence[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
    verbose: bool = False,
    check_git: bool = False,
    log: Callable[[str], None] = _noop,
) -> SyncReport:
    """Remap local sessions into a staging dir and merge them onto the remote.

    ``remote`` names the target (resolved via config.resolve_remote).
    ``projects`` limits the push to the selected projects (paths or encoded
    names); the optional [sync] extras are skipped when a selection is given.
    """
    target = resolve_remote(cfg, remote)
    local_home = Path(local_home) if local_home else Path.home()
    src = _projects_dir(local_home)
    if not src.is_dir() or not any(src.iterdir()):
        raise SyncError(f"no local sessions at {src}")
    only: set[str] | None = None
    if projects:
        only = set(resolve_projects(projects))
        known = {p.name for p in src.iterdir() if p.is_dir()}
        missing = sorted(only - known)
        if missing:
            raise _unknown_projects_error(missing, known)
    if not force and claude_running():
        raise SyncError(RUNNING_MSG)
    mapper = PathMapper.for_push(local_home, target.home, cfg.merged_mappings(target.name))
    if not force:
        outside = find_outside_home(src, local_home, mapper, only)
        if outside:
            raise _outside_home_error(outside, target, local_home, pull=False)
    transport = Transport(target.host, target.home)
    with tempfile.TemporaryDirectory(prefix="claude-hop-") as tmp:
        staging = Path(tmp) / "projects"
        log("remapping sessions into staging…")
        remap_tree(src, staging, mapper, only=only)
        if not dry_run:
            transport.ensure_remote_projects()
        log("syncing to remote…")
        changes = transport.rsync(
            f"{staging}/", transport.remote_projects_arg + "/", dry_run=dry_run
        )
        skipped: list[str] = []
        if verbose and not dry_run:
            skipped = _skipped_newer(transport, f"{staging}/", transport.remote_projects_arg + "/")
        if only is None:
            changes += _push_extras(cfg, transport, local_home, mapper, Path(tmp), dry_run, log)
    git_notes: list[tuple[str, GitState]] = []
    if check_git and not dry_run:
        git_notes = git_warnings(src, only)
    return SyncReport(changes=changes, dry_run=dry_run, skipped=skipped, git=git_notes)


def pull(
    cfg: Config,
    *,
    remote: str | None = None,
    local_home: str | Path | None = None,
    projects: Sequence[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
    verbose: bool = False,
    use_cache: bool = True,
    confirm: Callable[[str], bool] = lambda _msg: True,
    log: Callable[[str], None] = _noop,
) -> SyncReport:
    """Fetch remote sessions, remap them for this machine, and merge them in.

    ``remote`` names the source (resolved via config.resolve_remote).
    ``projects`` limits the pull to the selected projects, named by their
    *local* path or encoded name — the selector is translated through the
    mapping and matched against the remote's project list, so a project
    that doesn't exist locally yet is valid. The [sync] extras are skipped
    when a selection is given.

    A pull of everything keeps the fetched sessions in a per-remote cache
    (``pull_cache_dir``), so the next one transfers and remaps only what
    changed; ``use_cache=False``, a selection, or a cache that can't hold
    the remote's tree all mean a full fetch into a temp dir. A dry run
    updates the cache too; it writes nothing to the session store.
    """
    target = resolve_remote(cfg, remote)
    mappings = cfg.merged_mappings(target.name)
    local_home = Path(local_home) if local_home else Path.home()
    dest = _projects_dir(local_home)
    if not force and claude_running():
        raise SyncError(RUNNING_MSG)
    transport = Transport(target.host, target.home)
    remote_names: list[str] | None = None
    if projects:
        push_mapper = PathMapper.for_push(local_home, target.home, mappings)
        remote_names = list(
            dict.fromkeys(push_mapper.remap_dirname(n) for n in resolve_projects(projects))
        )
        missing = [
            n
            for n in remote_names
            if not transport.remote_exists(f"{transport.remote_projects}/{n}")
        ]
        if missing:
            raise SyncError("not found on the remote: " + ", ".join(missing))
    elif not transport.remote_projects_exists():
        raise SyncError(f"no sessions on the remote ({transport.remote_projects} is missing)")
    mapper = PathMapper.for_pull(local_home, target.home, mappings)
    backup: Path | None = None
    with ExitStack() as stack:
        cache = None
        if use_cache and remote_names is None:
            cache = _open_cache(stack, target, local_home, transport, mapper)
        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="claude-hop-", dir=cache))
        raw = cache / "raw" if cache else Path(tmp) / "raw"
        staging = Path(tmp) / "projects"
        raw.mkdir(exist_ok=True)
        log("fetching remote sessions…")
        if remote_names is None:
            transport.rsync(
                transport.remote_projects_arg + "/", f"{raw}/", mirror=cache is not None
            )
        else:
            for name in remote_names:
                project = raw / name
                project.mkdir(parents=True, exist_ok=True)
                transport.rsync(
                    transport.remote_arg(f"{transport.remote_projects}/{name}") + "/",
                    f"{project}/",
                )
        if not force:
            outside = find_outside_home(raw, local_home, mapper)
            if outside:
                raise _outside_home_error(outside, target, local_home, pull=True)
        log("remapping paths…")
        wanted = merged = None
        if cache:
            wanted, merged = _merge_filter(cache, mapper, raw, staging, dest, verbose)
        remap_tree(raw, staging, mapper, wanted=wanted)

        marker = local_home / ".claude" / _PULL_MARKER
        first_pull = not marker.exists()
        if (
            not dry_run
            and first_pull
            and dest.is_dir()
            and any(dest.iterdir())
            and confirm(f"First pull into existing sessions at {dest} — back them up first?")
        ):
            log("backing up local sessions…")
            backup = _make_backup(dest, local_home)

        if not dry_run:
            dest.mkdir(parents=True, exist_ok=True)
        log("merging into local sessions…")
        changes = transport.rsync(f"{staging}/", f"{dest}/", dry_run=dry_run)
        skipped: list[str] = []
        if verbose and not dry_run:
            skipped = _skipped_newer(transport, f"{staging}/", f"{dest}/")
        if remote_names is None:
            changes += _pull_extras(cfg, transport, local_home, mapper, Path(tmp), dry_run, log)
        if not dry_run:
            if merged:
                merged()
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
    return SyncReport(changes=changes, dry_run=dry_run, backup=backup, skipped=skipped)


def _relabel(lines: list[str], prefix: str) -> list[str]:
    """Prefix itemized rsync paths so summaries group them sensibly."""
    out = []
    for line in lines:
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            out.append(f"{parts[0]} {prefix}/{parts[1]}")
    return out


def _push_extras(
    cfg: Config,
    transport: Transport,
    local_home: Path,
    mapper: PathMapper,
    tmp: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> list[str]:
    """Optional [sync] items: history (remapped) and agents/skills (verbatim)."""
    changes: list[str] = []
    claude_dir = local_home / ".claude"
    history = claude_dir / "history.jsonl"
    if cfg.include_history and history.is_file():
        log("syncing history…")
        staged = tmp / "history.jsonl"
        remap_file(history, staged, mapper)
        changes += transport.rsync(
            str(staged),
            transport.remote_arg(transport.remote_claude_path("history.jsonl")),
            dry_run=dry_run,
        )
    for flag, name in ((cfg.include_agents, "agents"), (cfg.include_skills, "skills")):
        src = claude_dir / name
        if flag and src.is_dir():
            log(f"syncing {name}…")
            changes += _relabel(
                transport.rsync(
                    f"{src}/",
                    transport.remote_arg(transport.remote_claude_path(name)) + "/",
                    dry_run=dry_run,
                ),
                name,
            )
    return changes


def _pull_extras(
    cfg: Config,
    transport: Transport,
    local_home: Path,
    mapper: PathMapper,
    tmp: Path,
    dry_run: bool,
    log: Callable[[str], None],
) -> list[str]:
    changes: list[str] = []
    claude_dir = local_home / ".claude"
    remote_history = transport.remote_claude_path("history.jsonl")
    if cfg.include_history and transport.remote_exists(remote_history):
        log("fetching history…")
        raw = tmp / "history.raw.jsonl"
        staged = tmp / "history.jsonl"
        transport.rsync(transport.remote_arg(remote_history), str(raw))
        remap_file(raw, staged, mapper)
        if not dry_run:
            claude_dir.mkdir(parents=True, exist_ok=True)
        changes += transport.rsync(
            str(staged), str(claude_dir / "history.jsonl"), dry_run=dry_run
        )
    for flag, name in ((cfg.include_agents, "agents"), (cfg.include_skills, "skills")):
        remote_dir = transport.remote_claude_path(name)
        if flag and transport.remote_exists(remote_dir):
            log(f"fetching {name}…")
            changes += _relabel(
                transport.rsync(
                    transport.remote_arg(remote_dir) + "/",
                    f"{claude_dir / name}/",
                    dry_run=dry_run,
                ),
                name,
            )
    return changes


def _make_backup(projects: Path, local_home: Path) -> Path:
    backups = local_home / ".claude" / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = backups / f"claude-hop-projects-{stamp}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        tar.add(projects, arcname="projects")
    return path
