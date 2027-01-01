"""Merge rules, formatting and damaged input."""

import unittest
from unittest import mock

from helpers import catalog, dump, entry, load, plural, scm, unit, xcode


def strings(data):
    return load(data)["strings"]


class Clean(unittest.TestCase):
    def merged(self, base, ours, theirs):
        result = scm.merge(xcode(base), xcode(ours), xcode(theirs))
        self.assertEqual(result.conflicts, [])
        return result.data

    def test_different_keys_in_the_same_place(self):
        base = {"A": entry(de=unit("a")), "Z": entry(de=unit("z"))}
        ours = dict(base, C=entry(de=unit("c")))
        theirs = dict(base, B=entry(de=unit("b")), D={})
        self.assertEqual(
            self.merged(base, ours, theirs), xcode(dict(base, B=theirs["B"], C=ours["C"], D={}))
        )

    def test_different_languages_of_one_key(self):
        base = {"A": entry(de=unit("a"))}
        ours = {"A": entry(de=unit("a"), fr=unit("f"))}
        theirs = {"A": entry(de=unit("a"), es=unit("e"), uk=unit("u"))}
        self.assertEqual(
            self.merged(base, ours, theirs),
            xcode({"A": entry(de=unit("a"), fr=unit("f"), es=unit("e"), uk=unit("u"))}),
        )

    def test_both_edit_neighbouring_languages(self):
        base = {"A": entry(de=unit("a"), fr=unit("b"))}
        ours = {"A": entry(de=unit("new a"), fr=unit("b"))}
        theirs = {"A": entry(de=unit("a"), fr=unit("new b"))}
        self.assertEqual(
            self.merged(base, ours, theirs), xcode({"A": entry(de=unit("new a"), fr=unit("new b"))})
        )

    def test_same_edit_on_both_sides(self):
        base = {"A": entry(de=unit("a"))}
        ours = {"A": entry(de=unit("new")), "B": {}}
        theirs = {"A": entry(de=unit("new")), "C": {}}
        self.assertEqual(self.merged(base, ours, theirs), xcode(dict(ours, C={})))

    def test_same_key_added_on_both_sides(self):
        theirs = {"A": entry(de=unit("a"), fr=unit("f"))}
        ours = {"A": entry(de=unit("a"), es=unit("e"))}
        self.assertEqual(
            self.merged({}, ours, theirs),
            xcode({"A": entry(de=unit("a"), es=unit("e"), fr=unit("f"))}),
        )

    def test_deleted_and_untouched(self):
        base = {"A": {}, "B": entry(de=unit("b")), "C": {}}
        ours = {"B": base["B"], "C": {}}
        theirs = {"A": {}, "B": base["B"]}
        self.assertEqual(self.merged(base, ours, theirs), xcode({"B": base["B"]}))

    def test_everything_deleted(self):
        self.assertEqual(self.merged({"A": {}, "B": {}}, {"A": {}}, {"B": {}}), xcode({}))

    def test_fields_of_one_key(self):
        base = {"A": {"comment": "c", "localizations": {"de": unit("a")}}}
        ours = {"A": dict(base["A"], shouldTranslate=False)}
        theirs = {"A": dict(base["A"], comment="better", extractionState="stale")}
        self.assertEqual(
            self.merged(base, ours, theirs),
            xcode({"A": dict(theirs["A"], shouldTranslate=False)}),
        )

    def test_plural_forms_are_kept_whole(self):
        base = {"%lld files": entry(en=plural(one="%lld file", other="%lld files"))}
        forms = entry(uk=plural(one="1", few="2", many="5", other="1.5"))
        ours = {"%lld files": entry(en=base["%lld files"]["localizations"]["en"], **forms["localizations"])}
        theirs = {"%lld files": entry(en=plural(one="One file", other="%lld files"))}
        result = strings(self.merged(base, ours, theirs))["%lld files"]["localizations"]
        self.assertEqual(result["en"], plural(one="One file", other="%lld files"))
        self.assertEqual(result["uk"], forms["localizations"]["uk"])

    def test_file_added_on_both_sides(self):
        result = scm.merge(b"", xcode({"A": {}}), xcode({"B": {}}))
        self.assertEqual((result.data, result.conflicts), (xcode({"A": {}, "B": {}}), []))

    def test_unknown_fields_survive(self):
        base = dump(catalog({"A": {}}))
        ours = dump(catalog({"A": {"future": [1, {"x": None}]}}))
        theirs = dump(catalog({"A": {}, "B": {}}, newThing={"on": True}))
        result = load(scm.merge(base, ours, theirs).data)
        self.assertEqual(result["strings"]["A"], {"future": [1, {"x": None}]})
        self.assertEqual(result["newThing"], {"on": True})

    def test_numbers_in_keys_are_ordered_naturally(self):
        base = {"item 1": {}, "item 30": {}}
        data = self.merged(base, dict(base, **{"item 10": {}}), dict(base, **{"item 9": {}}))
        self.assertEqual(list(strings(data)), ["item 1", "item 9", "item 10", "item 30"])

    def test_huge_number_in_key(self):
        key = "9" * 6000
        self.assertIn(key, strings(self.merged({}, {"1": {}}, {key: {}})))


