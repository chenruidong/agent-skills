#!/usr/bin/env python3
"""Audit, filter, and validate trailer-only Git attribution cleanups."""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence


DEFAULT_TRAILER_KEYS = ("co-authored-by",)

KNOWN_ATTRIBUTION_KEYS = (
    "co-authored-by",
    "signed-off-by",
    "authored-by",
    "author",
    "committed-by",
    "committer",
    "credited-by",
    "assisted-by",
    "generated-by",
)

TRAILER_RE = re.compile(
    rb"^([A-Za-z0-9][A-Za-z0-9-]*):[ \t]*(.*?)(?:\r?\n)?$"
)
FULL_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
THREAD_OID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{7,64})(?![0-9a-fA-F])")
SAFE_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


@dataclass(frozen=True)
class CommitObject:
    oid: str
    headers: tuple[tuple[str, bytes], ...]
    message: bytes

    def values(self, key: str) -> tuple[bytes, ...]:
        return tuple(value for header_key, value in self.headers if header_key == key)

    @property
    def tree(self) -> str:
        values = self.values("tree")
        if len(values) != 1:
            raise ValueError(f"commit {self.oid} has {len(values)} tree headers")
        return values[0].decode("ascii")

    @property
    def parents(self) -> tuple[str, ...]:
        return tuple(value.decode("ascii") for value in self.values("parent"))

    @property
    def author(self) -> str:
        values = self.values("author")
        return values[0].decode("utf-8", "surrogateescape") if values else ""

    @property
    def committer(self) -> str:
        values = self.values("committer")
        return values[0].decode("utf-8", "surrogateescape") if values else ""

    @property
    def has_signature(self) -> bool:
        return bool(self.values("gpgsig"))

    @property
    def non_parent_headers(self) -> tuple[tuple[str, bytes], ...]:
        return tuple(item for item in self.headers if item[0] != "parent")


@dataclass(frozen=True)
class TrailerGroup:
    key: str
    raw_lines: tuple[bytes, ...]

    @property
    def raw(self) -> bytes:
        return b"".join(self.raw_lines)


@dataclass(frozen=True)
class TrailerBlock:
    lines: tuple[bytes, ...]
    separator_start: int
    block_start: int
    block_end: int
    groups: tuple[TrailerGroup, ...]


@dataclass(frozen=True)
class ThreadReference:
    path: Path
    line_number: int
    token: str
    old_oid: str
    new_oid: str
    category: str


class GitError(RuntimeError):
    pass


def run_git(
    git_base: Sequence[str], args: Sequence[str], *, input_bytes: bytes | None = None
) -> bytes:
    process = subprocess.run(
        [*git_base, *args],
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if process.returncode != 0:
        stderr = process.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"{' '.join([*git_base, *args])}: {stderr}")
    return process.stdout


def repo_git_base(repo: str) -> list[str]:
    return ["git", "-C", str(Path(repo).resolve())]


def git_dir_base(git_dir: str) -> list[str]:
    return ["git", f"--git-dir={Path(git_dir).resolve()}"]


def parse_commit(git_base: Sequence[str], oid: str) -> CommitObject:
    raw = run_git(git_base, ["cat-file", "commit", oid])
    header_blob, separator, message = raw.partition(b"\n\n")
    if not separator:
        raise ValueError(f"commit {oid} has no header/message separator")

    logical_headers: list[tuple[str, bytes]] = []
    for line in header_blob.split(b"\n"):
        if line.startswith(b" "):
            if not logical_headers:
                raise ValueError(f"commit {oid} begins with a continuation header")
            key, value = logical_headers[-1]
            logical_headers[-1] = (key, value + b"\n" + line)
            continue
        key_bytes, space, value = line.partition(b" ")
        if not space:
            raise ValueError(f"commit {oid} has malformed header {line!r}")
        logical_headers.append((key_bytes.decode("ascii"), value))
    return CommitObject(oid=oid, headers=tuple(logical_headers), message=message)


def is_blank_line(line: bytes) -> bool:
    return not line.strip(b" \t\r\n")


