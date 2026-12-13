---
name: principle-prove-it-works
description: "Before declaring a bug fix, feature, import or analysis complete, verify the observable result using a representative input and the real user or data path. Use when green tests, build success or parity could miss the reported symptom."
metadata:
  author: "Lauren Tan (lightly adapted)"
  license: "MIT"
  source: "https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-prove-it-works"
---

# Prove It Works

Verify every output by checking the real thing directly: run the feature, read the actual value, inspect the diff. Proxies (file mtimes, self-reports, cached output, "it compiles") do not count. When a check fails, suspect the observation method before the system.

Script the check when you can. A deterministic script that reruns the comparison beats a one-time look. Keep its output where the human can see it, and commit it only when the trail must be auditable later.

## Example

Replay an affected night through the score screen, or compare decoded events from a real multi-object row with the reference reader. State which observation would have failed before the fix.

Adapted from [Lauren Tan’s pstack](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-prove-it-works).
