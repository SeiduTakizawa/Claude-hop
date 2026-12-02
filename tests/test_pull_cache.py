"""The pull cache: a full pull keeps the fetched sessions per remote, so the
next one transfers and remaps only what changed. What lands in the session
store must be what an uncached pull would put there."""

import json
import os

import pytest

from claude_hop import remap, sync
from claude_hop.remap import encode_path
from claude_hop.transport import Transport
from conftest import local_cfg, make_session, requires_rsync, session_cwd

pytestmark = requires_rsync


def no(_msg):
    return False


def local_out(local, rel, name="s1.jsonl"):
    return local / ".claude" / "projects" / encode_path(f"{local}/{rel}") / name


def cache_of(remote, local):
    return sync.pull_cache_dir(local_cfg(remote).remotes["default"], local)


def spy_remaps(monkeypatch):
    calls = []
    real = remap.remap_file

    def spy(src, out, mapper):
        calls.append(src.name)
        real(src, out, mapper)

    monkeypatch.setattr(remap, "remap_file", spy)
    return calls


def set_mtime(path, seconds, ns=0):
    os.utime(path, ns=(seconds * 10**9 + ns,) * 2)


def test_cache_location_and_key(tmp_path, monkeypatch):
    r = local_cfg(tmp_path / "r").remotes["default"]
    assert sync.pull_cache_dir(r, tmp_path).is_relative_to(tmp_path / ".cache" / "claude-hop")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert sync.pull_cache_dir(r, tmp_path).is_relative_to(tmp_path / "xdg" / "claude-hop")
    renamed = local_cfg(tmp_path / "r", name="other").remotes["other"]
    assert sync.pull_cache_dir(renamed, tmp_path) == sync.pull_cache_dir(r, tmp_path)
    moved = local_cfg(tmp_path / "elsewhere").remotes["default"]
    assert sync.pull_cache_dir(moved, tmp_path) != sync.pull_cache_dir(r, tmp_path)


