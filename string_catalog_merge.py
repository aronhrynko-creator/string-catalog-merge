#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Merge String Catalog (.xcstrings) files in git by key and language.

One file, Python 3.9+, no dependencies, no network access.

How a merge works:

1. All three versions are parsed by a small JSON parser that remembers where
   every value sits in the original text.
2. Keys, entry fields and languages are merged one by one (three-way merge).
   A language of a key is never split: its text, state and plural forms belong
   together.
3. The result is assembled from pieces of the original text, so everything
   that was not touched stays byte for byte the same.
4. The result is read back with Python's own JSON parser and compared with
   what a three-way merge must produce. If anything differs, it is not used.
"""

import argparse
import gc
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile

__version__ = "0.1.0"

PROGRAM = "string-catalog-merge"
EXTENSION = ".xcstrings"

# Nesting in real catalogs stays below 20. The limit keeps hostile files from
# exhausting the Python stack.
MAX_DEPTH = 64

# The largest public catalog we know of has 541,000 lines, roughly 350,000 values.
# Each value costs memory, so a small but dense file could exhaust it. Larger
# files are left to git.
MAX_BYTES = 64 * 1024 * 1024
MAX_VALUES = 1500000


TOO_LARGE = "is larger than {} MB".format(MAX_BYTES // (1024 * 1024))


class CatalogError(Exception):
    """The file cannot be read as a String Catalog."""

    def __init__(self, message, line=None, column=None):
        super().__init__(message)
        self.message = message
        self.line = line
        self.column = column

    def __str__(self):
        if self.line is None:
            return self.message
        return "line {}, column {}: {}".format(self.line, self.column, self.message)


class CannotMerge(Exception):
    """The merge by key was refused; the reason is in the message."""


class CommandError(Exception):
    """A command cannot continue; the message is shown to the user."""


def printable(text, limit=None):
    """Make text from files and git safe to print to a terminal."""
    if limit is not None and len(text) > limit:
        text = text[: limit - 3] + "..."
    return "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape", "surrogatepass").decode("ascii")
        for ch in text
    )


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

_SPACE = re.compile(r"[ \t\n\r]*")
_STRING = re.compile(
    r'"[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*"'
)
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERAL = re.compile(r"true|false|null")
_MARKER = re.compile(r"^(?:<{7,}|\|{7,}|>{7,})(?: .*)?\r?$|^={7,}\r?$", re.MULTILINE)


class Node:
    """A JSON value and its place in the text.

    `value` is a list of Member for objects, a list of Node for arrays, the
    decoded text for strings and the original spelling for everything else.
    """

    __slots__ = ("doc", "kind", "start", "end", "value")

    def __init__(self, doc, kind, start, end, value):
        self.doc = doc
        self.kind = kind
        self.start = start
        self.end = end
        self.value = value

    @property
    def raw(self):
        return self.doc.text[self.start : self.end]


class Member:
    """One `"key" : value` pair of an object."""

    __slots__ = ("key", "before", "start", "key_end", "node")

    def __init__(self, key, before, start, key_end, node):
        self.key = key
        self.before = before  # where the whitespace in front of the key starts
        self.start = start
        self.key_end = key_end
        self.node = node


class Duplicate:
    __slots__ = ("path", "first", "second")

    def __init__(self, path, first, second):
        self.path = path
        self.first = first
        self.second = second


class Document:
    """A parsed catalog together with its text and formatting."""

    def __init__(self, data):
        self.bom = data.startswith(b"\xef\xbb\xbf")
        try:
            self.text = data[3 if self.bom else 0 :].decode("utf-8")
        except UnicodeDecodeError as error:
            raise CatalogError("the file is not valid UTF-8 (byte {})".format(error.start))
        self.duplicates = []
        self._empty_object = None
        self._values = 0
        start = self._skip(0)
        self.root = self._value(start, ())
        end = self._skip(self.root.end)
        if end != len(self.text):
            self._fail(end, "unexpected text after the end of the catalog")
        self.style = Style.detect(self)

    def position(self, offset):
        line = self.text.count("\n", 0, offset) + 1
        return line, offset - (self.text.rfind("\n", 0, offset) + 1) + 1

    def _fail(self, offset, message):
        raise CatalogError(message, *self.position(offset))

    def _skip(self, offset):
        return _SPACE.match(self.text, offset).end()

    def _string(self, offset, what):
        match = _STRING.match(self.text, offset)
        if match is None:
            self._fail(offset, "expected " + what)
        raw = match.group()
        return (json.loads(raw) if "\\" in raw else raw[1:-1]), match.end()

    def _value(self, offset, path):
        text = self.text
        self._values += 1
        if self._values > MAX_VALUES:
            self._fail(offset, "the file has more than {:,} values".format(MAX_VALUES))
        first = text[offset : offset + 1]
        if first == "{":
            return self._object(offset, path)
        if first == "[":
            return self._array(offset, path)
        if first == '"':
            value, end = self._string(offset, "a complete string")
            return Node(self, "string", offset, end, value)
        match = _NUMBER.match(text, offset) or _LITERAL.match(text, offset)
        if match is None:
            self._fail(offset, "expected a value" if first else "the file ends too early")
        return Node(self, "other", offset, match.end(), match.group())

    def _object(self, start, path):
        if len(path) >= MAX_DEPTH:
            self._fail(start, "the file is nested too deeply")
        text = self.text
        members = []
        seen = {}
        before = start + 1
        offset = self._skip(before)
        if text[offset : offset + 1] == "}":
            if self._empty_object is None:
                self._empty_object = text[before:offset]
            return Node(self, "object", start, offset + 1, members)
        while True:
            key, key_end = self._string(offset, "a key in double quotes")
            colon = self._skip(key_end)
            if text[colon : colon + 1] != ":":
                self._fail(colon, 'expected ":" after the key')
            node = self._value(self._skip(colon + 1), path + (key,))
            members.append(Member(key, before, offset, key_end, node))
            if key in seen:
                self.duplicates.append(Duplicate(path + (key,), seen[key], offset))
            else:
                seen[key] = offset
            offset = self._skip(node.end)
            mark = text[offset : offset + 1]
            if mark == "}":
                return Node(self, "object", start, offset + 1, members)
            if mark != ",":
                self._fail(offset, 'expected "," or "}"')
            before = offset + 1
            offset = self._skip(before)

    def _array(self, start, path):
        if len(path) >= MAX_DEPTH:
            self._fail(start, "the file is nested too deeply")
        text = self.text
        items = []
        offset = self._skip(start + 1)
        if text[offset : offset + 1] == "]":
            return Node(self, "array", start, offset + 1, items)
        while True:
            node = self._value(offset, path + ("[{}]".format(len(items)),))
            items.append(node)
            offset = self._skip(node.end)
            mark = text[offset : offset + 1]
            if mark == "]":
                return Node(self, "array", start, offset + 1, items)
            if mark != ",":
                self._fail(offset, 'expected "," or "]"')
            offset = self._skip(offset + 1)

    def structure_problem(self):
        """Return (offset, message) if this is valid JSON but not a catalog."""
        root = self.root
        if root.kind != "object":
            return root.start, "the catalog must be a JSON object"
        strings = find(root, "strings")
        if strings is None:
            return root.start, '"strings" is missing'
        for name in ("sourceLanguage", "version"):
            member = find(root, name)
            if member is None:
                return root.start, '"{}" is missing'.format(name)
            if member.node.kind != "string":
                return member.node.start, '"{}" must be a string'.format(name)
        if strings.node.kind != "object":
            return strings.node.start, '"strings" must be an object'
        for entry in strings.node.value:
            if entry.node.kind != "object":
                return entry.node.start, 'key "{}" must contain an object'.format(
                    printable(entry.key, 60)
                )
            languages = find(entry.node, "localizations")
            if languages is not None and languages.node.kind != "object":
                return languages.node.start, '"localizations" must be an object'
            for language in languages.node.value if languages is not None else ():
                if language.node.kind != "object":
                    return language.node.start, 'language "{}" must contain an object'.format(
                        printable(language.key, 30)
                    )
        return None


def find(node, key):
    for member in node.value:
        if member.key == key:
            return member
    return None


def same(a, b):
    """Compare two values. Key order and whitespace do not matter."""
    if a is b:
        return True
    if a is None or b is None or a.kind != b.kind:
        return False
    if a.kind in ("string", "other"):
        return a.value == b.value
    if a.raw == b.raw:
        return True
    if len(a.value) != len(b.value):
        return False
    if a.kind == "array":
        return all(same(x, y) for x, y in zip(a.value, b.value))
    other = {member.key: member.node for member in b.value}
    return all(m.key in other and same(m.node, other[m.key]) for m in a.value)


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------


class Style:
    """How a catalog is laid out: line ends, indentation, colons, empty objects."""

    def __init__(self, newline, indent, colon, gap, blank_lines):
        self.newline = newline
        self.indent = indent  # None means everything is on one line
        self.colon = colon
        self.gap = gap  # between members written on one line
        self.blank_lines = blank_lines  # line ends inside {}; None if unknown

    @classmethod
    def detect(cls, doc):
        newline = "\r\n" if "\r\n" in doc.text else "\n"
        blank = None if doc._empty_object is None else doc._empty_object.count("\n")
        if doc.root.kind != "object" or not doc.root.value:
            return cls(newline, "  ", " : ", " ", blank)
        members = doc.root.value
        first = members[0]
        space = doc.text[first.before : first.start]
        indent = space.rpartition("\n")[2] if "\n" in space else None
        colon = doc.text[first.key_end : first.node.start]
        gap = " "
        if indent is None and len(members) > 1:
            gap = doc.text[members[1].before : members[1].start]
        return cls(newline, indent, colon, gap, blank)

    def matches(self, other):
        return (self.newline, self.indent, self.colon) == (
            other.newline,
            other.indent,
            other.colon,
        ) and (
            self.blank_lines == other.blank_lines
            or self.blank_lines is None
            or other.blank_lines is None
        )

    def line(self, depth):
        return self.newline + (self.indent or "") * depth

    def empty(self, depth):
        blank = self.blank_lines
        if blank is None:
            # Xcode writes `"key" : {` followed by an empty line.
            blank = 2 if self.colon == " : " and self.indent is not None else 0
        if not blank:
            return "{}"
        return "{" + self.newline * (blank - 1) + self.line(depth) + "}"

    def write(self, node, depth):
        """Write a value in this style, keeping the spelling of its scalars."""
        if node.kind in ("string", "other"):
            return node.raw
        if not node.value:
            return self.empty(depth) if node.kind == "object" else "[]"
        parts = []
        for item in node.value:
            if node.kind == "object":
                key = node.doc.text[item.start : item.key_end]
                parts.append(key + self.colon + self.write(item.node, depth + 1))
            else:
                parts.append(self.write(item, depth + 1))
        left, right = "{}" if node.kind == "object" else "[]"
        if self.indent is None:
            return left + ("," + self.gap).join(parts) + right
        line = self.line(depth + 1)
        return left + line + ("," + line).join(parts) + self.line(depth) + right


# --------------------------------------------------------------------------
# Three-way merge
# --------------------------------------------------------------------------


class Conflict:
    """A member both sides changed differently. An absent side is None."""

    __slots__ = ("base", "ours", "theirs")

    def __init__(self, base, ours, theirs):
        self.base = base
        self.ours = ours
        self.theirs = theirs


class Merged:
    """An object assembled from both sides, laid out like our version of it."""

    __slots__ = ("node", "items")

    def __init__(self, node, items):
        self.node = node
        self.items = items


class Item:
    """A member of a merged object.

    `source` supplies the key and the whitespace around it. `value` is a Node,
    a Merged or a Conflict.
    """

    __slots__ = ("source", "value")

    def __init__(self, source, value):
        self.source = source
        self.value = value


# What the nested objects are at each level. Only these are merged member by
# member; everything else is taken whole.
ROOT, STRINGS, ENTRY, LANGUAGES = range(4)

# Xcode clears the flag when a person edits the comment, so the two fields
# only make sense together.
COMMENT_FIELDS = ("comment", "isCommentAutoGenerated")


def sort_key(key):
    """Approximate the order Xcode uses. It only decides where new keys go."""
    parts = re.split("([0-9]+)", key.casefold())
    for index in range(1, len(parts), 2):
        digits = parts[index].lstrip("0")
        parts[index] = (len(digits), digits)
    return parts, key


def merged_order(ours, theirs):
    """Order all keys: ours first, their new keys next to their neighbours."""
    our_keys = [m.key for m in ours]
    shared = set(our_keys)
    shared.intersection_update(m.key for m in theirs)
    added = {}
    anchor = None
    for member in theirs:
        if member.key in shared:
            anchor = member.key
        else:
            added.setdefault(anchor, []).append(member.key)
    order = []
    run = []

    def flush(anchor):
        new = added.get(anchor, [])
        i = j = 0
        while i < len(run) and j < len(new):
            if sort_key(new[j]) < sort_key(run[i]):
                order.append(new[j])
                j += 1
            else:
                order.append(run[i])
                i += 1
        order.extend(run[i:])
        order.extend(new[j:])
        run.clear()

    anchor = None
    for key in our_keys:
        if key in shared:
            flush(anchor)
            order.append(key)
            anchor = key
        else:
            run.append(key)
    flush(anchor)
    return order


class Merger:
    def __init__(self, base, ours, theirs):
        self.conflicts = []  # (path, Conflict)
        self.result = self._object(ROOT, (), base.root if base else None, ours.root, theirs.root)

    def _object(self, level, path, base, ours, theirs):
        old = {m.key: m for m in base.value} if base else {}
        our = {m.key: m for m in ours.value}
        their = {m.key: m for m in theirs.value}
        split_comment = level == ENTRY and self._comment_disputed(old, our, their)
        items = []
        for key in merged_order(ours.value, theirs.value):
            b, o, t = old.get(key), our.get(key), their.get(key)
            if split_comment and key in COMMENT_FIELDS:
                value = o.node if o and t and same(o.node, t.node) else Conflict(b, o, t)
            else:
                value = self._member(level, path + (key,), b, o, t)
            if value is None:
                continue
            if isinstance(value, Conflict):
                self.conflicts.append((path + (key,), value))
            items.append(Item(o or t, value))
        return Merged(ours, items)

    @staticmethod
    def _comment_disputed(old, our, their):
        def pick(side):
            return [side[f].node if f in side else None for f in COMMENT_FIELDS]

        def equal(x, y):
            return all(same(a, b) for a, b in zip(pick(x), pick(y)))

        return not (equal(our, their) or equal(old, our) or equal(old, their))

    def _member(self, level, path, b, o, t):
        base, ours, theirs = (m.node if m else None for m in (b, o, t))
        if same(ours, theirs):
            return ours
        if same(base, ours):
            return theirs
        if same(base, theirs):
            return ours
        key = path[-1]
        if level == ROOT and key == "strings":
            inner = STRINGS
        elif level == STRINGS:
            inner = ENTRY
        elif level == ENTRY and key == "localizations":
            inner = LANGUAGES
        else:
            inner = None
        nodes = [n for n in (base, ours, theirs) if n is not None]
        if (
            inner is not None
            and ours is not None
            and theirs is not None
            and all(n.kind == "object" for n in nodes)
        ):
            return self._object(inner, path, base, ours, theirs)
        return Conflict(b, o, t)


# --------------------------------------------------------------------------
# Writing the result
# --------------------------------------------------------------------------


class Labels:
    def __init__(self, ours="ours", base="base", theirs="theirs", size=7, show_base=False):
        self.ours = ours
        self.base = base
        self.theirs = theirs
        self.size = size
        self.show_base = show_base


class Writer:
    """Turns a merge result into text.

    With `side` set to "ours" or "theirs" every conflict is settled in favour
    of that side. With `side` None conflicts get markers.
    """

    def __init__(self, ours, labels, side=None):
        self.style = ours.style
        self.labels = labels
        self.side = side

    def node(self, node, depth):
        if node.doc.style is self.style or self.style.matches(node.doc.style):
            return node.raw
        return self.style.write(node, depth)

    def member(self, item, depth, side):
        """Return the text of a member, or None if this side does not have it."""
        source, value = item.source, item.value
        if isinstance(value, Conflict):
            source = getattr(value, side)
            if source is None:
                return None
            value = source.node
        doc = source.node.doc
        if doc.style is self.style:
            head = doc.text[source.start : source.node.start]
        else:
            head = doc.text[source.start : source.key_end] + self.style.colon
        if isinstance(value, Merged):
            return head + self.object(value, depth, side)
        return head + self.node(value, depth)

    def object(self, merged, depth, side):
        node, items = merged.node, merged.items
        text = node.doc.text
        line = self.style.line(depth + 1)
        if node.value:
            first = node.value[0]
            inline = "\n" not in text[first.before : first.start]
            tail = text[_end_of_members(node) : node.end - 1]
        else:
            inline = self.style.indent is None
            tail = "" if inline else self.style.line(depth)

        def space(item, index):
            if inline:
                return self.style.gap if index else ""
            if item.source.node.doc is node.doc:
                return text[item.source.before : item.source.start]
            return line

        def join(chosen, which):
            """Write members; each gets a comma except the last of the object."""
            result = []
            for index, item in chosen:
                body = self.member(item, depth + 1, which)
                if body is not None:
                    result.append((space(item, index), body))
            return result

        if side is not None:
            parts = join(enumerate(items), side)
            if not parts:
                return node.raw if not node.value else self.style.empty(depth)
            return "{" + ",".join(before + body for before, body in parts) + tail + "}"

        if not items:
            return node.raw if not node.value else self.style.empty(depth)

        # Whoever settles a conflict keeps one side and deletes the markers.
        # That must leave valid JSON, commas included. Up to the last member
        # that is certain to stay, commas follow members as usual. After it
        # every member may disappear, so each one brings its comma in front.
        # If no member is certain to stay, they all share one pair of markers.
        stays = [index for index, item in enumerate(items) if not self._can_vanish(item)]
        anchor = stays[-1] if stays else None
        newline = self.style.newline
        labels = self.labels
        out = ["{"]
        after_marker = False

        def own_line(before):
            """Whitespace that ends a marker line without adding to it."""
            return before.lstrip(" \t") if "\n" in before else newline

        def region(chosen, comma_before=False, comma_after=False):
            sides = [("<", labels.ours, "ours")]
            if labels.show_base:
                sides.append(("|", labels.base, "base"))
            sides.append(("=", "", "theirs"))
            for mark, label, which in sides:
                out.append(newline + mark * labels.size + (" " + label if label else ""))
                parts = join(chosen, which)
                for number, (before, body) in enumerate(parts):
                    before = own_line(before)
                    comma = comma_after or number < len(parts) - 1
                    out.append(
                        before + ("," + before if comma_before else "") + body + "," * comma
                    )
            out.append(newline + ">" * labels.size + " " + labels.theirs)

        if anchor is None:
            region(list(enumerate(items)))
            after_marker = True
            items = []
        for index, item in enumerate(items):
            if isinstance(item.value, Conflict):
                region([(index, item)], comma_before=index > anchor, comma_after=index < anchor)
                after_marker = True
                continue
            before = space(item, index)
            if after_marker:
                before = own_line(before)
            after_marker = False
            out.append(before + self.member(item, depth + 1, None) + "," * (index < anchor))
        if after_marker:
            tail = tail.lstrip(" \t") if "\n" in tail else newline + tail
        out.append(tail + "}")
        return "".join(out)

    @staticmethod
    def _can_vanish(item):
        value = item.value
        return isinstance(value, Conflict) and (value.ours is None or value.theirs is None)


def _end_of_members(node):
    return node.value[-1].node.end


def settle(text, side):
    """Keep one side of every conflict, as a person resolving it would."""
    kept = []
    current = None
    for line in text.split("\n"):
        if _MARKER.match(line):
            current = {"<": "ours", "|": "base", "=": "theirs", ">": None}[line[0]]
        elif current is None or current == side:
            kept.append(line)
    return "\n".join(kept)


# --------------------------------------------------------------------------
# Checking the result with an independent parser
# --------------------------------------------------------------------------


def _plain(text):
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("repeated key")
        return result

    def constant(name):
        raise ValueError(name)

    return json.loads(
        text,
        object_pairs_hook=pairs,
        parse_int=lambda raw: ("number", raw),
        parse_float=lambda raw: ("number", raw),
        parse_constant=constant,
    )


_ABSENT = object()


def _expected(base, ours, theirs, side, level=ROOT):
    """A second, independent description of the merge rules on plain values."""

    def choose(b, o, t):
        if o == t or b == t:
            return o
        if b == o:
            return t
        return o if side == "ours" else t

    result = {}
    for key in set(ours) | set(theirs):
        b, o, t = (d.get(key, _ABSENT) for d in (base, ours, theirs))
        deeper = {
            ROOT: key == "strings",
            STRINGS: True,
            ENTRY: key == "localizations",
            LANGUAGES: False,
        }[level]
        if level == ENTRY and key in COMMENT_FIELDS:
            groups = [
                tuple(d.get(f, _ABSENT) for f in COMMENT_FIELDS) for d in (base, ours, theirs)
            ]
            value = choose(*groups)[COMMENT_FIELDS.index(key)]
        elif (
            deeper
            and isinstance(o, dict)
            and isinstance(t, dict)
            and (b is _ABSENT or isinstance(b, dict))
            and not (o == t or b == o or b == t)
        ):
            value = _expected({} if b is _ABSENT else b, o, t, side, level + 1)
        else:
            value = choose(b, o, t)
        if value is not _ABSENT:
            result[key] = value
    return result


class Result:
    def __init__(self, data, conflicts):
        self.data = data
        self.conflicts = conflicts  # (path, Conflict)


def _read(data, name):
    marker = _MARKER.search(data.decode("utf-8", "replace"))
    if marker:
        line = marker.string.count("\n", 0, marker.start()) + 1
        raise CannotMerge("{} contains conflict markers (line {})".format(name, line))
    try:
        doc = Document(data)
    except CatalogError as error:
        raise CannotMerge("{} cannot be read: {}".format(name, error))
    if doc.duplicates:
        repeat = doc.duplicates[0]
        raise CannotMerge(
            "{} contains a key twice: {} (lines {} and {})".format(
                name,
                describe(repeat.path),
                doc.position(repeat.first)[0],
                doc.position(repeat.second)[0],
            )
        )
    problem = doc.structure_problem()
    if problem:
        raise CannotMerge(
            "{} is not a String Catalog: line {}: {}".format(
                name, doc.position(problem[0])[0], problem[1]
            )
        )
    return doc


def merge(base, ours, theirs, labels=None):
    """Merge three versions given as bytes.

    Raises CannotMerge when any version is damaged or ambiguous. An empty base
    means that both sides added the file.
    """
    labels = labels or Labels()
    # Parsing makes millions of small objects and no garbage. Without the
    # collector large files merge twice as fast.
    collecting = gc.isenabled()
    gc.disable()
    try:
        return _merge(base, ours, theirs, labels)
    finally:
        if collecting:
            gc.enable()


def _merge(base, ours, theirs, labels):
    # Files are read only up to the limit, so this must come before comparing.
    for data, name in ((base, "the common ancestor"), (ours, "our version"), (theirs, "their version")):
        if len(data) > MAX_BYTES:
            raise CannotMerge("{} {}".format(name, TOO_LARGE))
    if ours == theirs or base == theirs or base == ours:
        only = theirs if base == ours else ours
        _read(only, "the only changed version")
        return Result(only, [])
    base_doc = _read(base, "the common ancestor") if base else None
    our_doc = _read(ours, "our version")
    their_doc = _read(theirs, "their version")
    merger = Merger(base_doc, our_doc, their_doc)

    root = our_doc.root
    head, foot = our_doc.text[: root.start], our_doc.text[root.end :]

    def write(side):
        return head + Writer(our_doc, labels, side).object(merger.result, 0, side) + foot

    marked = write(None if merger.conflicts else "ours")

    plain = [_plain(d.text) if d else {} for d in (base_doc, our_doc, their_doc)]
    for side in ("ours", "theirs") if merger.conflicts else ("ours",):
        text = settle(marked, side) if merger.conflicts else marked
        try:
            correct = _plain(text) == _expected(*plain, side=side)
        except ValueError:
            correct = False
        if not correct:
            raise CannotMerge("the merged file did not pass the self-check (please report this)")

    data = (b"\xef\xbb\xbf" if our_doc.bom else b"") + marked.encode("utf-8")
    return Result(data, merger.conflicts)


def describe(path):
    """Name a place in the catalog the way a person would."""
    if path and path[0] == "strings" and len(path) > 1:
        text = 'key "{}"'.format(printable(path[1], 60))
        rest = path[2:]
        if rest and rest[0] == "localizations" and len(rest) > 1:
            text += ', language "{}"'.format(printable(rest[1], 30))
            rest = rest[2:]
        if rest:
            text += ", " + printable(".".join(rest), 80)
        return text
    return '"{}"'.format(printable(".".join(path), 80))


def describe_conflict(path, conflict, labels):
    ours, theirs = printable(labels.ours, 60), printable(labels.theirs, 60)
    if conflict.ours is None and conflict.base is not None:
        what = "deleted in {}, changed in {}".format(ours, theirs)
    elif conflict.theirs is None and conflict.base is not None:
        what = "changed in {}, deleted in {}".format(ours, theirs)
    elif conflict.base is None:
        what = "added differently in {} and {}".format(ours, theirs)
    else:
        what = "changed differently in {} and {}".format(ours, theirs)
    return "{}: {}".format(describe(path), what)


# --------------------------------------------------------------------------
# Files and git
# --------------------------------------------------------------------------


def say(message=""):
    print(message, file=sys.stderr)


def read_file(path):
    with open(path, "rb") as handle:
        return handle.read()


def read_catalog(path):
    """Read a catalog, but never much more than the limit."""
    with open(path, "rb") as handle:
        return handle.read(MAX_BYTES + 1)


def write_file(path, data):
    """Replace a file in one step: it holds either the old or the new bytes."""
    path = os.path.realpath(path)
    try:
        info = os.stat(path)
    except FileNotFoundError:
        mask = os.umask(0)
        os.umask(mask)
        mode = 0o666 & ~mask
    else:
        if not stat.S_ISREG(info.st_mode):
            raise CommandError("not a regular file: " + printable(path))
        mode = stat.S_IMODE(info.st_mode)
    handle, temporary = tempfile.mkstemp(prefix=".scm-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.chmod(temporary, mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    sync_folder(os.path.dirname(path))


def sync_folder(path):
    """Ask the system to store a rename on disk. The file is complete anyway."""
    if os.name != "posix":
        return
    try:
        handle = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass  # some file systems cannot do this for folders
    finally:
        os.close(handle)


def run_git(arguments, repo=None, data=b""):
    """Run git without a shell. Returns (exit code, output bytes, error text)."""
    environment = None
    command = ["git"]
    if repo is not None:
        # GIT_DIR and similar variables would redirect us to another repository.
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        command += ["-C", repo]
    try:
        done = subprocess.run(
            command + arguments,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
    except OSError as error:
        raise CommandError("cannot run git: {}".format(error.strerror))
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace").strip()


# --------------------------------------------------------------------------
# The merge driver (called by git)
# --------------------------------------------------------------------------

DRIVER_ARGUMENTS = "driver %O %A %B %L %P %X %Y"
MAX_LISTED = 20


def clean_label(label, default):
    # git older than 2.44 does not know %X and %Y and passes them unchanged.
    if not label or label in ("%X", "%Y"):
        return default
    return printable(label, 120)


def merge_lines(base, ours, theirs, labels):
    """Merge line by line like git does without a driver. None if impossible."""
    command = ["merge-file", "-p", "--marker-size=" + str(labels.size)]
    if labels.show_base:
        command.append("--diff3")
    for label in (labels.ours, labels.base, labels.theirs):
        command += ["-L", label]
    try:
        code, output, _ = run_git(command + ["--", ours, base, theirs])
    except CommandError:
        return None
    return output if 0 <= code <= 127 else None


def command_driver(arguments):
    """Exit code 0: merged. 1: a person has to look at the file."""
    base, ours, theirs = arguments[:3]
    extra = list(arguments[3:]) + [""] * 4
    name = printable(extra[1] or ours)
    size = int(extra[0]) if re.fullmatch("[0-9]{1,3}", extra[0]) else 7
    code, output, _ = run_git(["config", "--get", "merge.conflictStyle"])
    labels = Labels(
        clean_label(extra[2], "ours"),
        "base",
        clean_label(extra[3], "theirs"),
        max(size, 7),
        code == 0 and output.strip() in (b"diff3", b"zdiff3"),
    )
    try:
        result = merge(read_catalog(base), read_catalog(ours), read_catalog(theirs), labels)
    except CannotMerge as reason:
        say("{}: {}: not merged by key.".format(PROGRAM, name))
        say("  Reason: {}.".format(reason))
        text = merge_lines(base, ours, theirs, labels)
        if text is None:
            say("  The file still contains only our version.")
        else:
            write_file(ours, text)
            say("  It was merged line by line instead, as git does on its own.")
        say("  Review the file before you run git add.")
        return 1
    write_file(ours, result.data)
    if not result.conflicts:
        say("{}: {}: merged by key.".format(PROGRAM, name))
        return 0
    report_conflicts(name, result.conflicts, labels)
    return 1


def report_conflicts(name, conflicts, labels):
    count = len(conflicts)
    say("{}: {}: {} to settle by hand:".format(
        PROGRAM, name, "1 conflict" if count == 1 else "{} conflicts".format(count)
    ))
    for path, conflict in conflicts[:MAX_LISTED]:
        say("  " + describe_conflict(path, conflict, labels))
    if count > MAX_LISTED:
        say("  ... and {} more".format(count - MAX_LISTED))


# --------------------------------------------------------------------------
# Commands for people
# --------------------------------------------------------------------------


def command_merge(options):
    try:
        versions = [read_catalog(p) for p in (options.base, options.ours, options.theirs)]
    except OSError as error:
        raise CommandError("cannot read {}: {}".format(printable(error.filename), error.strerror))
    labels = Labels(show_base=options.diff3)
    try:
        result = merge(*versions, labels=labels)
    except CannotMerge as reason:
        raise CommandError("nothing was written: {}".format(reason))
    if options.output:
        write_file(options.output, result.data)
    else:
        sys.stdout.buffer.write(result.data)
        sys.stdout.buffer.flush()
    if result.conflicts:
        report_conflicts(printable(options.output or "result"), result.conflicts, labels)
        return 1
    return 0


def check_data(data):
    """Return problems as (line, column, message)."""
    if len(data) > MAX_BYTES:
        return [(1, 1, "not checked: the file " + TOO_LARGE)]
    text = data.decode("utf-8", "replace")
    markers = [
        (text.count("\n", 0, m.start()) + 1, 1, "conflict marker: " + printable(m.group().strip(), 60))
        for m in _MARKER.finditer(text)
    ]
    if markers:
        return markers
    try:
        doc = Document(data)
    except CatalogError as error:
        return [(error.line or 1, error.column or 1, "damaged file: " + error.message)]
    problems = []
    for repeat in doc.duplicates:
        line, column = doc.position(repeat.second)
        first = doc.position(repeat.first)[0]
        problems.append(
            (line, column, "repeated: {} (first on line {})".format(describe(repeat.path), first))
        )
    problem = doc.structure_problem()
    if problem:
        problems.append(doc.position(problem[0]) + ("not a String Catalog: " + problem[1],))
    return problems


def find_catalogs(paths):
    for path in paths:
        if os.path.isfile(path):
            yield path
        elif os.path.isdir(path):
            for folder, folders, files in os.walk(path, onerror=_walk_error):
                folders[:] = sorted(f for f in folders if f != ".git")
                for name in sorted(files):
                    full = os.path.join(folder, name)
                    if name.lower().endswith(EXTENSION) and os.path.isfile(full):
                        yield full
        else:
            raise CommandError("no such file or folder: " + printable(path))


def _walk_error(error):
    raise CommandError("cannot read {}: {}".format(printable(error.filename), error.strerror))


def command_check(options):
    checked = bad = 0
    for path in find_catalogs(options.paths or ["."]):
        checked += 1
        try:
            problems = check_data(read_catalog(path))
        except OSError as error:
            problems = [(1, 1, "cannot read: " + str(error.strerror))]
        bad += bool(problems)
        for line, column, message in problems:
            print("{}:{}:{}: error: {}".format(printable(path), line, column, message))
    if not checked:
        raise CommandError("no {} files found, nothing was checked".format(EXTENSION))
    files = "1 file" if checked == 1 else "{} files".format(checked)
    print("Checked {}: {}.".format(files, "{} with problems".format(bad) if bad else "no problems"))
    return 1 if bad else 0


SECTION = "merge." + PROGRAM
DRIVER_TITLE = "Merge String Catalogs by key and language"
ATTRIBUTE_LINE = "*{} merge={}".format(EXTENSION, PROGRAM)
BLOCK_END = "# {}: end".format(PROGRAM)


def block_begin(notes):
    return "# {}: begin{}".format(PROGRAM, " ({})".format(", ".join(notes)) if notes else "")


BLOCK = re.compile(
    re.escape(block_begin([]))
    + r"(?: \(([a-z, ]+)\))?\n"
    + re.escape(ATTRIBUTE_LINE + "\n" + BLOCK_END)
    + r"\n"
)
NEW_FOLDER, NEW_FILE, NEW_LINE = "created folder", "created file", "added line end"


class Repository:
    def __init__(self, path):
        if not os.path.isdir(path):
            raise CommandError("no such folder: " + printable(path))
        # git resolves symbolic links, so ".." in its answers must be applied to
        # the real path. Otherwise we could write into another repository.
        self.path = os.path.realpath(path)
        self._git("rev-parse", "--git-dir")
        self.config = self._path("config")
        self.attributes = self._path("info/attributes")
        # A linked file or folder would take our changes somewhere else.
        common = os.path.realpath(os.path.join(self.path, self._line("--git-common-dir")))
        for path in (self.config, self.attributes):
            real = os.path.realpath(path)
            if os.path.commonprefix([real, common + os.sep]) != common + os.sep:
                raise CommandError(
                    "{} leads outside this repository, to {}; change it by hand".format(
                        printable(path), printable(real)
                    )
                )

    def _git(self, *arguments):
        code, output, error = run_git(list(arguments), self.path)
        if code != 0:
            raise CommandError("git: " + (printable(error, 400) or "failed"))
        return output

    def _path(self, name):
        return os.path.normpath(os.path.join(self.path, self._line("--git-path", name)))

    def _line(self, *arguments):
        found = os.fsdecode(self._git("rev-parse", *arguments))
        return found[:-1] if found.endswith("\n") else found

    def get(self, name):
        code, output, error = run_git(
            ["config", "--local", "--null", "--get-all", SECTION + "." + name], self.path
        )
        if code == 1:
            return []
        if code != 0:
            raise CommandError("git: " + printable(error, 400))
        return [os.fsdecode(v) for v in output.split(b"\0")[:-1]]

    def set(self, name, value):
        self._git("config", "--local", SECTION + "." + name, value)

    def unset(self, name):
        self._git("config", "--local", "--unset", SECTION + "." + name)

    def read_attributes(self):
        if os.path.islink(self.attributes):
            raise CommandError(printable(self.attributes) + " is a symbolic link; edit it by hand")
        try:
            return read_file(self.attributes).decode("utf-8", "surrogateescape")
        except FileNotFoundError:
            return None

    def write_attributes(self, text):
        write_file(self.attributes, text.encode("utf-8", "surrogateescape"))

    def other_driver(self):
        """Find a file that already has another merge setting: (file, setting)."""
        code, files, _ = run_git(["ls-files", "-z", "--", ":(top)*" + EXTENSION], self.path)
        names = os.fsencode("Localizable" + EXTENSION) + b"\0" + (files if code == 0 else b"")
        code, output, error = run_git(["check-attr", "-z", "--stdin", "merge"], self.path, names)
        if code != 0:
            raise CommandError("git: " + printable(error, 400))
        fields = [os.fsdecode(f) for f in output.split(b"\0")]
        for name, setting in zip(fields[::3], fields[2::3]):
            if setting not in ("unspecified", PROGRAM):
                return name, setting
        return None

    def contains(self, path):
        code, output, _ = run_git(["rev-parse", "--show-toplevel"], self.path)
        if code != 0:
            return False  # a bare repository has no files of its own
        top = os.path.realpath(os.fsdecode(output[:-1]))
        try:
            return os.path.commonpath([top, path]) == top
        except ValueError:  # different drives on Windows
            return False


def driver_command(python, script):
    # git passes this line to a shell and expands %-sequences in it. -I makes
    # Python ignore PYTHON* variables and modules lying in the repository.
    words = [python, "-I", script]
    return " ".join(shlex.quote(w).replace("%", "%%") for w in words) + " " + DRIVER_ARGUMENTS


def written_by_us(name, values):
    if len(values) != 1:
        return False
    if name == "name":
        return values[0] == DRIVER_TITLE
    # Python and the program could have been moved, so their paths may differ.
    # Everything else has to be exactly what install writes.
    try:
        words = shlex.split(values[0])
    except ValueError:
        return False
    if len(words) < 3:
        return False
    python, script = (word.replace("%%", "%") for word in (words[0], words[2]))
    known = ("string_catalog_merge.py", os.path.basename(os.path.realpath(__file__)))
    return os.path.basename(script) in known and values[0] == driver_command(python, script)


def confirm(options):
    if options.dry_run:
        print("Dry run: nothing was changed.")
        return False
    if options.yes:
        return True
    if not sys.stdin.isatty():
        raise CommandError("nothing was changed: run again with --yes to apply this")
    try:
        answer = input("Apply these changes? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
        print()
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("Nothing was changed.")
    return False


def show_lines(title, lines):
    print(title)
    for line in lines:
        print("    " + printable(line))
    print()


def command_install(options):
    repo = Repository(options.repo)
    if not sys.executable:
        raise CommandError("cannot find the path to Python")
    if repo.contains(os.path.realpath(__file__)):
        # Switching branches would replace or remove the program, and a branch
        # from someone else could bring its own code.
        raise CommandError(
            "this copy of the program lies inside the repository; "
            "run install from a copy outside of it"
        )
    wanted = [("name", DRIVER_TITLE), ("driver", driver_command(os.path.abspath(sys.executable), os.path.realpath(__file__)))]
    changes = []
    for name, value in wanted:
        current = repo.get(name)
        if current == [value]:
            continue
        if current and not written_by_us(name, current):
            raise CommandError(
                "{}.{} is already set to something else; remove it first".format(SECTION, name)
            )
        changes.append((name, value))

    text = repo.read_attributes()
    block = None
    if text is None or not BLOCK.search(text):
        if text is not None and block_begin([]) in text:
            raise CommandError(
                "our lines in {} were edited; remove them by hand first".format(
                    printable(repo.attributes)
                )
            )
        other = repo.other_driver()
        if other:
            raise CommandError(
                "git attributes already set merge={} for {}; remove that rule first".format(
                    printable(other[1], 60), printable(other[0], 200)
                )
            )
        notes = []
        if text is None:
            if not os.path.isdir(os.path.dirname(repo.attributes)):
                notes.append(NEW_FOLDER)
            notes.append(NEW_FILE)
        elif text and not text.endswith("\n"):
            notes.append(NEW_LINE)
        block = "{}\n{}\n{}\n".format(block_begin(notes), ATTRIBUTE_LINE, BLOCK_END)

    print("Repository: " + printable(repo.path))
    print()
    if not changes and block is None:
        print("Already installed, nothing to change.")
        return 0
    if changes:
        show_lines(
            "Set in {}:".format(printable(repo.config)),
            ['[merge "{}"]'.format(PROGRAM)] + ["    {} = {}".format(*c) for c in changes],
        )
    if block is not None:
        show_lines("Add to {}:".format(printable(repo.attributes)), block.splitlines())
    print("Nothing else is touched: no global git settings, no files of the project.")
    if not confirm(options):
        return 0

    for name, value in changes:
        repo.set(name, value)
    if block is not None:
        os.makedirs(os.path.dirname(repo.attributes), exist_ok=True)
        text = text or ""
        repo.write_attributes(text + ("\n" if text and not text.endswith("\n") else "") + block)
    print('Installed. To undo, run the same command with "uninstall".')
    return 0


def command_uninstall(options):
    repo = Repository(options.repo)
    text = repo.read_attributes()
    match = BLOCK.search(text) if text is not None else None
    if text is not None and match is None and block_begin([]) in text:
        raise CommandError(
            "our lines in {} were edited; remove them by hand".format(printable(repo.attributes))
        )
    remove = []
    for name in ("name", "driver"):
        current = repo.get(name)
        if not current:
            continue
        if written_by_us(name, current):
            remove.append((name, current[0]))
        else:
            say("Left alone, it was changed by someone: {}.{}".format(SECTION, name))

    print("Repository: " + printable(repo.path))
    print()
    if match is None and not remove:
        print("Not installed here, nothing to remove.")
        return 0
    if match:
        show_lines("Remove from {}:".format(printable(repo.attributes)), match.group().splitlines())
    if remove:
        show_lines(
            "Remove from {}:".format(printable(repo.config)),
            ['[merge "{}"]'.format(PROGRAM)] + ["    {} = {}".format(*r) for r in remove],
        )
    if not confirm(options):
        return 0

    if match:
        notes = (match.group(1) or "").split(", ")
        before, after = text[: match.start()], text[match.end() :]
        if NEW_LINE in notes and not after and before.endswith("\n"):
            before = before[:-1]
        if NEW_FILE in notes and not before + after:
            os.unlink(repo.attributes)
            if NEW_FOLDER in notes:
                try:
                    os.rmdir(os.path.dirname(repo.attributes))
                except OSError:
                    pass  # someone else keeps files there now
        else:
            repo.write_attributes(before + after)
    for name, _ in remove:
        repo.unset(name)
    print("Removed.")
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error(printable(message))  # it may quote a file name


def build_parser():
    parser = Parser(
        prog=PROGRAM,
        description="Merge String Catalog ({}) files in git by key and language.".format(EXTENSION),
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.required = True

    for name, function, text in (
        ("install", command_install, "use this program for merges in one git repository"),
        ("uninstall", command_uninstall, "undo install"),
    ):
        sub = commands.add_parser(name, help=text, description=text[0].upper() + text[1:] + ".")
        sub.add_argument("--repo", default=".", metavar="FOLDER", help="the repository (default: .)")
        sub.add_argument("--dry-run", action="store_true", help="show the changes and stop")
        sub.add_argument("--yes", action="store_true", help="do not ask for confirmation")
        sub.set_defaults(function=function)

    sub = commands.add_parser(
        "check",
        help="find conflict markers, repeated keys and damaged files",
        description="Find conflict markers, repeated keys and damaged files. Changes nothing.",
        epilog="Exit codes: 0 no problems, 1 problems found, 2 nothing could be checked.",
    )
    sub.add_argument("paths", nargs="*", metavar="PATH", help="files or folders (default: .)")
    sub.set_defaults(function=command_check)

    sub = commands.add_parser(
        "merge",
        help="merge three files without git",
        description="Merge three files without git.",
        epilog="Exit codes: 0 merged, 1 merged with conflicts, 2 nothing was written.",
    )
    sub.add_argument("base", help="the common ancestor")
    sub.add_argument("ours")
    sub.add_argument("theirs")
    sub.add_argument("-o", "--output", metavar="FILE", help="write here instead of the screen")
    sub.add_argument("--diff3", action="store_true", help="show the old text in conflicts too")
    sub.set_defaults(function=command_merge)
    return parser


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else list(arguments)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    # git calls the driver. File names may look like options, so argparse must
    # not see them.
    if arguments[:1] == ["driver"] and len(arguments) >= 4:
        try:
            return command_driver(arguments[1:])
        except Exception as error:  # never let git treat a crash as a merge
            say("{}: {}: {}".format(PROGRAM, type(error).__name__, printable(str(error), 300)))
            say("  The file was not merged and still contains our version.")
            return 1
    options = build_parser().parse_args(arguments)
    try:
        return options.function(options)
    except CommandError as error:
        say("{}: {}".format(PROGRAM, error))
        return 2
    except OSError as error:
        say("{}: {}".format(PROGRAM, printable(str(error), 300)))
        return 2


if __name__ == "__main__":
    sys.exit(main())
