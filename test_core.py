#!/usr/bin/env python3
"""Non-interactive self-test for scp_select core logic (no SSH server needed)."""
import os
import sys
import tempfile
import shutil
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import scp_select as S


class FakeSFTP:
    def __init__(self, tree):
        self.tree = tree  # dict path -> True(file) or dict(dir)

    def stat(self, path):
        class A:
            st_size = 123
        return A()


class FakeRemote:
    """Mimics the remote listing/stat for plan_pull using a nested in-memory tree.
    Tree shape: {name: True (file) | dict (subdir)}, rooted at '/'."""

    def __init__(self, tree):
        self.tree = tree
        self.sftp = FakeSFTP(tree)

    def _resolve(self, path):
        if path in ("/", ""):
            return self.tree
        node = self.tree
        for part in [p for p in path.split("/") if p]:
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node

    def is_dir(self, path):
        return isinstance(self._resolve(path), dict)

    def listdir(self, path):
        out = []
        if path not in ("/", ""):
            out.append(S.Entry(name="..", is_dir=True, size=0,
                               path=os.path.dirname(path.rstrip("/")) or "/"))
        node = self._resolve(path)
        if isinstance(node, dict):
            for name, val in sorted(node.items()):
                is_dir = isinstance(val, dict)
                out.append(S.Entry(name=name, is_dir=is_dir, size=0 if is_dir else 50,
                                   path=S.posix_join(path, name)))
        return out


def test_human_size():
    assert S.human_size(0) == "0B"
    assert S.human_size(512) == "512B"
    assert S.human_size(2048) == "2.0K"
    assert S.human_size(1048576) == "1.0M"
    assert S.human_size(1073741824) == "1.0G"
    print("ok  human_size")


def test_config_roundtrip(tmp_path):
    cfg_dir = tmp_path / ".config" / "scp-select"
    cfg_file = cfg_dir / "projects.json"
    S.CONFIG_DIR = cfg_dir
    S.CONFIG_FILE = cfg_file
    cfg = S.load_config()
    assert cfg["projects"] == []
    p = S.Project(name="demo", host="user@1.2.3.4", port=2222,
                  local_dir="/tmp/local", remote_dir="/var/www", use_agent=True)
    cfg["projects"].append(S.project_to_dict(p))
    S.save_config(cfg)
    cfg2 = S.load_config()
    assert len(cfg2["projects"]) == 1
    p2 = S.project_from_dict(cfg2["projects"][0])
    assert p2.name == "demo"
    assert p2.host == "user@1.2.3.4"
    assert p2.port == 2222
    assert p2.local_dir == "/tmp/local"
    assert p2.remote_dir == "/var/www"
    print("ok  config roundtrip")


