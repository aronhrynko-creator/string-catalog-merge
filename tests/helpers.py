"""Shared pieces for the tests."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROGRAM = ROOT / "string_catalog_merge.py"
sys.path.insert(0, str(ROOT))

import string_catalog_merge as scm  # noqa: E402


def unit(value, state="translated"):
    return {"stringUnit": {"state": state, "value": value}}


def plural(**forms):
    return {"variations": {"plural": {name: unit(text) for name, text in forms.items()}}}


def entry(**languages):
    return {"localizations": dict(languages)}


def catalog(strings, **extra):
    return dict({"sourceLanguage": "en", "strings": strings, "version": "1.0"}, **extra)


def dump(value, indent="  ", newline="\n", colon=" : ", blank=True, sort=True):
    """Write JSON the way Xcode does: sorted, ` : `, empty line in empty objects."""

    def write(item, depth):
        if isinstance(item, dict):
            if not item:
                return "{" + newline * 2 + indent * depth + "}" if blank else "{}"
            keys = sorted(item, key=scm.sort_key) if sort else list(item)
            rows = [
                indent * (depth + 1)
                + json.dumps(key, ensure_ascii=False)
                + colon
                + write(item[key], depth + 1)
                for key in keys
            ]
            return "{" + newline + ("," + newline).join(rows) + newline + indent * depth + "}"
        return json.dumps(item, ensure_ascii=False)

    return write(value, 0).encode("utf-8")


def xcode(strings):
    return dump(catalog(strings))


def load(data):
    def pairs(items):
        keys = [k for k, _ in items]
        assert len(keys) == len(set(keys)), "repeated key in the result"
        return dict(items)

    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs)


class TemporaryFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        home = self.folder / "home"
        home.mkdir()
        self.global_config = home / ".gitconfig"
        self.global_config.write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n"
        )
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1")

    def run_program(self, *arguments, cwd=None, program=PROGRAM, env=None, code=0, stdin=None):
        done = subprocess.run(
            [sys.executable, str(program)] + [os.fspath(a) for a in arguments],
            cwd=str(cwd or self.folder),
            env=env or self.env,
            stdin=subprocess.DEVNULL if stdin is None else stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if code is not None:
            self.assertEqual(done.returncode, code, done)
        return done
