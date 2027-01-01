"""Thousands of random merges compared with a known right answer.

The generator decides what each side does to each key and language, so it knows
the right result without asking the program. Set SCM_RANDOM_MERGES for more
rounds and SCM_RANDOM_SEED to repeat a run.
"""

import copy
import os
import random
import unittest

from helpers import catalog, dump, load, plural, scm, unit

ROUNDS = int(os.environ.get("SCM_RANDOM_MERGES", "5000"))
SEED = int(os.environ.get("SCM_RANDOM_SEED", "20270101"))

KEYS = [
    "", " ", "%@", "%lld files", "A", "a", "B", "Hello", "hello", "Hello, \"world\"", "back\\slash",
    "line\nbreak", "tab\t", "item 2", "item 10", "item 010", "<<<<<<< ours", "=======", ">>>>>>> theirs",
    "$(touch pwned)", "`id`", "ключ", "é", "e\u0301", "🙂", "\u202e", "{", "}", ",", ":", "strings",
    "localizations", "zz", "null",
]  # fmt: skip
LANGUAGES = ["de", "en", "es", "fr", "ja", "pt-BR", "uk", "zh-Hans"]
STYLES = [
    {},
    {"indent": "    ", "colon": ": ", "blank": False},
    {"indent": "\t"},
    {"newline": "\r\n"},
    {"indent": "", "newline": "", "colon": ":", "blank": False},
]
ABSENT = object()


class Scenario:
    def __init__(self, rng):
        self.rng = rng
        self.counter = 0
        self.peaceful = rng.random() < 0.6  # no conflicts anywhere
        self.base, self.ours, self.theirs = {}, {}, {}
        # The right answer: what the result holds if every conflict is settled
        # for one side, and where the conflicts are.
        self.right = {"ours": {}, "theirs": {}}
        self.conflicts = set()
        for key in rng.sample(KEYS, rng.randint(0, 12)):
            self.make_key(key)

    def fresh(self):
        self.counter += 1
        text = "text {}".format(self.counter)
        if self.rng.random() < 0.2:
            return plural(one=text, few=text + " few", other=text + " other")
        return unit(text, self.rng.choice(["new", "translated", "needs_review"]))

    def put(self, target, key, value):
        if value is not ABSENT:
            target[key] = copy.deepcopy(value)

    def cell(self, fresh, old):
        """Pick what happened to one value: (base, ours, theirs, right, conflict)."""
        b = fresh() if old else ABSENT
        x, y = fresh(), fresh()
        gone = ABSENT
        choices = [(b, x, b, x), (b, b, x, x), (b, x, x, x)]
        if old:
            choices += [(b, b, b, b)] * 4
            choices += [(b, gone, b, gone), (b, b, gone, gone), (b, gone, gone, gone)]
            disputed = [(b, x, y), (b, gone, y), (b, x, gone)]
        else:
            disputed = [(b, x, y)]
        if not self.peaceful and self.rng.random() < 0.15:
            return self.rng.choice(disputed) + (None, True)
        return self.rng.choice(choices) + (False,)

    def make_key(self, key):
        rng = self.rng
        whole = rng.random()
        if whole < 0.5:  # both sides keep the key; its parts change separately
            old = rng.random() < 0.8
            sides = {"base": {}, "ours": {}, "theirs": {}}
            right = {"ours": {}, "theirs": {}}

            def field(targets, name, fresh, path):
                b, o, t, good, disputed = self.cell(fresh, old and rng.random() < 0.7)
                for side, value in zip(("base", "ours", "theirs"), (b, o, t)):
                    self.put(targets[side], name, value)
                for side, value in (("ours", o), ("theirs", t)):
                    self.put(targets["right " + side], name, value if disputed else good)
                if disputed:
                    self.conflicts.add(path)

            top = dict(sides, **{"right ours": right["ours"], "right theirs": right["theirs"]})
            for name in ("comment", "extractionState", "shouldTranslate"):
                if rng.random() < 0.3:
                    field(top, name, self.word, ("strings", key, name))
            if rng.random() < 0.9:
                inner = {side: value.setdefault("localizations", {}) for side, value in top.items()}
                for name in rng.sample(LANGUAGES, rng.randint(0, 5)):
                    field(inner, name, self.fresh, ("strings", key, "localizations", name))
            if old:
                self.base[key] = sides["base"]
            self.ours[key], self.theirs[key] = sides["ours"], sides["theirs"]
            self.right["ours"][key], self.right["theirs"][key] = right["ours"], right["theirs"]
            return

        def fresh():
            return {"comment": self.word(), "localizations": {"de": self.fresh()}}

        b = fresh()
        changed = copy.deepcopy(b)
        changed["localizations"]["fr"] = self.fresh()
        added = fresh()
        gone = ABSENT
        b, o, t, good, disputed = rng.choice(
            [
                (b, gone, b, gone, False),
                (b, b, gone, gone, False),
                (b, gone, gone, gone, False),
                (gone, added, gone, added, False),
                (gone, gone, added, added, False),
                (gone, added, added, added, False),
                (b, b, b, b, False),
                (b, gone, changed, None, True),
                (b, changed, gone, None, True),
            ][: 7 if self.peaceful else 9]
        )
        self.put(self.base, key, b)
        self.put(self.ours, key, o)
        self.put(self.theirs, key, t)
        self.put(self.right["ours"], key, o if disputed else good)
        self.put(self.right["theirs"], key, t if disputed else good)
        if disputed:
            self.conflicts.add(("strings", key))

    def word(self):
        self.counter += 1
        return "word {}".format(self.counter)


