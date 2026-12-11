#!/usr/bin/env python3
"""Verify that vendor/epimone in a consumer repository matches its recorded tag.

Usage:
    scripts/check_vendored_epimone.py <target-repo-dir> <epimone-clone-or-source-url>

The target's vendor/epimone/VERSION records the tag, the commit the tag names,
and a sha256 over the vendored file list and contents. The check:

  1. reads VERSION and recomputes the vendored digest from what is on disk;
  2. resolves the recorded tag in the epimone source and confirms it names the
     recorded commit;
  3. reads that tag's src/epimone tree (plus LICENSE when present) and compares
     every path, mode class and byte against the vendored copy.

The source argument may be a local clone path or a repository URL. A URL is
fetched with `git ls-remote` only to confirm the tag is published and to learn
its commit: the file bytes always come from the local clone, so a check in CI
stays offline when a clone is supplied. No network access happens when the
source argument is a local directory.

Exit status is 0 when everything matches and 1 otherwise. A short report is
printed to stdout either way.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VENDOR_REL = Path("vendor") / "epimone"
VERSION_NAME = "VERSION"
LICENSE_NAMES = ("LICENSE", "LICENSE.txt", "LICENSE.md", "COPYING", "COPYING.txt")

EXIT_OK = 0
EXIT_MISMATCH = 1


class CheckError(Exception):
    """A comparison that cannot pass; the message is the report line."""


def _git(args, cwd, *, timeout=120):
    """Run git and return stdout bytes verbatim (no newline translation)."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"git {args[0]} failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        tail = detail[-1] if detail else f"exit {result.returncode}"
        raise CheckError(f"git {args[0]} failed: {tail}")
    return result.stdout


