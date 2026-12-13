---
name: git-author-cleanup
description: Safely audit and rewrite existing Git history to remove unwanted co-author or attribution trailers while preserving code trees, topology, and human attribution. Use when cleaning Claude, bot, or other unwanted attribution from commits across local and remote refs; do not use merely to configure the identity or signing policy for future commits.
metadata:
  version: "1.0.0"
  author: "Ruidong Chen"
  license: "MIT"
---

# Git Author Cleanup

Treat attribution cleanup as a controlled history rewrite. A successful command is not sufficient evidence: prove that only the intended metadata changed, keep a tested recovery path, and verify the result from the remote.

This skill's deterministic helpers cover **commit-message attribution trailers**. They also inventory primary author/committer fields and cryptographic signatures so those cases are not silently conflated with trailers.

## Establish scope

Before mutation, resolve:

- repository and every local/remote ref in scope;
- target identity regex, such as `Claude|anthropic\.com`;
- exact trailer keys to remove; and
- whether the user wants local history only or the remote rewritten too.

A request to clean a named remote repository authorizes that repository's guarded history update, not other repositories, account settings, tags that were not discussed, or deletion of recovery data.

Classify every match:

1. `Co-Authored-By`, `Signed-off-by`, or another final message trailer;
2. primary `author` or `committer` header;
3. `gpgsig` commit header or signed/annotated tag; or
4. ordinary prose, filenames, branch names, or documentation.

Remove only category 1 unless the user explicitly requests a different category. Preserve ordinary mentions such as `CLAUDE.md`. If the target is a primary author/committer, stop until the user supplies the correct human replacement identity. If signed commits or signed tags are in scope, explain that rewriting invalidates the signatures and get explicit direction.

## Non-negotiable safety invariants

- Inventory before mutation: status, worktrees, refs, tags, remotes, target matches, identities, signatures, and object health.
- Create the backup before the rehearsal. Use both a full filesystem copy of the repository (including `.git`, reflogs, configuration, working tree, and ignored thread records) and a verified `git bundle --all`. Separately preserve any linked worktree with uncommitted or untracked work.
- Put the backup outside the repository, checksum the bundle, and never overwrite or prune it during cleanup.
- Keep the primary checkout unchanged until an isolated one-commit rehearsal and a full isolated rewrite both pass.
- For trailer-only cleanup, every rewritten commit must retain its tree, author, committer, author/committer timestamps, non-parent headers, and mapped parent order. Only the selected trailer group and its separator may change.
- Preserve all human trailers. Do not use a broad search-and-replace over commit messages.
- Preserve the complete validated old-to-new commit map as a durable lookup. When `.threads/` exists, store a self-describing copy under `.threads/history-rewrites/`; otherwise store it beside the verified backup bundle. Do not leave the only copy in a temporary directory.
- Audit `.threads/` for rewritten commit IDs. Never alter append-only `progress.md` Log entries, historical Decisions, completed Steps, or other records of what a repository pointed to at the time. Use the lookup to interpret those references; update only current-state/next-action text and still-actionable plan instructions after semantic review.
- Do not expire reflogs, garbage-collect old objects, delete backups, or prune worktrees as part of this workflow unless separately requested.
- A remote push requires live ref inspection, exact old-tip leases, a successful dry run, and post-push verification. If the server cannot update all scoped refs atomically, stop and ask before using a partial multi-push sequence.

## Helpers

Use `<skill-dir>/scripts/git_author_cleanup.py`:

```bash
python3 <skill-dir>/scripts/git_author_cleanup.py audit \
  --repo /absolute/path/to/repo \
  --target-regex 'Claude|anthropic\.com'
```

`audit` is read-only. It reports reachable commits, refs, identities, primary-header matches, commit signatures, tags, and attribution-like message lines.

The message filter reads raw commit-message bytes on stdin and writes the transformed bytes to stdout:

```bash
python3 <skill-dir>/scripts/git_author_cleanup.py filter-message \
  --target-regex 'Claude|anthropic\.com'
```

The filter removes only `Co-Authored-By` by default. Pass additional `--trailer-key KEY` options only for other keys the user put in scope. The audit still reports target matches under common attribution keys. The filter only edits the final, syntactically valid trailer paragraph and leaves ordinary prose and human trailer groups byte-for-byte intact.

After a rewrite that records a two-column `OLD<TAB>NEW` map, validate it with:

```bash
python3 <skill-dir>/scripts/git_author_cleanup.py validate-map \
  --git-dir /absolute/path/to/isolated-rewrite.git \
  --map /absolute/path/to/old-new.tsv \
  --target-regex 'Claude|anthropic\.com' \
  --verify-original-refs
```

