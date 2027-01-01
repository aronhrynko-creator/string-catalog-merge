"""The program inside real git repositories, and its commands."""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from helpers import PROGRAM, TemporaryFolder, catalog, dump, entry, load, plural, scm, unit, xcode

NAME = "Localizable.xcstrings"


class GitFolder(TemporaryFolder):
    def setUp(self):
        super().setUp()
        self.repo = self.folder / "repo"
        self.git("init", "-q", self.repo, cwd=self.folder)

    def git(self, *arguments, cwd=None, code=0):
        done = subprocess.run(
            ["git"] + [os.fspath(a) for a in arguments],
            cwd=str(cwd or self.repo),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        if code is not None:
            self.assertEqual(done.returncode, code, done.stdout.decode("utf-8", "replace"))
        return done.stdout.decode("utf-8", "replace")

    def install(self, program=PROGRAM, **options):
        return self.run_program(
            "install", "--yes", "--repo", self.repo, program=program, **options
        )

    def commit(self, data, name=NAME, message="change"):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def branches(self, base, ours, theirs, name=NAME):
        """main holds `ours`, feature holds `theirs`, both grew from `base`."""
        self.commit(base, name, "base")
        self.git("checkout", "-q", "-b", "feature")
        self.commit(theirs, name, "their change")
        self.git("checkout", "-q", "main")
        self.commit(ours, name, "our change")

    def result(self, name=NAME):
        return (self.repo / name).read_bytes()


class Merging(GitFolder):
    BASE = {"A": entry(de=unit("a")), "Z": {}}
    OURS = dict(BASE, M=entry(de=unit("m")))
    THEIRS = dict(BASE, N=entry(de=unit("n")))

    def test_git_alone_fails_and_the_program_helps(self):
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        self.git("merge", "feature", code=1)
        self.git("merge", "--abort")
        self.install()
        self.assertIn("merged by key", self.git("merge", "--no-edit", "feature"))
        self.assertEqual(self.result(), xcode(dict(self.OURS, **self.THEIRS)))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("up to date", self.git("merge", "feature"))

    def test_rebase_cherry_pick_and_stash(self):
        expected = xcode(dict(self.OURS, **self.THEIRS))
        self.install()
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        start = self.git("rev-parse", "HEAD").strip()
        self.git("cherry-pick", "feature")
        self.assertEqual(self.result(), expected)
        self.git("reset", "-q", "--hard", start)
        self.git("rebase", "-q", "feature")
        self.assertEqual(self.result(), expected)
        self.git("reset", "-q", "--hard", start + "~1")
        (self.repo / NAME).write_bytes(xcode(self.THEIRS))
        self.git("stash", "-q")
        self.git("reset", "-q", "--hard", start)
        self.git("stash", "pop", "-q")
        self.assertEqual(self.result(), expected)

    def test_conflict(self):
        base = dict(self.BASE, P=entry(uk=plural(one="1", other="2")))
        ours = dict(self.OURS, P=entry(uk=plural(one="1!", other="2")))
        theirs = dict(self.THEIRS, P=entry(uk=plural(one="1", other="2!")))
        self.install()
        self.branches(xcode(base), xcode(ours), xcode(theirs))
        output = self.git("merge", "feature", code=1)
        self.assertIn('key "P", language "uk": changed differently in HEAD and feature', output)
        self.assertIn("CONFLICT", output)
        self.assertIn(b"\n<<<<<<< HEAD\n", self.result())
        self.assertIn(b"\n>>>>>>> feature\n", self.result())
        self.assertEqual(self.git("diff", "--name-only", "--diff-filter=U").strip(), NAME)
        self.run_program("check", self.repo, code=1)
        for side, other in (("ours", ours), ("theirs", theirs)):
            text = scm.settle(self.result().decode(), side).encode()
            self.assertEqual(
                load(text)["strings"], dict(self.OURS, **dict(self.THEIRS, P=other["P"]))
            )

    def test_deleted_against_edited(self):
        self.install()
        edited = {"A": entry(de=unit("new")), "Z": {}}
        self.branches(xcode(self.BASE), xcode({"Z": {}}), xcode(edited))
        self.assertIn('key "A": deleted in HEAD, changed in feature', self.git("merge", "feature", code=1))

    def test_same_edit(self):
        self.install()
        same = {"A": entry(de=unit("new")), "Z": {}}
        self.branches(xcode(self.BASE), xcode(dict(same, B={})), xcode(dict(same, C={})))
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result(), xcode(dict(same, B={}, C={})))

    def test_base_in_markers_follows_git_settings(self):
        self.install()
        self.git("config", "merge.conflictStyle", "diff3")
        make = lambda text: xcode({"A": entry(de=unit(text))})  # noqa: E731
        self.branches(make("old"), make("x"), make("y"))
        self.git("merge", "feature", code=1)
        self.assertIn(b"\n||||||| base\n", self.result())

    def test_git_alone_repeats_a_key_and_the_program_does_not(self):
        keys = {k: {} for k in "BCDEFG"}
        make = lambda *names: dump(catalog({n: {} for n in names}), sort=False)  # noqa: E731
        self.branches(make(*keys), make("B", "A", *"CDEFG"), make(*"BCDEF", "A", "G"))
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result().count(b'"A"'), 2)
        self.assertIn(b'repeated: key "A"', self.run_program("check", self.repo, code=1).stdout)
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.install()
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result().count(b'"A"'), 1)
        self.run_program("check", self.repo)

    def test_repeated_keys_stay_for_a_person(self):
        self.install()
        make = lambda *keys: (  # noqa: E731
            '{\n  "sourceLanguage" : "en",\n  "strings" : {\n'
            + ",\n".join('    "{}" : {{\n\n    }}'.format(k) for k in keys)
            + '\n  },\n  "version" : "1.0"\n}'
        ).encode()
        self.commit(make("B", "C", "D"))
        self.git("checkout", "-q", "-b", "twice")
        self.commit(make("A", "B", "C", "D", "A"))
        self.git("checkout", "-q", "main")
        self.commit(make("A", "0", "B", "C", "D"))
        output = self.git("merge", "twice", code=1)
        self.assertIn('their version contains a key twice: key "A" (lines 4 and 16)', output)
        self.assertEqual(self.result().count(b'"A"'), 2)
        self.assertIn(b'"0"', self.result())

    def test_too_large_file_loses_nothing(self):
        program = self.folder / PROGRAM.name
        text = PROGRAM.read_text(encoding="utf-8")
        self.assertEqual(text.count("\nMAX_BYTES = "), 1)
        program.write_text(text.replace("\nMAX_BYTES = ", "\nMAX_BYTES = 300 or "), encoding="utf-8")
        self.install(program)
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        output = self.git("merge", "feature", code=1)
        self.assertIn("is larger than", output)
        self.assertIn(b"<<<<<<< HEAD", self.result())
        self.assertIn(b'"M"', self.result())
        self.assertIn(b'"N"', self.result())

    def test_damaged_file_loses_nothing(self):
        self.install()
        broken = xcode(self.THEIRS)[:-20]
        self.branches(xcode(self.BASE), xcode(self.OURS), broken)
        output = self.git("merge", "feature", code=1)
        self.assertIn("their version cannot be read", output)
        self.assertIn("line by line", output)
        self.assertIn(b'"M"', self.result())
        self.assertIn(b'"N"', self.result())
        self.assertEqual(self.git("show", ":2:" + NAME).encode(), xcode(self.OURS))
        self.assertEqual(self.git("show", ":3:" + NAME).encode(), broken)

    def test_binary_file_keeps_our_version(self):
        self.install()
        self.branches(b"\0base", b"\0ours", b"\0theirs")
        self.assertIn("still contains only our version", self.git("merge", "feature", code=1))
        self.assertEqual(self.result(), b"\0ours")

    def test_file_added_on_both_branches(self):
        self.install()
        (self.repo / "readme").write_text("x")
        self.branches(b"", xcode(self.OURS), xcode(self.THEIRS))
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result(), xcode(dict(self.OURS, **self.THEIRS)))

    def test_criss_cross(self):
        """Two common ancestors: git first merges them with the same driver."""
        self.install()
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        one, two = self.git("rev-parse", "main").strip(), self.git("rev-parse", "feature").strip()
        self.git("merge", "--no-edit", two)
        self.git("checkout", "-q", "feature")
        self.git("merge", "--no-edit", one)
        both = dict(self.OURS, **self.THEIRS)
        self.commit(xcode(dict(both, T={})))
        self.git("checkout", "-q", "main")
        ours = dict(both, S={})
        del ours["M"]
        self.commit(xcode(ours))
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result(), xcode(dict(ours, T={})))

    def test_conflict_made_before_install(self):
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        self.git("merge", "feature", code=1)
        self.install()
        self.git("checkout", "--merge", "--", NAME)
        self.assertEqual(self.result(), xcode(dict(self.OURS, **self.THEIRS)))

    def test_linked_worktree(self):
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        other = self.folder / "other tree"
        self.git("worktree", "add", "-q", "-b", "third", other, "main")
        self.run_program("install", "--yes", cwd=other)
        self.git("merge", "--no-edit", "feature", cwd=other)
        self.assertEqual((other / NAME).read_bytes(), xcode(dict(self.OURS, **self.THEIRS)))


