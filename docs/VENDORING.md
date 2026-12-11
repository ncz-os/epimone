# Vendoring epimone

Hive and MNEMOS load epimone from a pinned copy under `vendor/epimone/`. The copy is generated
from a tagged epimone revision; it is never edited by hand. Two scripts keep the pin honest:

| Script | Purpose |
|---|---|
| `scripts/vendor_epimone.sh <tag> <target-repo-dir>` | Copy the tagged `src/epimone` tree into `<target>/vendor/epimone/` and record the pin. |
| `scripts/check_vendored_epimone.py <target-repo-dir> <epimone-clone-or-url>` | Verify the vendored copy matches its recorded tag byte for byte. Exit 0 or 1. |

Neither script fetches files from the network. The vendoring script reads a local clone. The
check reads a local clone; when given a URL it makes a bare, no-checkout clone into a temporary
directory and compares against that. CI stays offline when it is handed a local clone.

## Vendoring

```
EPIMONE_SOURCE=/path/to/epimone-clone \
    scripts/vendor_epimone.sh 2026.12.1 /path/to/consumer-repo
```

The epimone source is resolved in this order:

1. `$EPIMONE_SOURCE`, when it is set.
2. The clone that contains the script, when its origin is the epimone repository.
3. The current working directory, when it is an epimone clone.

The source must be checked out exactly at `<tag>` and its worktree must be clean. The script
refuses to run when:

- the source has staged, unstaged or untracked changes (`source clone is dirty`);
- `<tag>` does not exist in the source (`tag '<tag>' does not exist`);
- `<tag>` names a different commit than the one checked out (`check out the tag first`);
- the tag has no `src/epimone` directory, or the tree contains a symlink or special file;
- a root license file has the same name as a module under `src/epimone/`, which would put two
  different files at one vendored path;
- `<target>/vendor` or `<target>/vendor/epimone` is already a symlink, which would send the copy
  outside the target repository.

File bytes are read from the tag's objects, not the worktree, so untracked files and local edits
cannot enter the copy even when the worktree check is the only thing between them and the tree.
File modes come from the tag too: a `100755` entry is copied executable and every other entry as
`0644`.

The copy contains:

- the contents of `src/epimone/` (paths relative to `src/epimone/`);
- the repository root `LICENSE`, `LICENSE.txt`, `LICENSE.md`, `COPYING` or `COPYING.txt`, when the
  tag has one;
- a generated `VERSION` file.

`VERSION` has three lines:

```
tag: 2026.12.1
sha: <the commit the tag names>
sha256: <sha256 over the sorted file list and contents>
```

The digest is the sha256 of the output of `find . -type f ! -path ./VERSION -print0 | sort -z |
xargs -0 sha256sum` run from the vendored root, so it covers both the file list (added, missing or
renamed files change it) and every file's content. The top-level `VERSION` is excluded because it records
the digest; a tagged file named `VERSION` in a subdirectory is part of the digest. Modification times are pinned to `SOURCE_DATE_EPOCH` (default `0`) so repeated vendor
runs are byte-identical.

The script stages the new tree inside `vendor/`, replaces `vendor/epimone/` only after the copy is
complete, and never writes outside `vendor/epimone/` (the staging directory is a sibling that is
removed on exit). Commit `vendor/epimone/` to the consumer repository.

## Verifying

```
scripts/check_vendored_epimone.py /path/to/consumer-repo /path/to/epimone-clone
```

The check reads `vendor/epimone/VERSION`, resolves the recorded tag in the epimone source, and
compares every path and byte of the vendored tree against the tag's `src/epimone` tree (plus the
`LICENSE` the tag carries). Tree entry kinds are compared too: a tagged symlink or submodule is
rejected, and a `100755` entry must stay executable. It then recomputes the digest and compares it
with `VERSION`. A single line report is printed:

```
OK: vendor/epimone matches 2026.12.1 at 1a2b3c4d5e6f (8 files); digest 7f8e9d0c1b2a over 8 files
FAIL: content differs from tag 2026.12.1: backends.py
```

Exit status is 0 on a match and 1 on any difference, including a missing or extra file, a changed
byte, a lost executable bit, a non-regular tagged entry, a re-tagged source, a wrong digest, or an
unreadable `VERSION`. That makes it usable as a CI step or a pytest check:

```python
def test_vendored_epimone_is_current():
    result = subprocess.run(
        [sys.executable, "scripts/check_vendored_epimone.py", ".", "vendor-src/epimone"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout
```

The source argument may also be the URL of the source repository
(`ssh://<user>@<host>/<path>/epimone.git`). In that case the checker makes a
bare, no-checkout clone in a temporary directory and compares against it; this is the only path that
touches the network and is never used by the runtime.

## Updating the pin

1. Select a reviewed, tagged epimone revision.
2. Run `vendor_epimone.sh` with the new tag.
3. Run `check_vendored_epimone.py` and confirm it exits 0.
4. Commit the resulting `vendor/epimone/` change in the consumer repository.

Do not edit files under `vendor/epimone/`. A local change without a corresponding epimone tag makes
the check fail, which is the point.

## Tests

`tests/test_vendor_tool.py` builds throwaway source and consumer repositories in a temporary
directory and covers: vendoring, a passing check, a changed byte, a re-tagged source, a missing and
an extra file, a wrong digest, an unknown tag, and refusal of a dirty, untracked-dirty or untagged
source. Run it with:

```
uv run pytest tests/test_vendor_tool.py
```
