"""End-to-end tests for scripts/vendor_epimone.sh and scripts/check_vendored_epimone.py.

Each test builds throwaway git repositories under pytest's tmp_path: one acts
as the epimone source, the other as the consumer repository that receives the
vendored tree. Nothing here reaches the network; the source is always a local
clone.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR = REPO_ROOT / "scripts" / "vendor_epimone.sh"
CHECK = REPO_ROOT / "scripts" / "check_vendored_epimone.py"

MODULES = {
    "__init__.py": '"""Test package."""\n',
    "core.py": "VALUE = 1\n",
    "extra/nested.py": "NESTED = True\n",
}


def _git(*args, cwd):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        env={
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_CONFIG_GLOBAL": str(cwd / ".gitconfig-none"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(cwd),
        },
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", cwd=path)
    _git("config", "user.name", "Test", cwd=path)
    _git("config", "user.email", "test@example.com", cwd=path)
    return path


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """A minimal epimone clone with a tagged commit."""
    repo = _init_repo(tmp_path / "source")
    (repo / "pyproject.toml").write_text('[project]\nname = "epimone"\n', encoding="utf-8")
    _write_tree(repo / "src" / "epimone", MODULES)
    (repo / "README.md").write_text("# epimone\n", encoding="utf-8")
    _git("add", "pyproject.toml", "README.md", "src/epimone", cwd=repo)
    _git("commit", "-q", "-m", "Initial tree", cwd=repo)
    _git("tag", "vendored-test-1.0.0", cwd=repo)
    return repo


@pytest.fixture
def target(tmp_path: Path) -> Path:
    """A consumer repository with an unrelated file it must keep."""
    repo = _init_repo(tmp_path / "consumer")
    (repo / "app.py").write_text("print('consumer')\n", encoding="utf-8")
    _git("add", "app.py", cwd=repo)
    _git("commit", "-q", "-m", "Initial consumer", cwd=repo)
    return repo


def _vendor(source: Path, target: Path, tag: str = "vendored-test-1.0.0"):
    return subprocess.run(
        ["bash", str(VENDOR), tag, str(target)],
        capture_output=True,
        text=True,
        env={
            "EPIMONE_SOURCE": str(source),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "SOURCE_DATE_EPOCH": "0",
        },
        cwd=str(target),
        check=False,
    )


def _check(target: Path, source: Path):
    return subprocess.run(
        [sys.executable, str(CHECK), str(target), str(source)],
        capture_output=True,
        text=True,
        check=False,
    )


def _vendor_ok(source: Path, target: Path, tag: str = "vendored-test-1.0.0") -> None:
    result = _vendor(source, target, tag)
    assert result.returncode == 0, result.stderr


def _file_map(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_vendor_copies_tagged_tree(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    vendored = target / "vendor" / "epimone"
    assert _file_map(vendored) == {
        "__init__.py": MODULES["__init__.py"].encode(),
        "core.py": MODULES["core.py"].encode(),
        "extra/nested.py": MODULES["extra/nested.py"].encode(),
        "VERSION": (vendored / "VERSION").read_bytes(),
    }
    version = (vendored / "VERSION").read_text(encoding="utf-8").splitlines()
    keys = [line.split(":", 1)[0] for line in version]
    assert keys == ["tag", "sha", "sha256"]
    assert version[0] == "tag: vendored-test-1.0.0"
    head = _git("rev-parse", "HEAD", cwd=source).stdout.strip()
    assert version[1] == f"sha: {head}"
    assert len(version[2].split(": ", 1)[1]) == 64


def test_vendor_never_touches_anything_outside_vendor(source: Path, target: Path) -> None:
    before = _file_map(target)
    _vendor_ok(source, target)
    after = _file_map(target)
    outside_before = {k: v for k, v in before.items() if not k.startswith("vendor/")}
    outside_after = {k: v for k, v in after.items() if not k.startswith("vendor/")}
    assert outside_after == outside_before
    assert set(after) - set(before) == {
        "vendor/epimone/VERSION",
        "vendor/epimone/__init__.py",
        "vendor/epimone/core.py",
        "vendor/epimone/extra/nested.py",
    }
    stray = [p for p in (target / "vendor").iterdir() if p.name not in {"epimone"}]
    assert stray == []


def test_vendor_copies_license_when_tag_has_one(source: Path, target: Path) -> None:
    (source / "LICENSE").write_text("MIT\n", encoding="utf-8")
    _git("add", "LICENSE", cwd=source)
    _git("commit", "-q", "-m", "Add license", cwd=source)
    _git("tag", "vendored-test-1.1.0", cwd=source)
    _vendor_ok(source, target, "vendored-test-1.1.0")
    assert (target / "vendor" / "epimone" / "LICENSE").read_text(encoding="utf-8") == "MIT\n"
    assert _check(target, source).returncode == 0


def test_vendor_without_license_keeps_module_named_like_one(source: Path, target: Path) -> None:
    """A module file named COPYING.txt is a module, not the tag's root license."""
    (source / "src" / "epimone" / "COPYING.txt").write_text("module copy\n", encoding="utf-8")
    _git("add", "src/epimone/COPYING.txt", cwd=source)
    _git("commit", "-q", "-m", "Add module that shares a license name", cwd=source)
    _git("tag", "vendored-test-1.2.0", cwd=source)
    _vendor_ok(source, target, "vendored-test-1.2.0")
    vendored = target / "vendor" / "epimone"
    assert (vendored / "COPYING.txt").read_text(encoding="utf-8") == "module copy\n"
    assert _check(target, source).returncode == 0


