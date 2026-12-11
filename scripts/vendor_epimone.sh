#!/usr/bin/env bash
# Vendor a tagged epimone tree into a consumer repository.
#
# Usage:
#   scripts/vendor_epimone.sh <tag> <target-repo-dir>
#
# The epimone source is found in this order:
#   1. $EPIMONE_SOURCE, when set, names a local clone directory.
#   2. The clone that contains this script, when its origin is the epimone
#      repository.
#   3. The current working directory, when it is an epimone clone.
#
# Only <target-repo-dir>/vendor/epimone/ is written. The source must be a
# clean worktree at an exact tag: an untagged commit or a modified tree is
# refused before anything is copied. Content is read from the tag's tree
# objects, so untracked files and local edits cannot enter the copy.
#
# The copy contains the tagged src/epimone/ contents plus a LICENSE file when
# the tag has one at the repository root. vendor/epimone/VERSION records the
# tag, the commit the tag points at, and a sha256 over the sorted file list and
# file contents; scripts/check_vendored_epimone.py recomputes it.
#
# Set SOURCE_DATE_EPOCH to pin the modification time written to the copy
# (default 0). No file outside vendor/epimone/ is created, changed or removed.
set -euo pipefail

PROG="vendor_epimone.sh"
VERSION_FILE="VERSION"
# Staging directory removed by the EXIT trap; global so the trap sees it.
STAGING=""

die() {
    printf '%s: %s\n' "$PROG" "$*" >&2
    exit 1
}

usage() {
    cat >&2 <<EOF
usage: $PROG <tag> <target-repo-dir>

Copies the epimone tree at <tag> into <target-repo-dir>/vendor/epimone/.
Environment:
  EPIMONE_SOURCE     local epimone clone to read the tag from
  SOURCE_DATE_EPOCH  modification time stamped on the copy (default 0)
EOF
}

resolve_dir() {
    (cd "$1" 2>/dev/null && pwd -P)
}

# True when $1 is the root of a clone of the epimone repository.
is_epimone_clone() {
    local dir="$1" origin
    [ -d "$dir/.git" ] || return 1
    [ -f "$dir/pyproject.toml" ] || return 1
    origin="$(git -C "$dir" config --get remote.origin.url 2>/dev/null || true)"
    case "$origin" in
        *epimone|*epimone.git|*epimone/) return 0 ;;
    esac
    # A clone whose remote cannot be classified (a local path, for instance)
    # still qualifies when the project metadata names epimone.
    grep -Eq '^[[:space:]]*name[[:space:]]*=[[:space:]]*"epimone"' \
        "$dir/pyproject.toml" 2>/dev/null
}

find_source() {
    local here
    here="$(resolve_dir "$(dirname "${BASH_SOURCE[0]}")/..")"
    if [ -n "${EPIMONE_SOURCE:-}" ]; then
        local picked
        picked="$(resolve_dir "$EPIMONE_SOURCE")" ||
            die "EPIMONE_SOURCE is not a directory: $EPIMONE_SOURCE"
        is_epimone_clone "$picked" ||
            die "EPIMONE_SOURCE is not an epimone clone: $picked"
        printf '%s\n' "$picked"
        return 0
    fi
    if is_epimone_clone "$here"; then
        printf '%s\n' "$here"
        return 0
    fi
    local cwd
    cwd="$(resolve_dir ".")" && is_epimone_clone "$cwd" &&
        printf '%s\n' "$cwd" && return 0
    die "no epimone clone found; set EPIMONE_SOURCE to one"
}

