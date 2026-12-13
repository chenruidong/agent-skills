---
name: reproduce-result
description: Trace an existing figure, panel, or statistic to its empirical input; extract independent code for that single result and build an interactive HTML explainer of its idea and steps. Use when asked to simplify, reproduce, or teach a result, rather than develop a new analysis or make a generic tutorial.
metadata:
  version: "1.5.0"
  author: "Ruidong Chen"
  license: "MIT"
---

# Reproduce one result

Deliver two linked artifacts: code a reader can follow from data to the selected
result, and an interactive explainer a reader can follow from input to
calculation. Scope both to the particular result. Match the explanation's
length to the idea: a short sequence for a count, a research talk for a complex
inference. Do not impose a slide count, word count, or fixed template.

## Trace before extracting

Start with the actual artifact or reported number. Identify its session, panel,
cohort, parameters, producer, and revision from captions, companion tables,
summary/provenance files, run commands, and code. Follow the producer backwards
through the helpers that affect the selected result until reaching the empirical
input. Resolve meanings from task code, not from the apparent neural pattern.

Write a compact trace showing input → selection → transformation → estimator →
display. Name the files/functions and effective parameters, including units,
clock, windows, bin edges, exclusions, labels, normalization, uncertainty, folds,
and null/reference model when they affect this result. A neighboring panel's
computation need not come along. If the input or recipe cannot be established,
state the missing evidence; never invent data or silently replace the target.

For `analysis_imitation`, read [the session contract](references/session-contract.md).
For concrete extraction choices, read the relevant example in
[worked examples](references/worked-examples.md), not all examples by default.

## Make the computation independent and legible

Use one script or a small set of files. Put this result's fixed input and
parameters near the top. Prefer explicit arrays, ordinary functions, and a
straight path from input to output. Include a short run command and dependencies.

Carry over **everything that changes the scientific result**. Meaningful
selection, missing-data exclusions that define the estimator, trial ordering,
label rules, padding before convolution, train/test separation, regularization,
and null construction are computation even when implemented as `if` statements.
Do not simplify them away. A mathematically equivalent simplification is useful
when its numerical equivalence is checked and its reasoning is recorded.

Leave out tests, assertions, catches for hypothetical inputs, retries, generic
schema adapters, configurable frameworks, caches, pipeline scheduling, unrelated
batch loops, and the original pipeline's report machinery from the extracted
computation. Keep the small output writing needed for this result and explainer.
State the known input schema and assumptions beside the code. Let an incompatible
input fail normally. Keep investigation and verification
outside the code a reader studies.

Avoid calling the original analysis runner or hiding key computations in imports
from it. A small I/O module is reasonable; inspect the project's reader first,
then verify an extracted reader against it. The delivered bundle should run from
an unrelated directory with the stated scientific libraries and empirical input.
Never start a reproduction by loading the old result's CSV/NPZ as its data source.
Those files are comparison targets, unless an explicitly verified derived cache
is part of a result too large to recompute and that limitation is disclosed.

Run the extracted code. Compare the selected numerical result and intermediate
support to the saved target or original producer. For figures compare the backing
numbers, not just pixel similarity. PCA signs can flip: compare explained variance
and geometry, and disclose sign alignment used only for comparison. If the old
result differs, distinguish a faithful reproduction, a current-code result, and
a historical mismatch. Do not relabel the latter as success.

## Teach the idea with the actual result

Make standalone, responsive HTML that opens directly and works on a phone. Lead
with the reproduced figure or statistic, then show the operations that produce
it. Link the independent code and numerical output. Use the amount of explanation
the computation needs; a simple count and a complex inference need different
lengths and structures.

### Explain the procedure precisely

Explain classification and label assignment in plain language: identify the
input, the decision rule, and the resulting category. Preserve relevant windows,
thresholds, exclusions, and tie rules. For example, explain how the joystick
sample farthest from neutral determines left or right; do not encode that simple
rule as an indicator equation.