class Conflicts(unittest.TestCase):
    def conflict(self, base, left, right, count=1, **labels):
        result = scm.merge(xcode(base), xcode(left), xcode(right), scm.Labels(**labels))
        self.assertEqual(len(result.conflicts), count)
        return result

    def settled(self, result, side):
        return scm.settle(result.data.decode(), side).encode()

    def test_one_text_changed_differently(self):
        base = {"A": entry(de=unit("a"), fr=unit("f"))}
        ours = {"A": entry(de=unit("x"), fr=unit("f"))}
        theirs = {"A": entry(de=unit("y"), fr=unit("g")), "B": {}}
        result = self.conflict(base, ours, theirs, ours="main", theirs="feature")
        self.assertEqual(result.conflicts[0][0], ("strings", "A", "localizations", "de"))
        text = result.data.decode()
        self.assertEqual(text.count("\n<<<<<<< main\n"), 1)
        self.assertEqual(text.count("\n=======\n"), 1)
        self.assertEqual(text.count("\n>>>>>>> feature\n"), 1)
        # Everything that is not disputed is merged already, outside the markers.
        for side, de in (("ours", "x"), ("theirs", "y")):
            expected = {"A": entry(de=unit(de), fr=unit("g")), "B": {}}
            self.assertEqual(self.settled(result, side), xcode(expected))

    def test_deleted_against_edited(self):
        for key in "ABC":  # first, middle and last place differ in commas
            base = {k: entry(de=unit(k)) for k in "ABC"}
            ours = {k: v for k, v in base.items() if k != key}
            theirs = dict(base, **{key: entry(de=unit("new"))})
            for left, right in ((ours, theirs), (theirs, ours)):
                result = self.conflict(base, left, right)
                self.assertEqual(strings(self.settled(result, "ours")), left)
                self.assertEqual(strings(self.settled(result, "theirs")), right)

    def test_only_key_deleted_against_edited(self):
        result = self.conflict({"A": {}}, {}, {"A": entry(de=unit("new"))})
        self.assertEqual(strings(self.settled(result, "ours")), {})
        self.assertEqual(strings(self.settled(result, "theirs")), {"A": entry(de=unit("new"))})

    def test_language_deleted_against_edited(self):
        base = {"A": entry(de=unit("a"), fr=unit("f"))}
        result = self.conflict(base, {"A": entry(de=unit("a"))}, {"A": entry(de=unit("a"), fr=unit("g"))})
        self.assertEqual(result.conflicts[0][0][-1], "fr")

    def test_plural_forms_of_one_language(self):
        base = {"A": entry(uk=plural(one="1", few="2", many="5"))}
        ours = {"A": entry(uk=plural(one="1!", few="2", many="5"))}
        theirs = {"A": entry(uk=plural(one="1", few="2!", many="5"))}
        result = self.conflict(base, ours, theirs)
        self.assertEqual(strings(self.settled(result, "ours")), ours)
        self.assertEqual(strings(self.settled(result, "theirs")), theirs)

    def test_state_and_text_are_not_mixed(self):
        base = {"A": entry(de=unit("a", "needs_review"))}
        ours = {"A": entry(de=unit("b", "needs_review"))}
        theirs = {"A": entry(de=unit("a", "translated"))}
        self.conflict(base, ours, theirs)

    def test_comment_and_its_flag_belong_together(self):
        base = {"A": {"comment": "c", "isCommentAutoGenerated": True}}
        ours = {"A": {"comment": "written by hand", "isCommentAutoGenerated": True}}
        theirs = {"A": {"comment": "c"}}
        result = self.conflict(base, ours, theirs, count=2)
        self.assertEqual(strings(self.settled(result, "ours")), ours)
        self.assertEqual(strings(self.settled(result, "theirs")), theirs)

    def test_source_language(self):
        ours, theirs = catalog({}, sourceLanguage="de"), catalog({}, sourceLanguage="fr")
        result = scm.merge(dump(catalog({})), dump(ours), dump(theirs))
        self.assertEqual(result.conflicts[0][0], ("sourceLanguage",))

    def test_base_is_shown_when_asked(self):
        args = {"A": entry(de=unit("old"))}, {"A": entry(de=unit("x"))}, {"A": entry(de=unit("y"))}
        self.assertNotIn(b"old", self.conflict(*args).data)
        text = self.conflict(*args, show_base=True).data
        self.assertIn(b"\n||||||| base\n", text)
        self.assertIn(b"old", text)

    def test_marker_size(self):
        args = {"A": entry(de=unit("old"))}, {"A": entry(de=unit("x"))}, {"A": entry(de=unit("y"))}
        self.assertIn(b"\n<<<<<<<<< ours\n", self.conflict(*args, size=9).data)


