---
name: principle-separate-before-serializing-shared-state
description: "Use before concurrent jobs, multi-agent edits or long A/B comparisons that depend on a shared checkout, path, output directory or mutable baseline. Isolate inputs and outputs before adding locks."
metadata:
  author: "Lauren Tan (lightly adapted)"
  license: "MIT"
  source: "https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-separate-before-serializing-shared-state"
---

# Separate Before Serializing Shared State

When concurrent actors might write the same file, branch, key, or object, first ask whether they need one shared object or are publishing independent facts. Default to giving each actor its own file, key, branch, or state directory, and merge only where the state is read. Two workers writing their own field into one `state.json` is still shared mutation.

Only when one shared write target is a real invariant, serialize access structurally (a lockfile, a single writer, sequential phases, compare-and-swap). Instructions are not concurrency control, and "we need a lock" is a smell to check first.

## Example

For a baseline comparison, give each side its own checkout at the intended revision and its own output directory. Verify both revisions before starting and record the revision with each result. Keep the checkouts alive until their readers finish.

Adapted from [Lauren Tan’s pstack](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-separate-before-serializing-shared-state).