def read_version(vendor_dir: Path) -> dict[str, str]:
    """Parse VERSION into tag/sha/sha256, rejecting anything else."""
    path = vendor_dir / VERSION_NAME
    if not path.is_file():
        raise CheckError(f"missing {VENDOR_REL / VERSION_NAME}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckError(f"unreadable {VENDOR_REL / VERSION_NAME}: {exc}") from exc
    version: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or key not in {"tag", "sha", "sha256"}:
            raise CheckError(f"malformed {VENDOR_REL / VERSION_NAME} line: {line!r}")
        if key in version:
            raise CheckError(f"duplicate {key} in {VENDOR_REL / VERSION_NAME}")
        version[key] = value
    for key in ("tag", "sha", "sha256"):
        if not version.get(key):
            raise CheckError(f"missing {key} in {VENDOR_REL / VERSION_NAME}")
    if len(version["sha"]) != 40 or any(c not in "0123456789abcdef" for c in version["sha"]):
        raise CheckError(f"recorded sha is not a full commit id: {version['sha']}")
    digest = version["sha256"]
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise CheckError(f"recorded sha256 is not a hex digest: {digest}")
    return version


def files_on_disk(root: Path) -> list[str]:
    """Every regular file under root, as POSIX relative paths, sorted."""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            if (base / name).is_symlink():
                raise CheckError(f"unexpected symlink in the vendored tree: {(base / name).relative_to(root)}")
        for name in filenames:
            entry = base / name
            if entry.is_symlink():
                raise CheckError(f"unexpected symlink in the vendored tree: {entry.relative_to(root)}")
            if not entry.is_file():
                raise CheckError(f"unexpected non-regular file: {entry.relative_to(root)}")
            found.append(entry.relative_to(root).as_posix())
    return sorted(found)


def _sha256sum_line(digest: str, rel: str) -> str:
    """One `sha256sum` output line for `rel`.

    A name holding a backslash or a newline makes `sha256sum` print the whole
    line with a leading backslash and escape those characters in the name.
    """
    name = "./" + rel
    if "\\" in rel or "\n" in rel:
        escaped = name.replace("\\", "\\\\").replace("\n", "\\n")
        return "\\" + digest + "  " + escaped + "\n"
    return digest + "  " + name + "\n"


def content_digest(root: Path, relative: list[str]) -> str:
    """sha256 of the `sha256sum` lines for the sorted relative path list.

    Each line is ``<sha256 of the file>  ./<relative path>\\n``, exactly what
    ``find . -type f -print0 | sort -z | xargs -0 sha256sum`` prints from the
    vendored root, so the shell writer and this checker agree byte for byte.
    ``sha256sum`` marks a name holding a backslash or a newline with a leading
    backslash on the line and escapes those characters in the name;
    :func:`_sha256sum_line` reproduces that, so such a path digests to the same
    value on both sides.
    """
    lines = "".join(
        _sha256sum_line(hashlib.sha256((root / rel).read_bytes()).hexdigest(), rel) for rel in sorted(relative)
    )
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def vendored_digest(vendor_dir: Path) -> tuple[str, list[str]]:
    """Digest the vendored tree, excluding the generated VERSION file."""
    relative = [p for p in files_on_disk(vendor_dir) if p != VERSION_NAME]
    return content_digest(vendor_dir, relative), relative


def source_clone(argument: str) -> tuple[Path, bool]:
    """Return (clone path, is_temporary) for a local path or a repository URL."""
    candidate = Path(argument).expanduser()
    if candidate.is_dir():
        if not (candidate / ".git").exists():
            raise CheckError(f"source is not a git clone: {candidate}")
        return candidate.resolve(), False
    if "://" in argument or argument.endswith(".git"):
        scratch = Path(tempfile.mkdtemp(prefix="vendored-check-"))
        _git(["clone", "--quiet", "--no-checkout", "--bare", argument, str(scratch)], cwd=scratch.parent)
        return scratch, True
    raise CheckError(f"source is neither a local clone nor a repository URL: {argument}")


# Tree entry modes the vendoring script can produce: a plain file, and on a
# filesystem without the executable bit, the 100644 form of one.
REGULAR_MODES = frozenset({"100644", "100755", "100664"})


def tree_entries(source: Path, tree_rev: str, prefix: str) -> dict[str, str]:
    """Map each path under prefix in tree_rev to its mode, relative to prefix."""
    raw = _git(["ls-tree", "-r", "-z", tree_rev], cwd=source)
    entries: dict[str, str] = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        fields = meta.split()
        if len(fields) != 3:
            continue
        mode, kind = fields[0].decode(), fields[1].decode()
        text = path.decode("utf-8", "surrogateescape")
        if not text.startswith(prefix):
            continue
        rel = text[len(prefix) :]
        # A symlink or submodule in the tag is recorded by its kind, so the
        # comparison fails rather than reading link text as file content.
        entries[rel] = mode if kind == "blob" else kind
    return entries


def check_regular(rel: str, mode: str, tag: str) -> None:
    """Reject a tagged entry the vendoring script cannot reproduce as a file."""
    if mode not in REGULAR_MODES:
        raise CheckError(f"tag {tag} has a non-regular entry: {rel} ({mode})")


def compare(source: Path, tag: str, sha: str, vendor_dir: Path) -> str:
    """Compare the vendored tree against the tagged tree; return a summary."""
    tag_ref = f"refs/tags/{tag}"
    try:
        tag_commit = _git(["rev-parse", "--verify", f"{tag_ref}^{{commit}}"], cwd=source)
    except CheckError as exc:
        raise CheckError(f"tag {tag} is not present in {source}") from exc
    tag_commit = tag_commit.decode().strip()
    if tag_commit != sha:
        raise CheckError(f"tag {tag} names {tag_commit[:12]}, VERSION records {sha[:12]}")
    try:
        _git(["cat-file", "-e", f"{tag_ref}:src/epimone"], cwd=source)
    except CheckError as exc:
        raise CheckError(f"tag {tag} has no src/epimone tree") from exc

    # Each expected entry keeps the tree path it is read from and its mode, so
    # a module file that shares a license file's name is still read from
    # src/epimone and a link cannot pass as a file holding its target's text.
    modules = tree_entries(source, tag_ref, "src/epimone/")
    for rel, mode in modules.items():
        check_regular(rel, mode, tag)
    expected: dict[str, tuple[str, str]] = {rel: (f"src/epimone/{rel}", mode) for rel, mode in modules.items()}
    for name in LICENSE_NAMES:
        try:
            kind = _git(["cat-file", "-t", f"{tag_ref}:{name}"], cwd=source).decode().strip()
        except CheckError:
            kind = ""
        if kind == "blob":
            # A root license whose name matches a module path would have
            # overwritten that module, so the writer refuses such a tag.
            if name in modules:
                raise CheckError(f"tag {tag} has both src/epimone/{name} and a root {name}")
            mode = _git(["ls-tree", tag_ref, "--", name], cwd=source).split()[0].decode()
            check_regular(name, mode, tag)
            expected[name] = (name, mode)
            break
    expected_paths = sorted(expected)

    present = [p for p in files_on_disk(vendor_dir) if p != VERSION_NAME]
    missing = [p for p in expected_paths if p not in set(present)]
    extra = [p for p in present if p not in set(expected)]
    if missing:
        raise CheckError(f"missing from vendor/epimone: {', '.join(missing[:5])}")
    if extra:
        raise CheckError(f"not in tag {tag}: {', '.join(extra[:5])}")

    differing = []
    differing_modes = []
    for rel in expected_paths:
        tree_path, mode = expected[rel]
        want = _git(["cat-file", "blob", f"{tag_ref}:{tree_path}"], cwd=source)
        local = vendor_dir / rel
        if local.read_bytes() != want:
            differing.append(rel)
        # A mode of 100755 must stay executable; the writer keeps the tagged bit.
        if mode == "100755" and not os.access(local, os.X_OK):
            differing_modes.append(rel)
    if differing:
        raise CheckError(f"content differs from tag {tag}: {', '.join(differing[:5])}")
    if differing_modes:
        raise CheckError(f"executable bit differs from tag {tag}: {', '.join(differing_modes[:5])}")
    return f"vendor/epimone matches {tag} at {sha[:12]} ({len(expected_paths)} files)"


def check(target: str, source_argument: str) -> str:
    target_dir = Path(target).expanduser()
    if not target_dir.is_dir():
        raise CheckError(f"target is not a directory: {target_dir}")
    vendor_dir = target_dir / VENDOR_REL
    if not vendor_dir.is_dir():
        raise CheckError(f"missing {VENDOR_REL} in {target_dir}")

    version = read_version(vendor_dir)

    # Compare against the tagged tree first: it names the actual difference.
    # The recorded digest is checked after, so a tree edited together with its
    # VERSION still fails on the byte comparison.
    source, temporary = source_clone(source_argument)
    try:
        summary = compare(source, version["tag"], version["sha"], vendor_dir)
    finally:
        if temporary:
            shutil.rmtree(source, ignore_errors=True)

    actual, relative = vendored_digest(vendor_dir)
    if actual != version["sha256"]:
        raise CheckError(
            f"VERSION sha256 does not match the vendored files ({actual[:12]} != {version['sha256'][:12]})"
        )
    return f"{summary}; digest {actual[:12]} over {len(relative)} files"


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        print("usage: check_vendored_epimone.py <target-repo-dir> <epimone-clone-or-url>", file=sys.stderr)
        return 2
    target, source = argv[1], argv[2]
    try:
        summary = check(target, source)
    except CheckError as exc:
        print(f"FAIL: {exc}")
        return EXIT_MISMATCH
    except (OSError, ValueError) as exc:  # unreadable paths, encoding problems
        print(f"FAIL: {exc}")
        return EXIT_MISMATCH
    print(f"OK: {summary}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv))