class Formatting(unittest.TestCase):
    BASE = {"A": entry(de=unit("a")), "E": {}}
    OURS = dict(BASE, B=entry(de=unit("b")))
    THEIRS = dict(BASE, C=entry(de=unit("c")), D={})
    ALL = dict(OURS, **THEIRS)

    STYLES = {
        "xcode": {},
        "four spaces": {"indent": "    ", "colon": ": ", "blank": False},
        "tabs": {"indent": "\t", "colon": ": ", "blank": False},
        "windows lines": {"newline": "\r\n"},
    }

    def test_each_style_is_kept(self):
        for name, style in self.STYLES.items():
            with self.subTest(name):
                data = [dump(catalog(s), **style) for s in (self.BASE, self.OURS, self.THEIRS)]
                self.assertEqual(scm.merge(*data).data, dump(catalog(self.ALL), **style))

    def test_pieces_of_another_style_are_converted_to_ours(self):
        for name, style in self.STYLES.items():
            for other, other_style in self.STYLES.items():
                with self.subTest(ours=name, theirs=other):
                    result = scm.merge(
                        dump(catalog(self.BASE), **other_style),
                        dump(catalog(self.OURS), **style),
                        dump(catalog(self.THEIRS), **other_style),
                    )
                    self.assertEqual(result.data, dump(catalog(self.ALL), **style))

    def test_one_line_file(self):
        ours = b'{"sourceLanguage":"en","strings":{"A":{},"B":{}},"version":"1.0"}'
        theirs = b'{"sourceLanguage":"en","strings":{"A":{"comment":"c"},"C":{}},"version":"1.0"}'
        base = b'{"sourceLanguage":"en","strings":{"A":{}},"version":"1.0"}'
        self.assertEqual(
            scm.merge(base, ours, theirs).data,
            b'{"sourceLanguage":"en","strings":{"A":{"comment":"c"},"B":{},"C":{}},"version":"1.0"}',
        )

    def test_one_line_file_with_conflict(self):
        make = '{{"sourceLanguage":"en","strings":{{"A":{{"comment":"{}"}},"B":{{}}}},"version":"1.0"}}'
        result = scm.merge(*(make.format(c).encode() for c in "xyz"))
        for side, comment in (("ours", "y"), ("theirs", "z")):
            text = scm.settle(result.data.decode(), side).encode()
            self.assertEqual(strings(text), {"A": {"comment": comment}, "B": {}})

    def test_spelling_order_bom_and_last_line_end_are_kept(self):
        def make(extra=""):
            return (
                '\ufeff{\n  "version" : "1.0",\n  "strings" : {\n'
                '    "Z\\/\\u00e9" : {\n\n    },\n\n' + extra + '    "a" : { "comment" : "x\\/y" }\n'
                '  },\n  "sourceLanguage" : "en"\n}\n\n'
            ).encode("utf-8")

        ours, theirs = make('    "O" : {\n\n    },\n'), make('    "T" : {\n\n    },\n')
        result = scm.merge(make(), ours, theirs).data
        self.assertEqual(
            result, make('    "O" : {\n\n    },\n    "T" : {\n\n    },\n')
        )

    def test_spaces_at_line_ends(self):
        make = (
            '{{ \n  "sourceLanguage" : "en", \n  "version" : "1.0", \n  "strings" : {{ \n    "A" : {{ \n      "comment" : "c", \n'
            '      "extractionState" : "{}", \n      "x" : 1 \n    }} \n  }} \n}}'
        )
        result = scm.merge(*(make.format(c).encode() for c in "xyz"))
        for side, letter in (("ours", "y"), ("theirs", "z")):
            settled = strings(scm.settle(result.data.decode(), side).encode())
            self.assertEqual(settled["A"]["extractionState"], letter)

    def test_a_key_spelled_differently_is_the_same_key(self):
        make = '{{"sourceLanguage": "en", "strings": {{{}}}, "version": "1.0"}}'
        base, ours, theirs = (
            make.format(keys).encode()
            for keys in ("", '"\\u0041": {}, "B": {}', '"A": {}, "C": {}')
        )
        self.assertEqual(strings(scm.merge(base, ours, theirs).data), {"A": {}, "B": {}, "C": {}})