class Hostile(GitFolder):
    BASE, OURS, THEIRS = Merging.BASE, Merging.OURS, Merging.THEIRS

    def assertNothingRan(self):
        self.assertEqual([p for p in self.folder.rglob("*pwned*") if p.is_file() and p.stat().st_size == 0], [])

    def test_file_names(self):
        names = [
            "-o.xcstrings",
            "--help.xcstrings",
            "$(touch pwned).xcstrings",
            "`touch pwned`.xcstrings",
            "a; touch pwned; .xcstrings",
            "'; touch pwned; '.xcstrings",
            '"; touch pwned; ".xcstrings',
            "line\nbreak\x1b[31m.xcstrings",
            "%A %P %%.xcstrings",
            "dir $(touch pwned)/ф ы.xcstrings",
        ]
        self.install()
        for name in names:
            (self.repo / name).parent.mkdir(exist_ok=True)
        for stage, data in (("base", self.BASE), ("feature", self.THEIRS), ("main", self.OURS)):
            if stage == "feature":
                self.git("checkout", "-q", "-b", "feature")
            elif stage == "main":
                self.git("checkout", "-q", "main")
            for name in names:
                (self.repo / name).write_bytes(xcode(data))
            self.git("add", "-A")
            self.git("commit", "-q", "-m", stage)
        output = self.git("merge", "--no-edit", "feature")
        ours = [line for line in output.splitlines() if line.startswith("string-catalog-merge:")]
        self.assertEqual(len(ours), len(names))
        self.assertNotIn("\x1b", "".join(ours))  # git itself prints names as they are
        for name in names:
            self.assertEqual(self.result(name), xcode(dict(self.OURS, **self.THEIRS)), name)
        self.assertNothingRan()

    def test_branch_names_keys_and_commit_messages(self):
        self.install()
        key = "\x1b[2J$(touch pwned)\u202e"
        make = lambda text: xcode({key: entry(de=unit(text))})  # noqa: E731
        self.branches(make("old"), make("x"), make("y"))
        self.git("branch", "-m", "feature", "a;touch${IFS}pwned;`touch${IFS}pwned`")
        output = self.git("merge", "a;touch${IFS}pwned;`touch${IFS}pwned`", code=1)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\u202e", output)
        self.git("merge", "--abort")
        self.git("checkout", "-q", "a;touch${IFS}pwned;`touch${IFS}pwned`")
        self.git("commit", "-q", "--amend", "-m", "'; touch pwned; ' $(touch pwned)\x1b[31m")
        self.git("checkout", "-q", "main")
        self.git("cherry-pick", "a;touch${IFS}pwned;`touch${IFS}pwned`", code=1)
        self.assertNotIn(b"\x1b", self.result())
        self.assertIn(b"touch pwned; ' $(touch pwned)", self.result())
        self.assertNothingRan()

    def test_program_in_a_strange_folder(self):
        folder = self.folder / "it's %A $(touch pwned) \"q\"; touch pwned"
        folder.mkdir()
        program = folder / PROGRAM.name
        shutil.copy(str(PROGRAM), str(program))
        self.install(program)
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        self.git("merge", "--no-edit", "feature")
        self.assertEqual(self.result(), xcode(dict(self.OURS, **self.THEIRS)))
        self.assertNothingRan()

    def test_modules_in_the_repository_are_not_imported(self):
        self.install()
        for name in ("json.py", "argparse.py", "re.py"):
            (self.repo / name).write_text("open('pwned', 'w').close()\n")
        self.env["PYTHONPATH"] = str(self.repo)
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        self.git("merge", "--no-edit", "feature")
        self.assertNothingRan()

    def test_missing_program_is_a_conflict_not_a_loss(self):
        program = self.folder / "gone.py"
        shutil.copy(str(PROGRAM), str(program))
        self.install(program)
        self.branches(xcode(self.BASE), xcode(self.OURS), xcode(self.THEIRS))
        program.unlink()
        self.git("merge", "feature", code=1)
        self.assertEqual(self.result(), xcode(self.OURS))
        self.assertIn(NAME, self.git("diff", "--name-only", "--diff-filter=U"))