def test_vendor_and_check_agree_on_an_escaped_filename(source: Path, target: Path) -> None:
    """A name holding a backslash digest the same in the script and the checker."""
    (source / "src" / "epimone" / "we\\ird.py").write_text("W = 1\n", encoding="utf-8")
    _git("add", "src/epimone", cwd=source)
    _git("commit", "-q", "-m", "Add module with a backslash name", cwd=source)
    _git("tag", "vendored-test-1.3.0", cwd=source)
    _vendor_ok(source, target, "vendored-test-1.3.0")
    result = _check(target, source)
    assert result.returncode == 0, result.stdout
    assert (target / "vendor" / "epimone" / "we\\ird.py").read_text(encoding="utf-8") == "W = 1\n"


def test_vendor_and_check_agree_on_a_nested_file_named_version(source: Path, target: Path) -> None:
    """Only the generated top-level VERSION is outside the digest."""
    (source / "src" / "epimone" / "extra" / "VERSION").write_text("nested\n", encoding="utf-8")
    _git("add", "src/epimone", cwd=source)
    _git("commit", "-q", "-m", "Add a nested file named VERSION", cwd=source)
    _git("tag", "vendored-test-1.4.0", cwd=source)
    _vendor_ok(source, target, "vendored-test-1.4.0")
    result = _check(target, source)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (target / "vendor" / "epimone" / "extra" / "VERSION").read_text(encoding="utf-8") == "nested\n"