def test_local_list(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("world")
    entries = S.local_list(str(tmp_path))
    names = {e.name for e in entries}
    assert "a.txt" in names
    assert "sub" in names
    sub = next(e for e in entries if e.name == "sub")
    assert sub.is_dir is True
    a = next(e for e in entries if e.name == "a.txt")
    assert a.is_dir is False and a.size == 5
    print("ok  local_list")


def test_plan_push(tmp_path):
    root = tmp_path / "src"
    (root / "d1").mkdir(parents=True)
    (root / "d1" / "x.txt").write_text("xxxxx")
    (root / "d1" / "d2").mkdir()
    (root / "d1" / "d2" / "y.txt").write_text("yy")
    (root / "top.txt").write_text("t")
    files, dirs = S.plan_push([str(root / "d1"), str(root / "top.txt")], "/remote", None)
    rpaths = {rp for _, rp, _ in files}
    assert "/remote/d1/x.txt" in rpaths
    assert "/remote/d1/d2/y.txt" in rpaths
    assert "/remote/top.txt" in rpaths
    assert "/remote/d1" in dirs
    assert "/remote/d1/d2" in dirs
    total = sum(s for _, _, s in files)
    assert total == 5 + 2 + 1
    print("ok  plan_push (recursive, dirs + files)")


def test_plan_pull(tmp_path):
    tree = {
        "srv": {
            "app": {
                "main.py": True,
                "lib": {"util.py": True},
            },
            "readme.md": True,
        }
    }
    fr = FakeRemote(tree)
    files, dirs = S.plan_pull(["/srv/app", "/srv/readme.md"], str(tmp_path / "dst"), fr)
    lpaths = {lp for _, lp, _ in files}
    assert (str(tmp_path / "dst" / "app" / "main.py")) in lpaths
    assert (str(tmp_path / "dst" / "app" / "lib" / "util.py")) in lpaths
    assert (str(tmp_path / "dst" / "readme.md")) in lpaths
    assert (str(tmp_path / "dst" / "app")) in dirs
    assert (str(tmp_path / "dst" / "app" / "lib")) in dirs
    print("ok  plan_pull (recursive, dirs + files)")


def test_do_pull_writes_files(tmp_path):
    # Build a real local source tree, push it into an in-memory remote is not trivial;
    # instead test do_pull by faking sftp.get to copy from a real source.
    src = tmp_path / "src"
    (src / "a").mkdir(parents=True)
    (src / "a" / "f.txt").write_text("payload")
    tree = {"r": {"a": {"f.txt": True}}}

    class SFTPGet(FakeSFTP):
        def get(self, rp, lp, callback=None):
            # map remote path back to local source for the test
            local_src = str(src) + rp[len("/r"):]
            shutil.copyfile(local_src, lp)
            if callback:
                callback(os.path.getsize(local_src), os.path.getsize(local_src))

    class R(FakeRemote):
        pass
    r = R(tree)
    r.sftp = SFTPGet(tree)
    files, dirs = S.plan_pull(["/r/a"], str(tmp_path / "dst"), r)
    prog = S.TransferProgress(sum(s for _, _, s in files), len(files), None)
    S.do_pull(r, files, dirs, prog)
    out = tmp_path / "dst" / "a" / "f.txt"
    assert out.read_text() == "payload"
    assert prog.done_files == 1
    print("ok  do_pull writes files + progress")


def test_posix_dirname_basename():
    assert S.posix_dirname("/") == "/"
    assert S.posix_dirname("") == "/"
    assert S.posix_dirname("/var") == "/"
    assert S.posix_dirname("/var/log") == "/var"
    assert S.posix_dirname("/var/log/") == "/var"
    assert S.posix_dirname("relative") == "/"
    assert S.posix_basename("") == ""
    assert S.posix_basename("/") == ""
    assert S.posix_basename("/var") == "var"
    assert S.posix_basename("/var/log") == "log"
    assert S.posix_basename("/var/log/") == "log"
    print("ok  posix_dirname / posix_basename")


def test_local_suggest(tmp_path):
    sub = tmp_path / "suggest_test"
    sub.mkdir()
    (sub / "alpha.txt").write_text("x")
    (sub / "alpha_dir").mkdir()
    (sub / "beta.txt").write_text("y")
    base = str(sub)
    # prefix filter
    res = S.local_suggest(base + "/al")
    names = [os.path.basename(r.rstrip(os.sep)) for r in res]
    assert "alpha.txt" in names and "alpha_dir" in names and "beta.txt" not in names
    # directories get a trailing separator so you can drill in
    assert any(r.endswith(os.sep) for r in res)
    # trailing slash -> list contents of that dir, empty prefix
    res2 = S.local_suggest(base + os.sep)
    assert len(res2) == 3
    # nonexistent parent -> no crash, empty list
    assert S.local_suggest("/no/such/parent/xyz") == []
    print("ok  local_suggest (prefix filter, dir trailing sep, missing parent)")


def test_remote_suggest():
    tree = {
        "srv": {
            "app": {"main.py": True, "config.yml": True},
            "archive": True,
            "readme.md": True,
        }
    }
    fr = FakeRemote(tree)
    suggest = S.remote_suggest(fr)

    def base_name(r):
        return r.rstrip("/").rsplit("/", 1)[-1]

    # list /srv entries
    res = suggest("/srv/")
    names = [base_name(r) for r in res]
    assert "app" in names and "archive" in names and "readme.md" in names
    # dirs carry trailing slash
    assert any(r.endswith("/") for r in res)
    # prefix filter on /srv/a
    res2 = suggest("/srv/a")
    basenames = {base_name(r) for r in res2}
    assert "app" in basenames and "archive" in basenames
    assert [base_name(r) for r in res2[:2]] == ["app", "archive"]
    # drill into a subdir with trailing slash
    res3 = suggest("/srv/app/")
    inner = {base_name(r) for r in res3}
    assert "main.py" in inner and "config.yml" in inner
    # empty input lists root
    assert isinstance(suggest(""), list)
    print("ok  remote_suggest (prefix filter, drill-in, trailing slash, root)")



def test_fuzzy_score_and_pane_sorting(tmp_path):
    assert S.fuzzy_score("app", "application.py") < S.fuzzy_score("app", "a-p-p.log")
    assert S.fuzzy_score("cfg", "project_config.yml") is not None
    assert S.fuzzy_score("xyz", "config.yml") is None

    remote = FakeRemote({"temp": {"GSI-49": {}, "gsi-49": {}, "gsi-49b": {}}})
    pane = S.Pane("remote", "/temp", remote=remote)
    assert [e.name for e in pane.view] == ["..", "GSI-49", "gsi-49", "gsi-49b"]
    pane.filter = "gsi-49"
    for mode in ("name", "type", "size", "modified"):
        pane.sort_mode = mode
        pane.apply_filter()
        assert [e.name for e in pane.view] == ["GSI-49", "gsi-49", "gsi-49b"]

    root = tmp_path / "sorting"
    root.mkdir()
    (root / "dir").mkdir()
    (root / "small.txt").write_text("x")
    (root / "large.bin").write_bytes(b"x" * 20)
    pane = S.Pane("local", str(root))
    assert [e.name for e in pane.view[1:]] == ["dir", "large.bin", "small.txt"]
    pane.cycle_sort()  # type
    assert pane.sort_mode == "type"
    pane.cycle_sort()  # size
    assert [e.name for e in pane.view[1:]] == ["dir", "small.txt", "large.bin"]
    pane.filter = "lbn"
    pane.apply_filter()
    assert [e.name for e in pane.view] == ["large.bin"]

    class Keys:
        def __init__(self, values):
            self.values = iter(values)

        def getch(self):
            return next(self.values)

    snapshots = []
    pane.filter = ""
    accepted = S.live_fuzzy_filter(
        Keys([ord("l"), ord("b"), ord("n"), 10]),
        pane,
        lambda help_text: snapshots.append([e.name for e in pane.view]),
    )
    assert accepted and pane.filter == "lbn"
    assert snapshots[-1] == ["large.bin"]

    restored = S.live_fuzzy_filter(Keys([ord("x"), 27]), pane, lambda help_text: None)
    assert not restored and pane.filter == "lbn"
    assert [e.name for e in pane.view] == ["large.bin"]
    print("ok  fuzzy ranking, live filtering + independent pane sorting")



def test_rename_helpers(tmp_path):
    src = tmp_path / "old.txt"
    src.write_text("payload")
    renamed = S.local_rename(str(src), "new.txt")
    assert renamed == str(tmp_path / "new.txt")
    assert not src.exists()
    assert (tmp_path / "new.txt").read_text() == "payload"

    conflict = tmp_path / "conflict.txt"
    conflict.write_text("x")
    try:
        S.local_rename(str(tmp_path / "new.txt"), "conflict.txt")
    except FileExistsError:
        pass
    else:
        raise AssertionError("rename overwrite was allowed")

    assert S.validate_rename_name("  final.txt  ") == "final.txt"
    for invalid in ("", ".", "..", "sub/name", "bad\0name"):
        try:
            S.validate_rename_name(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid rename accepted: {invalid!r}")
    print("ok  local rename helpers + validation")


def test_remote_rename_and_selected_path_update():
    class RenameSFTP:
        def __init__(self):
            self.paths = {"/srv/old.txt"}
            self.renames = []

        def stat(self, path):
            if path in self.paths:
                return object()
            raise IOError("missing")

        def rename(self, old, new):
            self.renames.append((old, new))
            self.paths.remove(old)
            self.paths.add(new)

    remote = S.Remote.__new__(S.Remote)
    remote.sftp = RenameSFTP()
    new_path = remote.rename("/srv/old.txt", "new.txt")
    assert new_path == "/srv/new.txt"
    assert remote.sftp.renames == [("/srv/old.txt", "/srv/new.txt")]

    try:
        remote.rename("/srv/new.txt", "new.txt")
    except FileExistsError:
        pass
    else:
        raise AssertionError("remote rename overwrite was allowed")

    pane = S.Pane.__new__(S.Pane)
    pane.selected = {"/srv/new.txt", "/srv/keep.txt"}
    pane.replace_selected("/srv/new.txt", "/srv/final.txt")
    assert pane.selected == {"/srv/final.txt", "/srv/keep.txt"}
    print("ok  remote rename + selected path update")


def test_pane_select_all_and_clear_ignores_parent_and_filter():
    pane = S.Pane.__new__(S.Pane)
    pane.entries = [
        S.Entry(name="..", is_dir=True, size=0, path="/parent"),
        S.Entry(name="visible.txt", is_dir=False, size=1, path="/project/visible.txt"),
        S.Entry(name="hidden.txt", is_dir=False, size=1, path="/project/hidden.txt"),
    ]
    pane.view = [pane.entries[1]]  # A fuzzy filter only exposes one entry.
    pane.selected = {"/another/already-selected.txt"}
    pane.select_all()
    assert pane.selected == {
        "/another/already-selected.txt", "/project/visible.txt", "/project/hidden.txt",
    }
    pane.clear_selection()
    assert pane.selected == set()
    print("ok  pane select all + clear selection")

def test_config_recovery_and_validation(tmp_path):
    cfg_dir = tmp_path / "secure-config"
    S.CONFIG_DIR = cfg_dir
    S.CONFIG_FILE = cfg_dir / "projects.json"
    cfg_dir.mkdir()
    S.CONFIG_FILE.write_text("{broken")
    cfg = S.load_config()
    assert cfg == {"projects": []}
    assert S.CONFIG_WARNING
    assert list(cfg_dir.glob("projects.json.corrupt-*"))
    S.save_config(cfg)
    assert (S.CONFIG_FILE.stat().st_mode & 0o777) == 0o600

    valid = S.Project(name="demo", host="user@example.com", local_dir=str(tmp_path),
                      remote_dir="/srv")
    assert S.validate_project(valid) == []
    valid.port = 70000
    assert "Port" in S.validate_project(valid)[0]
    print("ok  config recovery, permissions + project validation")


def test_transfer_results_conflicts_and_cleanup(tmp_path):
    class PushSFTP:
        def __init__(self):
            self.puts = []

        def mkdir(self, path):
            pass

        def put(self, lp, rp, callback=None):
            if rp.endswith("bad.txt"):
                raise IOError("denied")
            self.puts.append(rp)
            if callback:
                callback(1, 1)

    remote = type("R", (), {})()
    remote.sftp = PushSFTP()
    progress = S.TransferProgress(2, 2, None)
    result = S.do_push(remote, [("good.txt", "/r/good.txt", 1),
                                ("bad.txt", "/r/bad.txt", 1)], [], progress)
    assert result.completed == 1 and result.failed == 1
    assert progress.done_files == 1

    remote.exists = lambda path: path.endswith("good.txt")
    conflicts = S.transfer_conflicts(
        "push", remote, [("good.txt", "/r/good.txt", 1), ("new.txt", "/r/new.txt", 1)]
    )
    assert conflicts == ["/r/good.txt"]

    class FailingGet:
        def get(self, rp, lp, callback=None):
            Path(lp).write_text("partial")
            raise IOError("connection lost")

    remote.sftp = FailingGet()
    out = tmp_path / "failed.txt"
    progress = S.TransferProgress(10, 1, None)
    result = S.do_pull(remote, [("/r/failed.txt", str(out), 10)], [], progress)
    assert result.failed == 1 and not out.exists()
    assert not Path(str(out) + ".scp-select.part").exists()
    print("ok  transfer results, conflicts + partial cleanup")


def test_do_transfer_propagates_result():
    original_plan_push = S.plan_push
    original_plan_pull = S.plan_pull
    original_conflicts = S.transfer_conflicts
    original_confirm = S.confirm_dialog
    original_run_transfer = S.run_transfer
    original_do_push = S.do_push
    original_do_pull = S.do_pull
    try:
        S.plan_push = lambda paths, base, remote: ([("local", "/remote/file", 1)], [])
        S.plan_pull = lambda paths, base, remote: ([("/remote/file", "local", 1)], [])
        S.transfer_conflicts = lambda direction, remote, files: []
        S.confirm_dialog = lambda stdscr, prompt: True
        S.run_transfer = lambda stdscr, title, total, count, work: type(
            "CompletedTransfer", (), {"result": work(object())}
        )()
        S.do_push = lambda remote, files, dirs, progress: S.TransferResult(completed=1)
        S.do_pull = lambda remote, files, dirs, progress: S.TransferResult(completed=1)

        for direction in ("push", "pull"):
            local = type("Pane", (), {"selected": {"local"}, "path": "/local"})()
            remote = type("Pane", (), {"selected": {"/remote/file"}, "path": "/remote"})()
            project = type("Project", (), {"host": "example.com"})()
            status = S._do_transfer(None, project, object(), local, remote, direction)
            source = local if direction == "push" else remote
            assert status == "Done: 1 file(s) transferred."
            assert source.selected == set()
    finally:
        S.plan_push = original_plan_push
        S.plan_pull = original_plan_pull
        S.transfer_conflicts = original_conflicts
        S.confirm_dialog = original_confirm
        S.run_transfer = original_run_transfer
        S.do_push = original_do_push
        S.do_pull = original_do_pull
    print("ok  transfer callback propagates result")


def test_selected_items_screen_deselects_any_path():
    class Screen:
        def __init__(self, keys):
            self.keys = iter(keys)
            self.lines = []

        def getmaxyx(self):
            return 12, 80

        def erase(self):
            pass

        def addstr(self, y, x, text, attr=0):
            self.lines.append(text)

        def refresh(self):
            pass

        def getch(self):
            return next(self.keys)

    pane = type("Pane", (), {
        "kind": "local",
        "selected": {"/project/a.txt", "/project/sub/b.txt", "/project/z.txt"},
    })()
    screen = Screen([S.curses.KEY_DOWN, ord(' '), ord('v')])
    S.selected_items_screen(screen, pane)
    assert pane.selected == {"/project/a.txt", "/project/z.txt"}
    assert any("/project/sub/b.txt" in line for line in screen.lines)
    print("ok  selected-items view lists and deselects paths")


def test_cli_and_alias_validation():
    args = S.build_parser().parse_args(["--install", "scp-fast"])
    assert args.install == "scp-fast"
    quick = S.build_parser().parse_args([
        "--quick-host", "deploy@example.test", "--quick-port", "2222",
        "--quick-local-dir", "/tmp", "--quick-remote-dir", "/srv/app",
    ])
    assert quick.quick_host == "deploy@example.test" and quick.quick_port == 2222
    assert quick.quick_local_dir == "/tmp" and quick.quick_remote_dir == "/srv/app"
    assert S.validate_alias("scp-fast") == "scp-fast"
    wrapped = []
    original_wrapper = S.curses.wrapper
    try:
        S.curses.wrapper = lambda entrypoint: wrapped.append(entrypoint)
        with patch.object(S, "_offer_update", return_value=False):
            assert S.cli([]) == 0
    finally:
        S.curses.wrapper = original_wrapper
    assert wrapped == [S.main]
    for invalid in ("../bad", "bad name", "bad;name"):
        try:
            S.validate_alias(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe alias accepted: {invalid}")
    print("ok  CLI parsing + alias validation")


def test_remote_start_dir():
    remote = type("Remote", (), {
        "sftp": type("SFTP", (), {"normalize": lambda self, path: "/home/deploy"})()
    })()
    assert S._remote_start_dir(remote, "") == "/home/deploy"
    assert S._remote_start_dir(remote, "~") == "/home/deploy"
    assert S._remote_start_dir(remote, "~/app") == "/home/deploy/app"
    assert S._remote_start_dir(remote, "logs") == "/home/deploy/logs"
    assert S._remote_start_dir(remote, "/srv/app") == "/srv/app"
    print("ok  remote start directory resolution")


def test_startup_update(tmp_path):
    script = tmp_path / "scp_select.py"
    original = f'#!/usr/bin/env python3\nVERSION = "{S.VERSION}"\n'.encode()
    script.write_bytes(original)
    script.chmod(0o755)
    newer = b'#!/usr/bin/env python3\nVERSION = "999.0.0"\n'
    with patch.object(S, "__file__", str(script)), patch.object(S, "urlopen") as download:
        with patch.object(S.sys.stdin, "isatty", return_value=False):
            assert not S._offer_update(package=False)
        download.assert_not_called()

        with patch.object(S.sys.stdin, "isatty", return_value=True), \
                patch.object(S.sys.stdout, "isatty", return_value=True), \
                patch("builtins.input") as confirm:
            download.return_value = BytesIO(original)
            assert not S._offer_update(package=False)
            confirm.assert_not_called()

            download.side_effect = OSError("offline")
            assert not S._offer_update(package=False)
            confirm.assert_not_called()
            download.side_effect = None

            confirm.return_value = ""
            download.return_value = BytesIO(newer)
            assert not S._offer_update(package=False)
            assert script.read_bytes() == original

            confirm.return_value = "y"
            download.return_value = BytesIO(newer + b"invalid syntax here\n")
            assert not S._offer_update(package=False)
            assert script.read_bytes() == original

            download.return_value = BytesIO(newer)
            assert S._offer_update(package=False)
            assert script.read_bytes() == newer
            assert script.stat().st_mode & 0o777 == 0o755

            with patch.object(S.subprocess, "run") as run:
                download.return_value = BytesIO(newer)
                assert S._offer_update(package=True)
                run.assert_called_once_with([
                    sys.executable, "-m", "pip", "install", "--upgrade",
                    f"{S.UPSTREAM}/archive/refs/heads/main.tar.gz",
                ], check=True)

                (tmp_path / ".git").mkdir()
                run.reset_mock()
                download.return_value = BytesIO(newer)
                assert S._offer_update(package=False)
                run.assert_called_once_with([
                    "git", "-C", str(tmp_path), "pull", "--ff-only",
                ], check=True)

    with patch.object(S, "_offer_update", return_value=True) as offer, \
            patch.object(S.curses, "wrapper") as launch, \
            patch.object(S, "load_config", return_value={"projects": []}), \
            patch.object(S, "CONFIG_WARNING", ""):
        assert S.cli(["--list"]) == 0
        offer.assert_not_called()
        assert S.cli([]) == 0
        offer.assert_called_once_with(package=True)
        launch.assert_not_called()


def main():
    with tempfile.TemporaryDirectory() as d:
        tmp = __import__("pathlib").Path(d)
        test_human_size()
        test_posix_dirname_basename()
        test_config_roundtrip(tmp)
        test_local_list(tmp)
        test_local_suggest(tmp)
        test_remote_suggest()
        test_fuzzy_score_and_pane_sorting(tmp)
        test_plan_push(tmp)
        test_plan_pull(tmp)
        test_do_pull_writes_files(tmp)
        test_rename_helpers(tmp)
        test_remote_rename_and_selected_path_update()
        test_pane_select_all_and_clear_ignores_parent_and_filter()
        test_config_recovery_and_validation(tmp)
        test_transfer_results_conflicts_and_cleanup(tmp)
        test_do_transfer_propagates_result()
        test_selected_items_screen_deselects_any_path()
        test_cli_and_alias_validation()
        test_remote_start_dir()
        test_startup_update(tmp)
    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