class Refusals(unittest.TestCase):
    GOOD = xcode({"A": {}})
    OTHER = xcode({"A": {}, "B": {}})

    def refused(self, bad, pattern):
        for position in range(3):
            versions = [self.GOOD, self.OTHER, xcode({"C": {}})]
            versions[position] = bad
            with self.subTest(position=position), self.assertRaisesRegex(scm.CannotMerge, pattern):
                scm.merge(*versions)

    def test_damaged(self):
        for bad in (
            self.GOOD[:-3],
            self.GOOD + b"x",
            self.GOOD.replace(b" : ", b" "),
            b'{"strings": {"A": {},}}',
            b'{"strings": {"A": NaN}}',
            b'{"strings": {"A": 01}}',
            b'{"strings": {"A": "\t"}}',
            b'{"strings": {"A": "\\x"}}',
            b"[" * 100000,
            b'{"a":' * 100000,
        ):
            self.refused(bad, "cannot be read")

    def test_not_utf8(self):
        self.refused(b'{"strings": {"\xff": {}}}', "UTF-8")
        self.refused(self.GOOD.decode().encode("utf-16"), "UTF-8")

    def test_blank_base_is_not_an_added_file(self):
        for blank in (b" ", b"\n", b"\r\n\t", b"\xef\xbb\xbf"):
            with self.subTest(blank), self.assertRaisesRegex(scm.CannotMerge, "cannot be read"):
                scm.merge(blank, self.GOOD, self.OTHER)

    def test_merge_and_check_accept_the_same_files(self):
        import json

        for name in ("sourceLanguage", "version", "strings"):
            for value in (None, 1):
                bad = catalog({"A": {}})
                if value is None:
                    del bad[name]
                else:
                    bad[name] = value
                data = json.dumps(bad).encode()
                with self.subTest(name, value=value):
                    self.assertTrue(scm.check_data(data))
                    self.refused(data, "not a String Catalog")

    def test_size_limits(self):
        big = self.GOOD + b" " * 1000
        for limit, pattern in (("MAX_BYTES", "larger than"), ("MAX_VALUES", "more than")):
            value = len(self.OTHER) + 100 if limit == "MAX_BYTES" else 6
            bad = big if limit == "MAX_BYTES" else xcode({k: {} for k in "ABCDEFGH"})
            with mock.patch.object(scm, limit, value):
                self.refused(bad, pattern)
                self.assertRegex(scm.check_data(bad)[0][2], pattern)
                self.assertEqual(scm.check_data(self.OTHER), [])
        # Files are read up to the limit, and equal beginnings prove nothing.
        with mock.patch.object(scm, "MAX_BYTES", len(self.GOOD)):
            with self.assertRaisesRegex(scm.CannotMerge, "larger than"):
                scm.merge(big, self.GOOD, big)

    def test_repeated_keys(self):
        self.refused(b'{"strings": {"A": {}, "B": {}, "A": {}}}', 'twice: key "A"')
        self.refused(b'{"strings": {"A": {}, "\\u0041": {}}}', 'twice: key "A"')
        self.refused(
            b'{"strings": {"A": {"localizations": {"de": {}, "de": {}}}}}',
            'twice: key "A", language "de"',
        )

    def test_old_conflict_markers(self):
        self.refused(self.GOOD.replace(b"{\n\n", b"{\n<<<<<<< HEAD\n"), "conflict markers")

    def test_not_a_catalog(self):
        language = b'{"strings": {"A": {"localizations": {"de": 1}}}}'
        for bad in (b"[]", b"{}", b'{"strings": []}', b'{"strings": {"A": 1}}', language):
            self.refused(bad, "not a String Catalog")

    def test_one_changed_but_damaged_version(self):
        for versions in ((self.GOOD, self.GOOD, b"x"), (self.GOOD, b"x", self.GOOD), (self.GOOD, b"x", b"x")):
            with self.assertRaisesRegex(scm.CannotMerge, "cannot be read"):
                scm.merge(*versions)

    def test_failed_self_check_is_a_refusal(self):
        original = scm.Merger._member
        self.addCleanup(setattr, scm.Merger, "_member", original)
        scm.Merger._member = lambda self, level, path, b, o, t: (
            None if path[-1] == "B" else original(self, level, path, b, o, t)
        )
        with self.assertRaisesRegex(scm.CannotMerge, "self-check"):
            scm.merge(self.GOOD, self.OTHER, xcode({"A": {}, "C": {}}))


if __name__ == "__main__":
    unittest.main()