class Installing(GitFolder):
    def snapshot(self):
        # Apple's /usr/bin/python3 keeps its own bytecode cache in ~/Library/Caches: not our doing
        cache = self.folder / "home" / "Library" / "Caches"
        return {
            str(p.relative_to(self.folder)): p.read_bytes() if p.is_file() else None
            for p in sorted(self.folder.rglob("*"))
            if p != cache.parent and p != cache and cache not in p.parents
        }

    def test_uninstall_restores_every_byte(self):
        info = self.repo / ".git" / "info"
        config = self.repo / ".git" / "config"
        original = config.read_bytes()

        def no_folder():
            shutil.rmtree(str(info))

        def no_file():
            info.mkdir(exist_ok=True)
            (info / "attributes").unlink() if (info / "attributes").exists() else None

        cases = {
            "no folder": no_folder,
            "no file": no_file,
            "empty file": lambda: (info / "attributes").write_bytes(b""),
            "other rules": lambda: (info / "attributes").write_bytes(b"*.png binary\n"),
            "no line end": lambda: (info / "attributes").write_bytes(b"*.png binary"),
            "odd bytes": lambda: (info / "attributes").write_bytes(b"# \xff\r\n*.png binary\n\n"),
            "other merge tool": lambda: config.write_bytes(
                original + b'# note\n[merge "other"]\n\tdriver = other %A\n[x]\n'
            ),
        }
        for name, prepare in cases.items():
            with self.subTest(name):
                prepare()
                before = self.snapshot()
                self.install()
                self.assertNotEqual(self.snapshot(), before)
                installed = self.snapshot()
                self.assertIn(b"nothing to change", self.install().stdout)
                self.assertEqual(self.snapshot(), installed)
                self.run_program("uninstall", "--yes", "--repo", self.repo)
                self.assertEqual(self.snapshot(), before)
                again = self.run_program("uninstall", "--yes", "--repo", self.repo)
                self.assertIn(b"nothing to remove", again.stdout)

    def test_rules_added_later_survive(self):
        self.install()
        attributes = self.repo / ".git" / "info" / "attributes"
        attributes.write_bytes(attributes.read_bytes() + b"*.later binary\n")
        self.git("config", "merge.string-catalog-merge.recursive", "text")
        self.run_program("uninstall", "--yes", "--repo", self.repo)
        self.assertEqual(attributes.read_bytes(), b"*.later binary\n")
        self.assertEqual(self.git("config", "merge.string-catalog-merge.recursive").strip(), "text")

    def test_shows_changes_and_asks_first(self):
        before = self.snapshot()
        for command in ("install", "uninstall"):
            if command == "uninstall":
                self.install()
                before = self.snapshot()
            shown = self.run_program(command, "--dry-run", "--repo", self.repo)
            self.assertIn(b"*.xcstrings merge=string-catalog-merge", shown.stdout)
            self.assertIn(b"driver = ", shown.stdout)
            asked = self.run_program(command, "--repo", self.repo, code=2)
            self.assertIn(b"--yes", asked.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_only_the_chosen_repository_changes(self):
        other = self.folder / "other"
        self.git("init", "-q", other, cwd=self.folder)
        before = (self.global_config.read_bytes(), (other / ".git" / "config").read_bytes())
        self.install(env=dict(self.env, GIT_DIR=str(other / ".git"), GIT_CONFIG=str(other / "x")))
        after = (self.global_config.read_bytes(), (other / ".git" / "config").read_bytes())
        self.assertEqual(before, after)
        self.assertFalse((other / ".git" / "info" / "attributes").exists())
        self.assertEqual(self.git("status", "--porcelain"), "")

    @unittest.skipUnless(os.name == "posix", "needs symbolic links")
    def test_symbolic_link_to_a_folder_of_another_repository(self):
        other = self.folder / "other"
        self.git("init", "-q", other, cwd=self.folder)
        (self.repo / "sub").mkdir()
        (other / "link").symlink_to(self.repo / "sub")
        before = {p: p.read_bytes() for p in (other / ".git").rglob("*") if p.is_file()}
        self.run_program("install", "--yes", "--repo", other / "link")
        after = {p: p.read_bytes() for p in (other / ".git").rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertIn("merge: string-catalog-merge", self.git("check-attr", "merge", NAME))
        self.run_program("uninstall", "--yes", "--repo", other / "link")
        self.assertIn("merge: unspecified", self.git("check-attr", "merge", NAME))

    @unittest.skipUnless(os.name == "posix", "needs symbolic links")
    def test_git_settings_linked_to_the_outside(self):
        git = self.repo / ".git"
        outside = self.folder / "outside"
        outside.mkdir()
        (outside / "attributes").write_bytes(b"*.png binary\n")
        shutil.copy(str(git / "config"), str(outside / "config"))

        def link_info():
            shutil.rmtree(str(git / "info"), ignore_errors=True)
            (git / "info").symlink_to(outside)

        def link_config():
            (git / "config").unlink()
            (git / "config").symlink_to(outside / "config")

        for name, prepare, undo in (
            ("info", link_info, lambda: (git / "info").unlink()),
            ("config", link_config, lambda: None),
        ):
            for command in ("install", "uninstall"):
                with self.subTest(name, command=command):
                    if command == "uninstall":
                        undo()
                        if name == "config":
                            (git / "config").unlink()
                            shutil.copy(str(outside / "config"), str(git / "config"))
                        self.install()
                        if name == "info":
                            shutil.copy(str(git / "info" / "attributes"), str(outside / "attributes"))
                        else:
                            shutil.copy(str(git / "config"), str(outside / "config"))
                    prepare()
                    before = self.snapshot()
                    done = self.run_program(command, "--yes", "--repo", self.repo, code=2)
                    self.assertIn(b"outside", done.stderr)
                    self.assertEqual(self.snapshot(), before)
            if name == "info":
                undo()

    def test_driver_of_someone_else_with_similar_arguments(self):
        tail = " driver %O %A %B %L %P %X %Y"
        for driver in (
            "/usr/local/bin/my-other-merger" + tail,
            "/usr/bin/python3 -I /opt/other.py" + tail,
            "touch x; /usr/bin/python3 -I /opt/string_catalog_merge.py" + tail,
            "'unfinished" + tail,
        ):
            with self.subTest(driver):
                self.git("config", "merge.string-catalog-merge.driver", driver)
                before = self.snapshot()
                self.install(code=2)
                self.run_program("uninstall", "--yes", "--repo", self.repo)
                self.assertEqual(self.snapshot(), before)

    def test_copy_inside_the_repository_is_refused(self):
        tools = self.repo / "tools"
        tools.mkdir()
        shutil.copy(str(PROGRAM), str(tools / "merge.py"))
        before = self.snapshot()
        refused = self.install(tools / "merge.py", code=2)
        self.assertIn(b"inside the repository", refused.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_bare_repository(self):
        bare = self.folder / "bare.git"
        self.git("init", "-q", "--bare", bare, cwd=self.folder)
        before = self.snapshot()
        self.run_program("install", "--yes", "--repo", bare)
        self.run_program("uninstall", "--yes", "--repo", bare)
        self.assertEqual(self.snapshot(), before)

    def test_rule_in_a_subfolder_is_noticed(self):
        app = self.repo / "App"
        app.mkdir()
        (app / NAME).write_bytes(xcode({}))
        (app / ".gitattributes").write_text("*.xcstrings merge=union\n")
        self.git("add", "-A")
        refused = self.install(code=2)
        self.assertIn(b"merge=union for App/" + NAME.encode(), refused.stderr)

    def test_moved_program_is_updated(self):
        (self.folder / "it's 100% old").mkdir()
        copy = self.folder / "it's 100% old" / PROGRAM.name
        shutil.copy(str(PROGRAM), str(copy))
        self.install(copy)
        self.install()
        driver = self.git("config", "--get-all", "merge.string-catalog-merge.driver")
        self.assertEqual(len(driver.splitlines()), 1)
        self.assertIn(PROGRAM.name, driver)

    def test_other_settings_are_not_replaced(self):
        attributes = self.repo / ".gitattributes"
        for rule in ("*.xcstrings merge=union\n", "*.xcstrings binary\n"):
            attributes.write_text(rule)
            before = self.snapshot()
            self.install(code=2)
            self.assertEqual(self.snapshot(), before)
        attributes.unlink()
        self.git("config", "merge.string-catalog-merge.driver", "something else")
        before = self.snapshot()
        self.install(code=2)
        self.run_program("uninstall", "--yes", "--repo", self.repo)
        self.assertEqual(self.snapshot(), before)

    def test_edited_block_is_left_alone(self):
        self.install()
        attributes = self.repo / ".git" / "info" / "attributes"
        attributes.write_bytes(attributes.read_bytes().replace(b"*.xcstrings", b"*.json"))
        before = self.snapshot()
        self.run_program("uninstall", "--yes", "--repo", self.repo, code=2)
        self.install(code=2)
        self.assertEqual(self.snapshot(), before)

    def test_not_a_repository(self):
        self.run_program("install", "--yes", "--repo", self.folder / "home", code=2)
        self.run_program("install", "--yes", "--repo", self.folder / "missing", code=2)


class Commands(TemporaryFolder):
    def write(self, name, data):
        path = self.folder / name
        path.write_bytes(data)
        return path

    def check(self, data, code=1):
        return self.run_program("check", self.write("x.xcstrings", data), code=code).stdout.decode()

    def test_check(self):
        good = dump(catalog({"A": {}}))
        self.assertIn("Checked 1 file: no problems.", self.check(good, code=0))
        self.assertIn(":4:1: error: conflict marker: <<<<<<< HEAD", self.check(good.replace(b'    "A"', b'<<<<<<< HEAD\n    "A"')))
        self.assertIn("damaged file", self.check(good[:-2]))
        self.assertIn("damaged file", self.check(b""))
        self.assertIn("UTF-8", self.check(b'{"\xff": 1}'))
        self.assertIn("damaged file", self.check(b"[" * 200000))
        repeated = self.check(good.replace(b'"A" : {\n', b'"A" : {},\n    "A" : {\n'))
        self.assertIn(':5:5: error: repeated: key "A" (first on line 4)', repeated)
        self.assertIn('"sourceLanguage" is missing', self.check(b'{"strings": {}, "version": "1.0"}'))
        self.assertIn("not a String Catalog", self.check(b"[]"))

    def test_check_finds_files(self):
        self.run_program("check", self.folder, code=2)
        self.run_program("check", self.folder / "missing", code=2)
        (self.folder / "deep" / ".git").mkdir(parents=True)
        self.write("deep/a.xcstrings", dump(catalog({})))
        self.write("deep/.git/b.xcstrings", b"broken")
        self.assertIn(b"Checked 1 file:", self.run_program("check").stdout)
        self.write("deep/c.xcstrings", b"broken")
        self.assertIn(b"1 with problems", self.run_program("check", "deep", code=1).stdout)

    def test_check_escapes_output(self):
        output = self.check(b'{"strings": {"\\u001b[2J": {}, "\\u001b[2J": {}, "\\ud800": {}}}')
        self.assertNotIn("\x1b", output)
        bad = self.run_program("check", "--\x1b]0;x\x07.xcstrings", code=2)
        self.assertNotIn(b"\x1b", bad.stderr)
        files = [
            self.write(letter, xcode({"A": entry(de=unit(letter))})) for letter in ("b", "o", "t")
        ]
        done = self.run_program("merge", *files, "-o", "evil\x1b[31m", code=1)
        self.assertNotIn(b"\x1b", done.stderr)

    def test_merge_without_git(self):
        files = [
            self.write(name, xcode(s))
            for name, s in (("b", {"A": {}}), ("o", {"A": {}, "B": {}}), ("t", {"A": {}, "C": {}}))
        ]
        expected = xcode({"A": {}, "B": {}, "C": {}})
        self.assertEqual(self.run_program("merge", *files).stdout, expected)
        target = self.write("out", b"old")
        os.chmod(str(target), 0o640)
        self.run_program("merge", *files, "-o", target)
        self.assertEqual(target.read_bytes(), expected)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        files[2].write_bytes(b"broken")
        target.write_bytes(b"old")
        self.run_program("merge", *files, "-o", target, code=2)
        self.assertEqual(target.read_bytes(), b"old")

    def test_interrupted_write_keeps_the_old_file(self):
        target = self.write("file", b"old")
        for step in ("fsync", "chmod", "replace"):
            with mock.patch.object(scm.os, step, side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    scm.write_file(str(target), b"new")
            self.assertEqual(target.read_bytes(), b"old")
            self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["file", "home"])

    def test_write_order(self):
        target = self.write("file", b"old")
        calls = []

        def spy(name):
            original = getattr(os, name)

            def call(*arguments):
                calls.append(name)
                return original(*arguments)

            return mock.patch.object(scm.os, name, call)

        with spy("chmod"), spy("fsync"), spy("replace"):
            scm.write_file(str(target), b"new")
        expected = ["chmod", "fsync", "replace"] + ["fsync"] * (os.name == "posix")
        self.assertEqual(calls, expected)

    @unittest.skipUnless(os.name == "posix", "folders cannot be synchronized here")
    def test_folder_that_cannot_be_synchronized(self):
        target = self.write("file", b"old")
        original = os.fsync

        def fsync(handle):
            if os.path.isdir("/dev/fd/{}".format(handle)) or calls:
                raise OSError("not supported")
            calls.append(handle)
            original(handle)

        calls = []
        with mock.patch.object(scm.os, "fsync", fsync):
            scm.write_file(str(target), b"new")
        self.assertEqual(target.read_bytes(), b"new")

    def test_killed_during_write_keeps_the_old_file(self):
        target = self.write("file", b"old")
        code = (
            "import os, sys; sys.path.insert(0, sys.argv[1]); import string_catalog_merge as scm\n"
            "os.fsync = lambda _: os._exit(9)\n"
            "scm.write_file(sys.argv[2], b'new' * 100000)\n"
        )
        done = subprocess.run([sys.executable, "-c", code, str(PROGRAM.parent), str(target)])
        self.assertEqual(done.returncode, 9)
        self.assertEqual(target.read_bytes(), b"old")

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "needs symbolic links")
    def test_symbolic_link_stays_a_link(self):
        target = self.write("file", b"old")
        link = self.folder / "link"
        link.symlink_to(target)
        scm.write_file(str(link), b"new")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"new")

    def test_only_standard_modules_and_no_network(self):
        text = Path(PROGRAM).read_text(encoding="utf-8")
        imported = {line.split()[1] for line in text.splitlines() if line.startswith(("import ", "from "))}
        self.assertEqual(
            imported,
            {"argparse", "gc", "json", "os", "re", "shlex", "stat", "subprocess", "sys", "tempfile"},
        )
        self.assertNotIn("shell=True", text)


if __name__ == "__main__":
    unittest.main()