def settle_mixed(text, rng):
    """Settle every pair of markers separately, for a random side."""
    parts = text.split("\n")
    result, block = [], []
    for line in parts:
        block.append(line)
        if line.startswith(">>>>>>> theirs"):
            result.append(scm.settle("\n".join(block), rng.choice(["ours", "theirs"])))
            block = []
    return "\n".join(result + ["\n".join(block)]) if result else "\n".join(block)


class RandomMerges(unittest.TestCase):
    def test_random_merges(self):
        clean = disputed = 0
        for number in range(ROUNDS):
            rng = random.Random("{} {}".format(SEED, number))
            case = Scenario(rng)
            same_style = rng.random() < 0.6
            styles = [rng.choice(STYLES)] * 3 if same_style else rng.choices(STYLES, k=3)
            base, ours, theirs = (
                dump(catalog(s), **style)
                for s, style in zip((case.base, case.ours, case.theirs), styles)
            )
            with self.subTest(seed=SEED, number=number):
                result = scm.merge(base, ours, theirs)
                self.assertEqual({path for path, _ in result.conflicts}, case.conflicts)
                if case.conflicts:
                    disputed += 1
                    text = result.data.decode()
                    for side in ("ours", "theirs"):
                        settled = scm.settle(text, side).encode()
                        self.assertEqual(load(settled), catalog(case.right[side]))
                    mixed = load(settle_mixed(text, rng).encode())["strings"]
                    for key in mixed:
                        self.assertTrue(key in case.ours or key in case.theirs)
                else:
                    clean += 1
                    self.assertEqual(load(result.data), catalog(case.right["ours"]))
                    if ours != base and theirs != base:
                        # Byte for byte what Xcode's layout of the answer would be.
                        self.assertEqual(
                            result.data, dump(catalog(case.right["ours"]), **styles[1])
                        )
                    # Merging again changes nothing.
                    for again in (ours, theirs, result.data):
                        if result.data != base:
                            self.assertEqual(scm.merge(base, result.data, again).data, result.data)
                # The sides are equal in rights.
                other = scm.merge(base, theirs, ours)
                self.assertEqual({path for path, _ in other.conflicts}, case.conflicts)
                if not case.conflicts:
                    self.assertEqual(load(other.data), load(result.data))
        print("\nrandom merges: {} clean, {} with conflicts".format(clean, disputed))

    def test_random_damage(self):
        """Flipped, cut and repeated bytes: a refusal or a valid file, never a crash."""
        refused = merged = 0
        for number in range(max(ROUNDS // 2, 1)):
            rng = random.Random("damage {} {}".format(SEED, number))
            case = Scenario(rng)
            versions = [dump(catalog(s)) for s in (case.base, case.ours, case.theirs)]
            which = rng.randrange(3)
            data = bytearray(versions[which])
            for _ in range(rng.randint(1, 3)):
                at = rng.randrange(len(data))
                kind = rng.randrange(4)
                if kind == 0:
                    data[at] = rng.randrange(256)
                elif kind == 1:
                    del data[at : at + rng.randint(1, 40)]
                elif kind == 2:
                    data[at:at] = data[at : at + rng.randint(1, 80)]
                else:
                    data[at:at] = rng.choice([b"{", b"}", b",", b'"', b"\\", b"\n=======\n"])
                data = data or bytearray(b" x")
            versions[which] = bytes(data)
            with self.subTest(seed=SEED, number=number):
                try:
                    result = scm.merge(*versions)
                except scm.CannotMerge:
                    refused += 1
                    continue
                merged += 1
                if result.data in versions:
                    continue  # one side did not change: git takes the other as it is
                for side in ("ours", "theirs"):
                    load(scm.settle(result.data.decode(), side).encode())
        print("\ndamaged files: {} refused, {} merged".format(refused, merged))


if __name__ == "__main__":
    unittest.main()