The validator is deliberately strict and supports trailer-only rewrites. Any primary-header or signature change fails validation. Use `--verify-original-refs` only when the rewrite mechanism retained `refs/original/*` (as `git filter-branch` does); otherwise compare saved old ref tips to new ref tips separately.

After validation, save a durable, self-describing copy of the complete map (changed and unchanged rows) when the repository uses thread records:

```bash
python3 <skill-dir>/scripts/git_author_cleanup.py record-map \
  --repo /absolute/path/to/repo \
  --map /absolute/path/to/old-new.tsv \
  --label YYYY-MM-DD-short-rewrite-label \
  --reason 'Remove unwanted co-author attribution'
```

The command refuses to overwrite a different record and reports a canonical SHA-256. Audit references before and after reviewing live thread text:

```bash
python3 <skill-dir>/scripts/git_author_cleanup.py scan-thread-refs \
  --repo /absolute/path/to/repo \
  --map /absolute/path/to/repo/.threads/history-rewrites/YYYY-MM-DD-short-rewrite-label.tsv \
  --details
```

This scan is read-only. Treat `progress-historical-log` references as intentionally historical. Review `progress-live` and active or parked plan matches individually; do not perform a global substitution across `.threads/`.

## Workflow

1. Run the audit and direct Git inventory. Record pre-existing `git fsck --full --strict` issues; retry with `--no-reflogs` only to distinguish malformed reflog files from object corruption, not to hide the first result. Confirm all remaining human identities with the user when they are not obvious.
2. Create and verify the full-copy backup and portable bundle. Record absolute paths, checksum, initial ref tips, worktree status, and recovery guidance.
3. Rehearse only the newest affected commit in a disposable clone. Compare old/new tree, parent list, raw non-parent headers, binary diff hash, patch ID, and full message diff. The message diff must contain only the selected attribution trailer and its separator.
4. Clone an isolated mirror with copied objects (`--mirror --no-local --no-hardlinks`). Rewrite branch and remote-tracking histories there, recording every old/new commit pair. Prefer the installed `git filter-repo` when it can produce the required map; otherwise a small built-in `git filter-branch` run is acceptable. Restrict traversal to commit-bearing refs—do not blindly pass `--all` when non-commit tool refs exist.
5. Run `validate-map`, strict object checks, and a ref-name/type comparison. Zero failures is required. Confirm that the number of reachable commits is unchanged, the expected number of messages changed, no targeted trailer remains, all retained identities are human, and every ref tip maps exactly.
6. Re-query the live remote immediately before pushing. Abort if a ref moved, appeared, or disappeared; rebuild from the new remote state rather than weakening the lease. Run the exact push with `--dry-run --atomic` and one explicit `--force-with-lease=<ref>:<old-tip>` per ref, then execute the identical push without `--dry-run`.
7. Import verified objects under temporary staging refs. Install local branches and remote-tracking refs with a single `git update-ref --stdin` transaction containing expected old hashes. Do not update a symbolic alias such as `origin/HEAD` separately from its target. Delete only the temporary staging refs after verification.
8. Make a fresh mirror clone from the remote and audit that clone. Verify exact tips, commit count, zero targeted trailers, intended identities, trees, and strict object health. Confirm the primary worktree is clean and synchronized.
9. Persist the validated full map with `record-map` under `.threads/history-rewrites/` when thread records exist, or beside the backup bundle otherwise. Run `scan-thread-refs`. Preserve historical references and update only semantically live operational references; then re-scan and explain the residual historical count.
10. Report the backup path/checksum, durable map path/checksum, affected-message count, old/new tips, local and fresh-remote validation results, thread-reference audit, and any caveats. Warn that old clones must be recloned or carefully reset; merging the old history can reintroduce the removed commits. Note that the requested backup and historical thread entries intentionally preserve pre-rewrite attribution and commit IDs.

## Stop conditions

Stop before mutation or pushing when any of these remains unresolved:

- dirty or linked-worktree changes are not backed up;
- the target appears in a primary author/committer header without an approved replacement;
- signed commits or signed/annotated tags would be altered without explicit approval;
- tag or remote scope is ambiguous;
- repository integrity errors are unexplained;
- the remote cannot be queried or authenticated;
- any live ref differs from the recorded lease;
- the rewrite map, tree/topology checks, exact message transform, or fresh-clone audit fails.

---

Authored by Ruidong Chen (MIT License).
