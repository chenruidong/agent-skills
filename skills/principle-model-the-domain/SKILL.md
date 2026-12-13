---
name: principle-model-the-domain
description: "Use when defining scientific labels, state transitions or data models, especially when two distinct concepts share a flag, identifier or representation. Preserve their meanings from the authoritative source through downstream consumers."
metadata:
  author: "Lauren Tan (lightly adapted)"
  license: "MIT"
  source: "https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-model-the-domain"
---

# Model the Domain

Encode the domain in a data structure instead of scattering it across conditionals. The right structure makes invalid states unrepresentable and deletes branches.

Reach for a state machine instead of scattered booleans or phase checks, a typed model instead of loose parameters, a map, registry, or discriminated union instead of branching spread across files, a reducer instead of ad hoc mutations, and an index, queue, or normalized collection where the access pattern calls for it.

Do not force it. Keep boring code when the shape is clear, local, and unlikely to grow, and distrust an abstraction that adds indirection without removing branches or invalid states.

The sign that you skipped this: a feature that grows an if/else chain by one more branch, or a second boolean that must stay in sync with the first.

## Example

When different images can share a task role, carry image identity and role separately. Check a pair that shares one attribute and differs on the other.

Adapted from [Lauren Tan’s pstack](https://github.com/cursor/plugins/tree/faa9c56d0f8034ef75948c7f0dc411ff2d950251/pstack/skills/principle-model-the-domain).