def test_second_pull_remaps_only_what_changed(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    b = make_session(remote, "work/b")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    calls = spy_remaps(monkeypatch)
    assert sync.pull(cfg, local_home=local, confirm=no).total_files == 0
    assert calls == []
    b.write_text(b.read_text() + "more\n")
    assert sync.pull(cfg, local_home=local, confirm=no).total_files == 1
    assert calls == ["s1.jsonl"]
    assert local_out(local, "work/b").read_text().endswith("more\n")


def test_remote_deletion_leaves_the_local_copy(homes, not_running):
    local, remote = homes
    a = make_session(remote, "work/a")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    a.unlink()
    sync.pull(cfg, local_home=local, confirm=no)
    assert not list((cache_of(remote, local) / "raw").rglob("s1.jsonl"))
    assert local_out(local, "work/a").exists()


def test_locally_deleted_or_older_file_is_restored(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    make_session(remote, "work/b")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    local_out(local, "work/a").unlink()
    old = local_out(local, "work/b")
    old.write_text("from a backup\n")
    set_mtime(old, 1_000_000_000)
    assert sync.pull(cfg, local_home=local, confirm=no).total_files == 2
    assert session_cwd(local_out(local, "work/a")) == f"{local}/work/a"
    assert session_cwd(old) == f"{local}/work/b"


def test_rewrite_within_the_same_second_is_merged(homes, not_running):
    local, remote = homes
    a = make_session(remote, "work/a")
    set_mtime(a, 1_700_000_000)
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    a.write_text(a.read_text() + "appended in the same second\n")
    set_mtime(a, 1_700_000_000)
    assert sync.pull(cfg, local_home=local, confirm=no).total_files == 1
    assert "same second" in local_out(local, "work/a").read_text()


def test_mapping_change_remaps_everything(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    sync.pull(local_cfg(remote), local_home=local, confirm=no)
    calls = spy_remaps(monkeypatch)
    cfg = local_cfg(remote, mappings={f"{local}/elsewhere": f"{remote}/work"})
    sync.pull(cfg, local_home=local, confirm=no)
    assert calls == ["s1.jsonl"]
    assert session_cwd(local_out(local, "elsewhere/a")) == f"{local}/elsewhere/a"


@pytest.mark.parametrize("how", ["dry run", "interrupted"])
def test_unmerged_fetch_is_merged_by_the_next_pull(homes, not_running, monkeypatch, how):
    local, remote = homes
    a = make_session(remote, "work/a")
    set_mtime(a, 1_700_000_000)
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    a.write_text(a.read_text() + "later\n")
    set_mtime(a, 1_700_000_000)  # only its size tells: the cache must remember it is unmerged
    if how == "dry run":
        assert sync.pull(cfg, local_home=local, dry_run=True).total_files == 1
    else:
        real = Transport.rsync

        def fetch_then_die(self, src, dst, **kw):
            real(self, src, dst, **kw)
            raise KeyboardInterrupt

        monkeypatch.setattr(Transport, "rsync", fetch_then_die)
        with pytest.raises(KeyboardInterrupt):
            sync.pull(cfg, local_home=local, confirm=no)
        monkeypatch.setattr(Transport, "rsync", real)
    assert "later" not in local_out(local, "work/a").read_text()
    assert sync.pull(cfg, local_home=local, confirm=no).total_files == 1
    assert "later" in local_out(local, "work/a").read_text()


def test_verbose_still_lists_newer_local_files(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    mine = local_out(local, "work/a")
    mine.write_text(mine.read_text() + "local work\n")
    set_mtime(mine, int(mine.stat().st_mtime) + 5)
    report = sync.pull(cfg, local_home=local, confirm=no, verbose=True)
    assert report.skipped == [f"{mine.parent.name}/s1.jsonl"]
    assert "local work" in mine.read_text()


def test_selected_pull_and_no_cache_leave_the_cache_alone(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, projects=[f"{local}/work/a"], confirm=no)
    sync.pull(cfg, local_home=local, use_cache=False, confirm=no)
    assert local_out(local, "work/a").exists()
    assert not cache_of(remote, local).exists()


def test_concurrent_pull_with_one_cache_is_refused(homes, not_running):
    local, remote = homes
    make_session(remote, "work/a")
    cache = cache_of(remote, local)
    cache.mkdir(parents=True)
    with sync._locked(cache / "lock"), pytest.raises(sync.SyncError, match="another pull"):
        sync.pull(local_cfg(remote), local_home=local, confirm=no)


def test_cache_overlapping_the_session_store_is_refused(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    monkeypatch.setenv("XDG_CACHE_HOME", str(local / ".claude" / "projects"))
    with pytest.raises(sync.SyncError, match="overlaps"):
        sync.pull(local_cfg(remote), local_home=local, confirm=no)


def test_case_clash_on_a_folding_filesystem_skips_the_cache(homes, not_running, monkeypatch):
    local, remote = homes
    make_session(remote, "work/a")
    cfg = local_cfg(remote)
    sync.pull(cfg, local_home=local, confirm=no)
    raw = cache_of(remote, local) / "raw"
    assert raw.is_dir()
    monkeypatch.setattr(sync, "_folds", lambda _d: True)
    listing = Transport.list_projects
    monkeypatch.setattr(
        Transport, "list_projects", lambda self: [*listing(self), "-x-Proj", "-x-proj"]
    )
    make_session(remote, "work/b")
    sync.pull(cfg, local_home=local, confirm=no)
    assert local_out(local, "work/b").exists()
    assert not raw.exists()  # dropped: the next pull starts it afresh


def test_shared_file_of_colliding_projects_comes_from_the_last(homes, not_running):
    local, remote = homes
    first = make_session(remote, "work/a", extra="first\n")
    cfg = local_cfg(remote, mappings={f"{local}/work/a": f"{remote}/zzz"})
    second = make_session(remote, "zzz", extra="second\n")
    set_mtime(first, 1_700_000_100)  # newer, but not the winner: as without a cache
    set_mtime(second, 1_700_000_000)
    for _ in range(2):
        sync.pull(cfg, local_home=local, confirm=no, force=True)
        assert json.loads(local_out(local, "work/a").read_text().splitlines()[0])
        assert local_out(local, "work/a").read_text().endswith("second\n")
