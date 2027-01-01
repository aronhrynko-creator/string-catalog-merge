# string-catalog-merge

Merges String Catalog files (`.xcstrings`) in git by key and language instead of by line.

[Русская версия](README.ru.md)

A String Catalog keeps every text of an app, in every language, in one large JSON file. When two people add different texts, git often reports a conflict although there is nothing to argue about. This program plugs into git and merges such files by meaning:

- different keys, or different languages of one key, are merged without questions;
- a text that was really changed in two ways is left to you, with ordinary conflict markers around that one language;
- everything that was not touched stays byte for byte as it was.

It is one Python file without dependencies. It needs Python 3.9 or newer and git, no administrator rights and no network.

## Example

On `main` someone added the key `Edit`, a Spanish translation of `Cancel` and changed the German `Hello`. On `feature` someone added `Delete`, a French translation of `Cancel` and changed the same German `Hello` in another way.

Plain git marks four conflicts. With the program installed one remains, the real one:

```console
$ git merge feature
string-catalog-merge: Localizable.xcstrings: 1 conflict to settle by hand:
  key "Hello", language "de": changed differently in HEAD and feature
Auto-merging Localizable.xcstrings
CONFLICT (content): Merge conflict in Localizable.xcstrings
Automatic merge failed; fix conflicts and then commit the result.
```

This is how it looks in the file. `Cancel`, `Delete` and `Edit` are already merged above it:

```
    "Hello" : {
      "localizations" : {
<<<<<<< HEAD
        "de" : {
          "stringUnit" : {
            "state" : "translated",
            "value" : "Hallo!"
          }
        },
=======
        "de" : {
          "stringUnit" : {
            "state" : "translated",
            "value" : "Guten Tag"
          }
        },
>>>>>>> feature
        "fr" : {
```

Keep one side, delete the three marker lines, and the file is valid again. Commas are placed so that this works for either side. If a disputed key is the last one in the file, its comma stands on a separate line inside the markers.

## Install

The program is not on PyPI yet. Download `string_catalog_merge.py`, put it where it can stay, outside your repository, and run this inside the repository:

```bash
python3 /path/to/string_catalog_merge.py install
```

It shows what it is going to change and asks first:

```console
Repository: /path/to/app

Set in /path/to/app/.git/config:
    [merge "string-catalog-merge"]
        name = Merge String Catalogs by key and language
        driver = /usr/bin/python3 -I /path/to/string_catalog_merge.py driver %O %A %B %L %P %X %Y

Add to /path/to/app/.git/info/attributes:
    # string-catalog-merge: begin (created file)
    *.xcstrings merge=string-catalog-merge
    # string-catalog-merge: end

Nothing else is touched: no global git settings, no files of the project.
Apply these changes? [y/N]
```

`--dry-run` only shows the changes, `--yes` does not ask, `--repo FOLDER` chooses another repository.

After that `git merge`, `git rebase`, `git cherry-pick` and `git stash pop` use the program on their own. Git settings are not shared through a repository, so everyone on the team runs `install` once. If you move the program, run `install` again.

Already in the middle of a conflict? Run `install`, then `git checkout --merge -- path/to/Localizable.xcstrings`. This merges the file again and **discards edits you made in it since the conflict**.

To undo, run the same command with `uninstall`. It removes the settings and lines that `install` added and leaves everything else.

## The merge button on GitHub

**This program cannot fix it.** GitHub does not run custom merge programs on its servers, so its site will still report conflicts in these files. Merge the main branch into yours on your own computer and push the result.

Merges made on the site, or by someone without the program, can also go wrong silently: when two branches add the same key in different places, git keeps both copies and reports no conflict. That is what `check` is for.

## Check files in CI

`check` looks for conflict markers, repeated keys and damaged files. It changes nothing:

```console
$ python3 -I string_catalog_merge.py check
./Localizable.xcstrings:48:1: error: conflict marker: <<<<<<< HEAD
./Localizable.xcstrings:55:1: error: conflict marker: =======
./Localizable.xcstrings:62:1: error: conflict marker: >>>>>>> feature
Checked 1 file: 1 with problems.
```

The exit code is 0 when all is well, 1 when there are problems and 2 when nothing could be checked. For GitHub Actions, copy `string_catalog_merge.py` into your repository, for example into `tools`, and add:

```yaml
name: string catalogs
on: [push, pull_request]
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: python3 -I tools/string_catalog_merge.py check
```

Use that copy only for `check`. `install` refuses to run from a copy inside the repository: switching branches could replace or remove it, and a branch from someone else could bring its own code.

## What counts as a conflict

| Both sides... | Result |
|---|---|
| added different keys | both are kept |
| added or changed different languages of one key | both are kept |
| changed different fields of one key (`comment`, `shouldTranslate`...) | both are kept |
| made the same change | merged once |
| changed one language of one key differently | conflict |
| changed different plural forms of one language | conflict |
| deleted and changed the same key or language | conflict |

One language of one key is never split. Its text, state and plural forms were written together, and a mixture of two versions could be wrong without anyone noticing.

## When the program steps back

It does not guess. If one of the versions does not pass the same rules that `check` applies, that is, if it is damaged, is not a complete String Catalog, has a repeated key or still contains old conflict markers, the program says so, lets git merge the file by lines as usual and reports a conflict, so you look at it before committing.

Every merged file is read back by a second parser and compared with the expected result before it is written. Files are replaced in one step: if something stops it in the middle, the old file is still there.

## Safety

- `install` refuses to follow links that lead out of the repository.
- Changes only the file git asks it to merge, and the two settings of the repository where you ran `install`.
- No network, no data collection, no keys, no administrator rights.
- File names, branch names and texts are never run as commands, and control characters in them are not sent to your terminal.

## Limits

- New keys are placed next to their neighbours in an order close to the one Xcode uses. Xcode may still move some of them when it saves the file.
- If the two branches use different layouts, the result has the layout of the current branch.
- `git merge -X ours` and `-X theirs` do not settle conflicts in these files.
- Large files take time and memory: a catalog of 550,000 lines merges in about 6 seconds on an M1 Pro and needs about 1 GB.
- Files over 64 MB or with more than 1.5 million values are left to git: it merges them by lines and the program reports a conflict. That is about four times the largest catalog we know of.
- Not tested on Windows.

## Other tools

[Mergiraf](https://mergiraf.org) merges many file formats by structure, JSON among them. [xcstrings-mcp](https://github.com/Murzav/xcstrings-mcp) edits and translates String Catalogs and can merge three versions by hand. This program does one thing: it teaches git the rules of String Catalogs.

## Merge without git

```bash
python3 string_catalog_merge.py merge base.xcstrings ours.xcstrings theirs.xcstrings -o merged.xcstrings
```

## Tests

```bash
python3 -m unittest discover -s tests
```

The tests build temporary git repositories and run 5,000 random merges whose right answer is known in advance, plus 2,500 merges of damaged files. `SCM_RANDOM_MERGES` changes the number, `SCM_RANDOM_SEED` changes the cases.

## License

[MIT](LICENSE). Xcode is a trademark of Apple Inc. This project is not connected with Apple.