def parse_final_trailer_block(message: bytes) -> TrailerBlock | None:
    lines = tuple(message.splitlines(keepends=True))
    if not lines:
        return None

    block_end = len(lines)
    while block_end > 0 and is_blank_line(lines[block_end - 1]):
        block_end -= 1
    if block_end == 0:
        return None

    block_start = block_end
    while block_start > 0 and not is_blank_line(lines[block_start - 1]):
        block_start -= 1

    separator_start = block_start
    while separator_start > 0 and is_blank_line(lines[separator_start - 1]):
        separator_start -= 1

    groups: list[TrailerGroup] = []
    for line in lines[block_start:block_end]:
        match = TRAILER_RE.match(line)
        if match:
            groups.append(
                TrailerGroup(
                    key=match.group(1).decode("ascii").lower(), raw_lines=(line,)
                )
            )
            continue
        if line.startswith((b" ", b"\t")) and groups:
            previous = groups[-1]
            groups[-1] = TrailerGroup(
                key=previous.key, raw_lines=(*previous.raw_lines, line)
            )
            continue
        return None

    if not groups:
        return None
    return TrailerBlock(
        lines=lines,
        separator_start=separator_start,
        block_start=block_start,
        block_end=block_end,
        groups=tuple(groups),
    )


def newline_for(message: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in message else b"\n"


def transform_message(
    message: bytes, target: re.Pattern[str], trailer_keys: set[str]
) -> tuple[bytes, int]:
    block = parse_final_trailer_block(message)
    if block is None:
        return message, 0

    kept: list[TrailerGroup] = []
    removed = 0
    for group in block.groups:
        text = group.raw.decode("utf-8", "surrogateescape")
        if group.key in trailer_keys and target.search(text):
            removed += 1
        else:
            kept.append(group)

    if not removed:
        return message, 0

    if kept:
        rewritten = b"".join(block.lines[: block.block_start])
        rewritten += b"".join(group.raw for group in kept)
        rewritten += b"".join(block.lines[block.block_end :])
        return rewritten, removed

    prefix = b"".join(block.lines[: block.separator_start])
    if prefix:
        prefix = prefix.rstrip(b"\r\n") + newline_for(message)
    return prefix, removed


def attribution_lines(
    message: bytes, target: re.Pattern[str], trailer_keys: set[str]
) -> list[tuple[str, str]]:
    matches: list[tuple[str, str]] = []
    for line in message.splitlines():
        match = TRAILER_RE.match(line)
        if not match:
            continue
        key = match.group(1).decode("ascii").lower()
        text = line.decode("utf-8", "surrogateescape")
        if key in trailer_keys and target.search(text):
            matches.append((key, text))
    return matches


def identity_only(header_value: str) -> str:
    parts = header_value.rsplit(" ", 2)
    return parts[0] if len(parts) == 3 else header_value


def compile_target(pattern: str, case_sensitive: bool) -> re.Pattern[str]:
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        return re.compile(pattern, flags)
    except re.error as exc:
        raise SystemExit(f"invalid --target-regex: {exc}") from exc


def selected_keys(extra_keys: Iterable[str]) -> set[str]:
    return {*(key.lower() for key in DEFAULT_TRAILER_KEYS), *(key.lower() for key in extra_keys)}


def audit_keys(extra_keys: Iterable[str]) -> set[str]:
    return {*(key.lower() for key in KNOWN_ATTRIBUTION_KEYS), *(key.lower() for key in extra_keys)}


def reachable_commits(git_base: Sequence[str], selectors: Sequence[str]) -> list[str]:
    output = run_git(git_base, ["rev-list", *selectors])
    return sorted(set(output.decode("ascii").split()))


def command_audit(args: argparse.Namespace) -> int:
    git_base = repo_git_base(args.repo)
    target = compile_target(args.target_regex, args.case_sensitive)
    keys = audit_keys(args.trailer_key)

    refs_text = run_git(
        git_base,
        ["for-each-ref", "--format=%(refname)\t%(objectname)\t%(objecttype)"],
    ).decode("utf-8", "surrogateescape")
    refs = [line for line in refs_text.splitlines() if line]
    commits = reachable_commits(git_base, ["--all"])

    identities: set[tuple[str, str]] = set()
    primary_matches: list[tuple[str, str, str]] = []
    signed_commits: list[str] = []
    message_matches: list[tuple[str, str, str, bool]] = []

    for oid in commits:
        commit = parse_commit(git_base, oid)
        identities.add((identity_only(commit.author), identity_only(commit.committer)))
        if target.search(commit.author):
            primary_matches.append((oid, "author", commit.author))
        if target.search(commit.committer):
            primary_matches.append((oid, "committer", commit.committer))
        if commit.has_signature:
            signed_commits.append(oid)

        final_block = parse_final_trailer_block(commit.message)
        final_raw = {group.raw for group in final_block.groups} if final_block else set()
        for key, line in attribution_lines(commit.message, target, keys):
            raw_line = line.encode("utf-8", "surrogateescape")
            is_final = any(raw_line in group for group in final_raw)
            message_matches.append((oid, key, line, is_final))

    tags = [line for line in refs if line.startswith("refs/tags/")]
    annotated_tags: list[str] = []
    signed_tags: list[str] = []
    for tag_line in tags:
        refname, object_name, object_type = tag_line.split("\t")
        if object_type != "tag":
            continue
        annotated_tags.append(refname)
        raw_tag = run_git(git_base, ["cat-file", "tag", object_name])
        if b"-----BEGIN PGP SIGNATURE-----" in raw_tag or b"-----BEGIN SSH SIGNATURE-----" in raw_tag:
            signed_tags.append(refname)
    try:
        worktrees = run_git(git_base, ["worktree", "list", "--porcelain"]).decode(
            "utf-8", "surrogateescape"
        )
    except GitError:
        worktrees = "unavailable (bare repository or unsupported layout)"

    print(f"REPOSITORY={Path(args.repo).resolve()}")
    print(f"REFS={len(refs)}")
    print(f"REACHABLE_COMMITS={len(commits)}")
    print(f"TAGS={len(tags)}")
    print(f"ANNOTATED_TAGS={len(annotated_tags)}")
    print(f"SIGNED_TAGS={len(signed_tags)}")
    print(f"SIGNED_COMMITS={len(signed_commits)}")
    print(f"TARGET_PRIMARY_HEADERS={len(primary_matches)}")
    print(f"TARGET_ATTRIBUTION_LINES={len(message_matches)}")
    print("IDENTITIES")
    for author, committer in sorted(identities):
        print(f"  author={author}\tcommitter={committer}")
    print("TARGET_PRIMARY_HEADER_DETAILS")
    for oid, field, value in primary_matches:
        print(f"  {oid}\t{field}\t{value}")
    print("TARGET_ATTRIBUTION_DETAILS")
    for oid, key, line, is_final in message_matches:
        location = "final-trailer" if is_final else "non-final-or-malformed"
        print(f"  {oid}\t{key}\t{location}\t{line}")
    print("SIGNED_COMMIT_DETAILS")
    for oid in signed_commits:
        print(f"  {oid}")
    print("TAG_DETAILS")
    for line in tags:
        print(f"  {line}")
    print("SIGNED_TAG_DETAILS")
    for refname in signed_tags:
        print(f"  {refname}")
    print("WORKTREES")
    for line in worktrees.rstrip().splitlines():
        print(f"  {line}")
    return 0


def command_filter_message(args: argparse.Namespace) -> int:
    target = compile_target(args.target_regex, args.case_sensitive)
    keys = selected_keys(args.trailer_key)
    original = sys.stdin.buffer.read()
    rewritten, _ = transform_message(original, target, keys)
    sys.stdout.buffer.write(rewritten)
    return 0


def load_map(path: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    new_values: set[str] = set()
    for line_number, line in enumerate(Path(path).read_text().splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 2:
            raise ValueError(f"{path}:{line_number}: expected OLD<TAB>NEW")
        old, new = fields
        if not FULL_OID_RE.fullmatch(old) or not FULL_OID_RE.fullmatch(new):
            raise ValueError(
                f"{path}:{line_number}: expected full 40- or 64-character hex object IDs"
            )
        if len(old) != len(new):
            raise ValueError(f"{path}:{line_number}: mixed object ID lengths")
        if old in mapping:
            raise ValueError(f"{path}:{line_number}: duplicate old commit {old}")
        if new in new_values:
            raise ValueError(f"{path}:{line_number}: duplicate new commit {new}")
        mapping[old] = new
        new_values.add(new)
    if not mapping:
        raise ValueError(f"{path}: empty mapping")
    return mapping


def canonical_map_bytes(mapping: dict[str, str]) -> bytes:
    return "".join(f"{old}\t{new}\n" for old, new in mapping.items()).encode("ascii")


def command_record_map(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    threads_dir = repo / ".threads"
    if not threads_dir.is_dir():
        raise ValueError(f"{threads_dir}: no .threads directory")
    if not SAFE_LABEL_RE.fullmatch(args.label):
        raise ValueError(
            "--label must start with a lowercase letter or digit and contain only "
            "lowercase letters, digits, dots, underscores, or hyphens"
        )

    mapping = load_map(args.map)
    canonical = canonical_map_bytes(mapping)
    digest = hashlib.sha256(canonical).hexdigest()
    changed = sum(old != new for old, new in mapping.items())
    destination = threads_dir / "history-rewrites" / f"{args.label}.tsv"

    if destination.exists():
        if load_map(str(destination)) != mapping:
            raise ValueError(f"{destination}: existing record has different mapping")
        print(f"RECORD={destination}")
        print("RECORD_STATUS=already-present")
        print(f"MAP_ROWS={len(mapping)}")
        print(f"CHANGED_ROWS={changed}")
        print(f"UNCHANGED_ROWS={len(mapping) - changed}")
        print(f"CANONICAL_MAP_SHA256={digest}")
        return 0

    destination.parent.mkdir(parents=True, exist_ok=True)
    created_at = args.created_at or datetime.now().astimezone().isoformat(timespec="seconds")
    reason = args.reason.replace("\r", " ").replace("\n", " ").strip()
    header = (
        "# git-author-cleanup commit rewrite lookup\n"
        f"# repository: {repo}\n"
        f"# created-at: {created_at}\n"
        f"# label: {args.label}\n"
        f"# reason: {reason}\n"
        f"# map-rows: {len(mapping)}\n"
        f"# changed-rows: {changed}\n"
        f"# unchanged-rows: {len(mapping) - changed}\n"
        f"# canonical-map-sha256: {digest}\n"
        "# format: old_commit<TAB>new_commit\n"
    ).encode("utf-8")
    with destination.open("xb") as handle:
        handle.write(header)
        handle.write(canonical)

    print(f"RECORD={destination}")
    print("RECORD_STATUS=created")
    print(f"MAP_ROWS={len(mapping)}")
    print(f"CHANGED_ROWS={changed}")
    print(f"UNCHANGED_ROWS={len(mapping) - changed}")
    print(f"CANONICAL_MAP_SHA256={digest}")
    return 0


def plan_status(text: str) -> str:
    match = re.search(r"^\| Status \| (.*?) \|$", text, re.MULTILINE)
    return match.group(1).strip().lower() if match else "unknown"


def scan_thread_references(repo: Path, mapping: dict[str, str]) -> tuple[list[ThreadReference], int]:
    changed = {old.lower(): new.lower() for old, new in mapping.items() if old != new}
    references: list[ThreadReference] = []
    ambiguous = 0
    candidates = sorted((repo / ".threads").glob("*/plan.md"))
    candidates.extend(sorted((repo / ".threads").glob("*/progress.md")))

    for path in candidates:
        text = path.read_text(errors="surrogateescape")
        status = plan_status(text) if path.name == "plan.md" else ""
        in_log = False
        for line_number, line in enumerate(text.splitlines(), start=1):
            if path.name == "progress.md" and line.startswith("## Log"):
                in_log = True
            if path.name == "progress.md":
                category = "progress-historical-log" if in_log else "progress-live"
            else:
                category = f"plan-{status}"
            for token_match in THREAD_OID_RE.finditer(line):
                token = token_match.group(1).lower()
                matches = [old for old in changed if old.startswith(token)]
                if len(matches) > 1:
                    ambiguous += 1
                    continue
                if not matches:
                    continue
                old_oid = matches[0]
                references.append(
                    ThreadReference(
                        path=path,
                        line_number=line_number,
                        token=token,
                        old_oid=old_oid,
                        new_oid=changed[old_oid],
                        category=category,
                    )
                )
    return references, ambiguous


def command_scan_thread_refs(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    mapping = load_map(args.map)
    references, ambiguous = scan_thread_references(repo, mapping)
    categories: dict[str, int] = {}
    for reference in references:
        categories[reference.category] = categories.get(reference.category, 0) + 1

    print(f"THREAD_REFERENCES={len(references)}")
    print(f"THREAD_FILES={len({reference.path for reference in references})}")
    print(f"UNIQUE_OLD_COMMITS={len({reference.old_oid for reference in references})}")
    print(f"AMBIGUOUS_PREFIXES={ambiguous}")
    for category in sorted(categories):
        key = category.upper().replace("-", "_")
        print(f"{key}={categories[category]}")
    if args.details:
        for reference in references:
            relative = reference.path.relative_to(repo)
            new_token = reference.new_oid[: len(reference.token)]
            print(
                f"REF\t{relative}:{reference.line_number}\t{reference.category}\t"
                f"{reference.token}\t{new_token}"
            )
    return 0


def resolve_ref(git_base: Sequence[str], ref: str) -> str:
    return run_git(git_base, ["rev-parse", "--verify", ref]).decode("ascii").strip()


def command_validate_map(args: argparse.Namespace) -> int:
    git_base = git_dir_base(args.git_dir)
    target = compile_target(args.target_regex, args.case_sensitive)
    keys = selected_keys(args.trailer_key)
    mapping = load_map(args.map)
    failures: list[str] = []
    message_changes = 0
    removed_groups = 0

    for old_oid, new_oid in mapping.items():
        old = parse_commit(git_base, old_oid)
        new = parse_commit(git_base, new_oid)
        if old.has_signature or new.has_signature:
            failures.append(f"SIGNED_COMMIT_IN_MAP {old_oid} {new_oid}")
        if old.tree != new.tree:
            failures.append(f"TREE_MISMATCH {old_oid} {new_oid}")
        if old.non_parent_headers != new.non_parent_headers:
            failures.append(f"NON_PARENT_HEADER_MISMATCH {old_oid} {new_oid}")
        expected_parents = tuple(mapping.get(parent, parent) for parent in old.parents)
        if expected_parents != new.parents:
            failures.append(
                f"PARENT_MISMATCH {old_oid} {new_oid} "
                f"expected={expected_parents!r} actual={new.parents!r}"
            )
        expected_message, removed = transform_message(old.message, target, keys)
        removed_groups += removed
        if expected_message != new.message:
            failures.append(f"MESSAGE_TRANSFORM_MISMATCH {old_oid} {new_oid}")
        if old.message != new.message:
            message_changes += 1

    reachable = set(reachable_commits(git_base, ["--branches", "--remotes"]))
    mapped_new = set(mapping.values())
    if reachable != mapped_new:
        missing = sorted(mapped_new - reachable)
        extra = sorted(reachable - mapped_new)
        failures.append(f"REACHABLE_SET_MISMATCH missing={missing!r} extra={extra!r}")

    remaining_target_lines = 0
    remaining_primary_headers = 0
    identities: set[tuple[str, str]] = set()
    for oid in sorted(reachable):
        commit = parse_commit(git_base, oid)
        identities.add((identity_only(commit.author), identity_only(commit.committer)))
        matches = attribution_lines(commit.message, target, keys)
        if matches:
            remaining_target_lines += len(matches)
            failures.append(f"TARGET_ATTRIBUTION_REMAINS {oid} {matches!r}")
        for field, value in (("author", commit.author), ("committer", commit.committer)):
            if target.search(value):
                remaining_primary_headers += 1
                failures.append(f"TARGET_PRIMARY_HEADER_REMAINS {oid} {field} {value}")

    if args.expect_message_changes is not None and message_changes != args.expect_message_changes:
        failures.append(
            f"MESSAGE_CHANGE_COUNT expected={args.expect_message_changes} actual={message_changes}"
        )

    if args.verify_original_refs:
        ref_lines = run_git(
            git_base,
            [
                "for-each-ref",
                "--format=%(refname)",
                "refs/heads",
                "refs/remotes",
            ],
        ).decode("ascii")
        for ref in sorted(line for line in ref_lines.splitlines() if line):
            old_ref = f"refs/original/{ref}"
            try:
                old_tip = resolve_ref(git_base, old_ref)
            except GitError:
                failures.append(f"MISSING_ORIGINAL_REF {old_ref}")
                continue
            expected_tip = mapping.get(old_tip, old_tip)
            actual_tip = resolve_ref(git_base, ref)
            if expected_tip != actual_tip:
                failures.append(
                    f"REF_TIP_MISMATCH {ref} old={old_tip} "
                    f"expected={expected_tip} actual={actual_tip}"
                )

    print(f"MAP_ROWS={len(mapping)}")
    print(f"UNIQUE_NEW_COMMITS={len(set(mapping.values()))}")
    print(f"REACHABLE_NEW_COMMITS={len(reachable)}")
    print(f"MESSAGE_CHANGES={message_changes}")
    print(f"REMOVED_TRAILER_GROUPS={removed_groups}")
    print(f"REMAINING_TARGET_ATTRIBUTION_LINES={remaining_target_lines}")
    print(f"REMAINING_TARGET_PRIMARY_HEADERS={remaining_primary_headers}")
    print(f"FAILURES={len(failures)}")
    print("REMAINING_IDENTITIES")
    for author, committer in sorted(identities):
        print(f"  author={author}\tcommitter={committer}")
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    return 1 if failures else 0


def add_target_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target-regex", required=True)
    parser.add_argument(
        "--trailer-key",
        action="append",
        default=[],
        help="additional attribution trailer key; may be repeated",
    )
    parser.add_argument("--case-sensitive", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit and validate trailer-only Git attribution cleanups."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit = subparsers.add_parser("audit", help="read-only reachable-history audit")
    audit.add_argument("--repo", default=".")
    add_target_options(audit)
    audit.set_defaults(function=command_audit)

    message_filter = subparsers.add_parser(
        "filter-message", help="remove matching groups from a final trailer block"
    )
    add_target_options(message_filter)
    message_filter.set_defaults(function=command_filter_message)

    validate = subparsers.add_parser(
        "validate-map", help="validate an OLD<TAB>NEW trailer-only rewrite map"
    )
    validate.add_argument("--git-dir", required=True)
    validate.add_argument("--map", required=True)
    validate.add_argument("--verify-original-refs", action="store_true")
    validate.add_argument("--expect-message-changes", type=int)
    add_target_options(validate)
    validate.set_defaults(function=command_validate_map)

    record_map = subparsers.add_parser(
        "record-map", help="save a durable rewrite lookup under .threads/history-rewrites"
    )
    record_map.add_argument("--repo", default=".")
    record_map.add_argument("--map", required=True)
    record_map.add_argument("--label", required=True)
    record_map.add_argument("--reason", default="Git history rewrite")
    record_map.add_argument(
        "--created-at",
        help="record timestamp; defaults to the current local ISO-8601 time",
    )
    record_map.set_defaults(function=command_record_map)

    scan_threads = subparsers.add_parser(
        "scan-thread-refs", help="audit .threads references against a rewrite map"
    )
    scan_threads.add_argument("--repo", default=".")
    scan_threads.add_argument("--map", required=True)
    scan_threads.add_argument("--details", action="store_true")
    scan_threads.set_defaults(function=command_scan_thread_refs)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.function(args)
    except (GitError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