main() {
    if [ "$#" -ne 2 ]; then
        usage
        exit 2
    fi
    local tag="$1" target="$2"
    case "$tag" in
        "" | -* | *..*)
            die "invalid tag: '$tag'"
            ;;
    esac
    [ -n "${tag//[[:space:]]/}" ] || die "invalid tag: '$tag'"

    command -v git >/dev/null 2>&1 || die "git is required"
    command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"

    target="$(resolve_dir "$target")" || die "target is not a directory: $2"
    git -C "$target" rev-parse --git-dir >/dev/null 2>&1 ||
        die "target is not a git worktree: $target"

    # The vendored tree must live under the target: a vendor/ or vendor/epimone
    # that is a symlink would send the copy somewhere else, so refuse both.
    local part="$target"
    for part in "$target/vendor" "$target/vendor/epimone"; do
        if [ -L "$part" ]; then
            die "refusing to write through a symlink: ${part#"$target"/}"
        fi
    done

    local source
    source="$(find_source)"
    [ "$(resolve_dir "$source")" != "$target" ] ||
        die "target must be the consumer repository, not the source clone"

    # The source worktree must be clean: no staged, unstaged or untracked
    # entries. Only then can the tag be trusted to describe what is present.
    local status_out
    status_out="$(git -C "$source" status --porcelain --untracked-files=normal)" ||
        die "cannot read the source status"
    if [ -n "$status_out" ]; then
        die "source clone is dirty ($source); commit or remove local changes first"
    fi

    # The tag must exist and name the checked-out commit: an untagged source
    # has no pinned revision to record.
    local head tag_commit
    head="$(git -C "$source" rev-parse --verify 'HEAD^{commit}' 2>/dev/null)" ||
        die "source has no commit checked out"
    tag_commit="$(git -C "$source" rev-parse --verify "refs/tags/${tag}^{commit}" 2>/dev/null)" ||
        die "tag '$tag' does not exist in $source (the source must be tagged)"
    [ "$tag_commit" = "$head" ] ||
        die "tag '$tag' names ${tag_commit:0:12} but HEAD is ${head:0:12}; check out the tag first"

    local tree
    tree="$(git -C "$source" rev-parse --verify "refs/tags/${tag}:src/epimone" 2>/dev/null)" ||
        die "tag '$tag' has no src/epimone directory"

    # Collect the tagged file list: src/epimone/** stripped to its relative
    # path, plus the root LICENSE/COPYING when the tag carries one.
    # Paths come from the tag's tree with their modes: only a plain file is a
    # legal entry, and a 100755 entry is copied with its executable bit.
    local files=() modes=() entry meta rel ref out candidate license=""
    while IFS= read -r -d '' entry; do
        [ -n "$entry" ] || continue
        meta="${entry%%$'\t'*}"
        rel="${entry#*$'\t'}"
        mode="${meta%% *}"
        kind="${meta#* }"
        kind="${kind%% *}"
        [ "$kind" = "blob" ] && [ "$mode" != "120000" ] ||
            die "tag '$tag' contains a non-regular entry: '${rel#src/epimone/}'"
        rel="${rel#src/epimone/}"
        case "$rel" in
            "" | /* | .. | ../* | */../* | */..)
                die "tag '$tag' contains an unusable path: '$rel'"
                ;;
        esac
        files+=("$rel")
        modes+=("$mode")
    done < <(git -C "$source" ls-tree -r -z "$tree")
    [ "${#files[@]}" -gt 0 ] || die "tag '$tag' has an empty src/epimone tree"
    # Keep the matched candidate in its own variable: the loop variable holds
    # the last candidate tried even when none matched.
    local license_mode="100644"
    for candidate in LICENSE LICENSE.txt LICENSE.md COPYING COPYING.txt; do
        if [ "$(git -C "$source" cat-file -t "refs/tags/${tag}:${candidate}" 2>/dev/null)" = "blob" ]; then
            license="$candidate"
            license_mode="$(git -C "$source" ls-tree "${tag}" -- "${candidate}" | cut -d' ' -f1)"
            break
        fi
    done
    # A root license whose name matches a module path would overwrite that
    # module, so the tree could not be reproduced. Refuse the collision.
    if [ -n "$license" ]; then
        local existing
        for existing in "${files[@]}"; do
            if [ "$existing" = "$license" ]; then
                die "tag '$tag' has both src/epimone/${license} and a root ${license}"
            fi
        done
        files+=("$license")
        modes+=("$license_mode")
    fi


    local vendor_dir="$target/vendor/epimone"
    local parent="$target/vendor"
    mkdir -p "$parent"
    local staging
    staging="$(mktemp -d "$parent/.epimone-staging.XXXXXX")" ||
        die "cannot stage inside $parent"
    STAGING="$staging"
    # Remove the staging directory on any exit before the copy is complete.
    trap 'rm -rf "$STAGING" || true' EXIT

    local epoch="${SOURCE_DATE_EPOCH:-0}"
    mkdir -p "$staging/epimone"
    local index
    for index in "${!files[@]}"; do
        rel="${files[$index]}"
        mode="${modes[$index]}"
        if [ -n "$license" ] && [ "$rel" = "$license" ]; then
            ref="refs/tags/${tag}:${rel}"
        else
            ref="refs/tags/${tag}:src/epimone/${rel}"
        fi
        out="$staging/epimone/$rel"
        mkdir -p "$(dirname "$out")"
        git -C "$source" cat-file blob "$ref" >"$out" ||
            die "cannot read '$rel' from tag '$tag'"
        # Keep the tagged executable bit; every other mode becomes 0644.
        if [ "$mode" = "100755" ]; then
            chmod 755 "$out"
        else
            chmod 644 "$out"
        fi
        touch -d "@$epoch" "$out" 2>/dev/null || true
    done

    # VERSION is generated, never copied, and only the top-level one is excluded
    # from the digest (the checker does the same); a tagged nested VERSION counts.
    local version_path="$staging/epimone/$VERSION_FILE"
    ( cd "$staging/epimone" && find . -type f ! -path "./$VERSION_FILE" -print0 |
        LC_ALL=C sort -z | xargs -0 -r sha256sum ) >"$staging/sums" ||
        die "cannot compute the content digest"
    local digest
    digest="$(sha256sum "$staging/sums" | cut -d' ' -f1)"

    {
        printf 'tag: %s\n' "$tag"
        printf 'sha: %s\n' "$tag_commit"
        printf 'sha256: %s\n' "$digest"
    } >"$version_path"

    # Replace only vendor/epimone, and only once the new tree is staged.
    local backup=""
    if [ -e "$vendor_dir" ] || [ -L "$vendor_dir" ]; then
        backup="$parent/.epimone-previous.$$"
        rm -rf "$backup"
        mv "$vendor_dir" "$backup" || die "cannot replace $vendor_dir"
    fi
    if ! mv "$staging/epimone" "$vendor_dir"; then
        [ -z "$backup" ] || mv "$backup" "$vendor_dir"
        die "cannot install the vendored tree into $vendor_dir"
    fi
    [ -z "$backup" ] || rm -rf "$backup"

    printf '%s: vendored %s at %s (%d files, %s) into %s\n' \
        "$PROG" "$tag" "${tag_commit:0:12}" "${#files[@]}" "${digest:0:12}" \
        "${vendor_dir#"$target"/}"
}

main "$@"