def test_repeat_vendor_runs_are_byte_identical(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    first = _file_map(target / "vendor" / "epimone")
    _vendor_ok(source, target)
    assert _file_map(target / "vendor" / "epimone") == first


def test_verify_passes_after_vendor(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    result = _check(target, source)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK:" in result.stdout


def test_verify_fails_on_one_changed_byte(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    vendored = target / "vendor" / "epimone" / "core.py"
    vendored.write_bytes(vendored.read_bytes().replace(b"1", b"2", 1))
    result = _check(target, source)
    assert result.returncode == 1
    assert "content differs" in result.stdout
    assert "core.py" in result.stdout


def test_verify_fails_when_version_digest_is_recomputed_for_edited_tree(source: Path, target: Path) -> None:
    """Editing a file AND its VERSION digest must still fail the byte comparison."""
    import hashlib

    _vendor_ok(source, target)
    vendored = target / "vendor" / "epimone"
    (vendored / "core.py").write_text("VALUE = 99\n", encoding="utf-8")
    relative = sorted(p.name for p in vendored.iterdir() if p.is_file() and p.name != "VERSION")
    lines = "".join(f"{hashlib.sha256((vendored / rel).read_bytes()).hexdigest()}  ./{rel}\n" for rel in relative)
    digest = hashlib.sha256(lines.encode("utf-8")).hexdigest()
    version = (vendored / "VERSION").read_text(encoding="utf-8").splitlines()
    version[2] = f"sha256: {digest}"
    (vendored / "VERSION").write_text("\n".join(version) + "\n", encoding="utf-8")
    result = _check(target, source)
    assert result.returncode == 1
    assert "content differs" in result.stdout


def test_verify_fails_when_a_file_is_missing(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    (target / "vendor" / "epimone" / "extra" / "nested.py").unlink()
    result = _check(target, source)
    assert result.returncode == 1
    assert "missing from vendor/epimone" in result.stdout


def test_verify_fails_when_an_extra_file_appears(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    (target / "vendor" / "epimone" / "stray.py").write_text("X = 1\n", encoding="utf-8")
    result = _check(target, source)
    assert result.returncode == 1
    assert "not in tag" in result.stdout


def test_verify_fails_on_tag_mismatch(source: Path, target: Path) -> None:
    """VERSION records a tag that names a different commit than recorded."""
    _vendor_ok(source, target)
    version_path = target / "vendor" / "epimone" / "VERSION"
    lines = version_path.read_text(encoding="utf-8").splitlines()
    lines[1] = "sha: " + "0" * 40
    version_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _check(target, source)
    assert result.returncode == 1
    assert "names" in result.stdout and "VERSION records" in result.stdout


def test_verify_fails_when_recorded_tag_is_unknown(source: Path, target: Path) -> None:
    _vendor_ok(source, target)
    version_path = target / "vendor" / "epimone" / "VERSION"
    lines = version_path.read_text(encoding="utf-8").splitlines()
    lines[0] = "tag: vendored-test-9.9.9"
    version_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _check(target, source)
    assert result.returncode == 1
    assert "is not present" in result.stdout


def test_verify_fails_when_tag_points_at_another_tree(source: Path, target: Path) -> None:
    """Re-tagging a different tree makes the recorded tag name another commit."""
    _vendor_ok(source, target)
    expected = _git("tag", "--list", "vendored-test-1.0.0", cwd=source).stdout.strip()
    assert expected == "vendored-test-1.0.0"
    # Advance the source and move a same-named tag onto the new commit.
    (source / "src" / "epimone" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git("commit", "-q", "-am", "Advance core", cwd=source)
    _git("tag", "-f", "vendored-test-1.0.0", cwd=source)
    result = _check(target, source)
    assert result.returncode == 1
    assert "names" in result.stdout


def test_vendor_refuses_dirty_source(source: Path, target: Path) -> None:
    (source / "src" / "epimone" / "core.py").write_text("VALUE = 7\n", encoding="utf-8")
    result = _vendor(source, target)
    assert result.returncode == 1
    assert "dirty" in result.stderr
    assert not (target / "vendor" / "epimone").exists()


def test_vendor_refuses_untracked_source_file(source: Path, target: Path) -> None:
    (source / "src" / "epimone" / "extra_file.py").write_text("X = 1\n", encoding="utf-8")
    result = _vendor(source, target)
    assert result.returncode == 1
    assert "dirty" in result.stderr
    assert not (target / "vendor" / "epimone").exists()


def test_vendor_refuses_untagged_source(source: Path, target: Path) -> None:
    (source / "src" / "epimone" / "core.py").write_text("VALUE = 3\n", encoding="utf-8")
    _git("commit", "-q", "-am", "Untagged change", cwd=source)
    result = _vendor(source, target)
    assert result.returncode == 1
    assert "check out the tag first" in result.stderr
    assert not (target / "vendor" / "epimone").exists()


def test_vendor_refuses_unknown_tag(source: Path, target: Path) -> None:
    result = _vendor(source, target, "no-such-tag")
    assert result.returncode == 1
    assert "does not exist" in result.stderr
    assert not (target / "vendor" / "epimone").exists()


def test_verify_works_from_a_url_style_source_argument(source: Path, target: Path, tmp_path: Path) -> None:
    """A local path is accepted; the checker never needs the network."""
    clone = tmp_path / "clone"
    shutil.copytree(source, clone)
    _vendor_ok(clone, target)
    result = _check(target, clone)
    assert result.returncode == 0, result.stdout


def test_digest_matches_sha256sum_output_for_escaped_names(tmp_path: Path) -> None:
    """The Python digest reproduces `sha256sum`'s line format for odd names."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        import check_vendored_epimone as checker
    finally:
        sys.path.pop(0)
    names = ["plain.py", "we\\ird.py", "nl\nname.py"]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    expected = subprocess.run(
        "find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum",
        shell=True,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[0]
    assert checker.content_digest(tmp_path, names) == expected


def test_vendor_refuses_symlinked_vendor_directory(source: Path, target: Path, tmp_path: Path) -> None:
    """A vendor/ that is a symlink must not redirect the copy outside the target."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "vendor").symlink_to(outside, target_is_directory=True)
    result = _vendor(source, target)
    assert result.returncode == 1
    assert "symlink" in result.stderr
    assert list(outside.iterdir()) == []


def test_vendor_refuses_symlinked_epimone_directory(source: Path, target: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "vendor").mkdir()
    (target / "vendor" / "epimone").symlink_to(outside, target_is_directory=True)
    result = _vendor(source, target)
    assert result.returncode == 1
    assert "symlink" in result.stderr
    assert list(outside.iterdir()) == []


def test_vendor_refuses_license_that_collides_with_a_module(source: Path, target: Path) -> None:
    """A root COPYING.txt and a module COPYING.txt would share one destination."""
    (source / "src" / "epimone" / "COPYING.txt").write_text("module copy\n", encoding="utf-8")
    (source / "COPYING.txt").write_text("root license\n", encoding="utf-8")
    _git("add", "COPYING.txt", "src/epimone/COPYING.txt", cwd=source)
    _git("commit", "-q", "-m", "Add both COPYING files", cwd=source)
    _git("tag", "vendored-test-1.4.0", cwd=source)
    result = _vendor(source, target, "vendored-test-1.4.0")
    assert result.returncode == 1
    assert "both src/epimone/COPYING.txt and a root COPYING.txt" in result.stderr
    assert not (target / "vendor" / "epimone").exists()


def test_vendor_refuses_a_tagged_symlink(source: Path, target: Path) -> None:
    (source / "src" / "epimone" / "link.py").symlink_to("core.py")
    _git("add", "src/epimone", cwd=source)
    _git("commit", "-q", "-m", "Add a link", cwd=source)
    _git("tag", "vendored-test-1.5.0", cwd=source)
    result = _vendor(source, target, "vendored-test-1.5.0")
    assert result.returncode == 1
    assert "non-regular entry" in result.stderr


def test_verify_rejects_a_regular_file_standing_in_for_a_tagged_symlink(source: Path, target: Path) -> None:
    """A copy made by hand must not pass when the tag holds a link there."""
    (source / "src" / "epimone" / "link.py").symlink_to("core.py")
    _git("add", "src/epimone", cwd=source)
    _git("commit", "-q", "-m", "Add a link", cwd=source)
    _git("tag", "vendored-test-1.6.0", cwd=source)
    vendored = target / "vendor" / "epimone"
    vendored.mkdir(parents=True)
    for rel in ("core.py", "__init__.py", "extra/nested.py"):
        (vendored / rel).parent.mkdir(parents=True, exist_ok=True)
        (vendored / rel).write_text(MODULES[rel], encoding="utf-8")
    (vendored / "link.py").write_text("core.py", encoding="utf-8")
    head = _git("rev-parse", "HEAD", cwd=source).stdout.strip()
    (vendored / "VERSION").write_text(f"tag: vendored-test-1.6.0\nsha: {head}\nsha256: {'0' * 64}\n", encoding="utf-8")
    result = _check(target, source)
    assert result.returncode == 1
    assert "non-regular entry" in result.stdout


def test_executable_bit_round_trips_and_is_verified(source: Path, target: Path) -> None:
    script = source / "src" / "epimone" / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    _git("add", "src/epimone/run.sh", cwd=source)
    _git("commit", "-q", "-m", "Add a script", cwd=source)
    _git("tag", "vendored-test-1.7.0", cwd=source)
    _vendor_ok(source, target, "vendored-test-1.7.0")
    vendored = target / "vendor" / "epimone" / "run.sh"
    assert vendored.stat().st_mode & 0o100
    assert _check(target, source).returncode == 0
    vendored.chmod(0o644)
    result = _check(target, source)
    assert result.returncode == 1
    assert "executable bit differs" in result.stdout