Use equations for calculations that the walkthrough subsequently works through
or reuses. Omit standalone formulas and symbols that are never used again.
Follow each retained equation immediately with concise symbol definitions,
units, and actual parameter values. Explain selection, alignment, estimation,
normalization, model fitting, and uncertainty only as they enter this result's
path. Use native MathML or self-contained math rendering at phone width.

Keep the walkthrough technical and procedural. Preserve label definitions and
scientific distinctions that change the calculation. Omit interpretive lectures,
unrelated claims about what the result establishes, generic caveats, and
preservation/navigation boilerplate. Put detailed provenance and historical
mismatches in collapsed details or downloads; keep effective parameters visible.

### Visualize consequential operations

Show the intermediate data and transformation where a reader needs to understand
how an operation works. For a scanning or stability procedure, show the actual
sequence on a labelled axis, movable reference/evaluation windows, the score and
cutoff, the block acceptance criteria, and the retained interval or set. Window
sizes and thresholds alone do not explain the procedure.

When explaining how a raster becomes a rate, put the corresponding PSTH below
it. Show the counting interval and the conversion from counts to Hz; state bin
width, edge conventions, trial-count normalization, and any smoothing. Use actual
result data throughout; identify illustrative data or modifications explicitly.

Make axis labels explicit about the quantity and its units, with enough context
to identify whose signal is shown. For example, use "Unit 4 firing rate
(spikes/s)", rather than "Hz" or "Full recording". Name what is counted on count
axes and what occurs per unit time on rate axes. For dimensionless quantities or
index axes, name the score, normalization, or indexed item. Explain bin duration
and aggregation in the nearby caption; the caption does not replace a clear axis
label.

### Give controls coherent coordinates

Keep useful drag/range controls that expose a meaningful operation or
intermediate quantity. Label alternative parameters or windows as exploration
and keep the reproduced settings and outcome available. Coordinate linked views:

- For an event selector linked to a session overview, keep the full-session trace
  and axes fixed while moving the selected-event marker.
- A time slider uses time as its value and shares the linked plot's time range
  and horizontal scale. Snap to the nearest event when selecting discrete events;
  moving right advances through the recording once.
- Previous/next buttons and keyboard steps follow chronological event times.
  Maintain a separate mapping to condition-grouped rows in the result display.
- Linked plots share the selected cohort/filter, time coordinates, and highlighted
  interval. A raster and PSTH must update together when the row group changes;
  moving their counting-window highlight keeps the underlying data fixed.

### Check the delivered view

Make scientific marks readable at their rendered size, especially on a phone.
Give raster ticks enough visible height and thickness; changing display size
preserves spike coordinates and trial membership. Keep equations, axes, labels,
and controls legible without horizontal page overflow.

Review the teaching text as well as the layout: are classification rules clear
in prose, does every equation serve a later calculation or explanation, and does
each axis identify its quantity and units (or its dimensionless/index meaning)?

Use a browser when available to check primary interactions at desktop and phone
widths. Verify that linked markers/highlights agree, time navigation is monotonic,
boundary controls work, and fixed overviews remain fixed. Compare displayed counts
and rates with the independent computation. Keep scripts/data local or embedded
so viewing does not require external CDNs. Upload empirical material only to a
user-requested destination.

## Package and show

Use a fresh, task-owned output directory. Keep historical artifacts and raw input
unchanged. Include the script(s), dependency/run notes, reproduced numerical output
or figure, explainer, and a concise provenance record with exact source hashes,
producer revision, selection/parameters, and numerical comparison. An index is
useful when the user requests several examples. For requested phone access,
inspect existing services and Serve routes, then expose only the deliverable
folder through a loopback service and an available private Tailscale Serve route.
Verify the live link. Honor the project's skill installation and handoff rules.

When asked for examples, sample from an explicit eligible pool with a recorded
random seed. Stratifying by result type can exercise different methods; say that
it is stratified, record the candidate pool, and do not choose by significance
or visual attractiveness. Record exclusions and redraws with their reasons.
Examples inform the workflow; they are not machine learning or a claim of general
validation.

---

Authored by Ruidong Chen (MIT License).
