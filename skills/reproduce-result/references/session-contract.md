# analysis_imitation: boundary and meanings

An existing-result extraction is separate from developing or integrating a new
analysis. Keep the user's explicitly requested independent scripts isolated;
do not add an analysis subcommand, tests, or Slurm stage just for this extraction.

## Empirical source

For the exact requested `<sid>`, inspect these in order:

1. `/data/results/<sid>/analysis/nwb/<sid>_session.nwb`
2. `/Volumes/Transfer/cluster_results/<sid>/analysis/nwb/<sid>_session.nwb`

Use the first exact file. Ignore AppleDouble files. Do not use the checkout's
scratch `cluster_results/`, a different session, external dbases/scenes, or an
unbound prepared tensor. If neither mounted source is available, report that.

During investigation use `imitation_phys.session_file.read_session_file`, confirm
session identity and nonzero support for required units/trials/events, and record
`source_identity()` (full SHA256 and size). Source freshness is a separate audit:
`stale_sources()` with inaccessible historical source paths does not establish
freshness or sort-to-stability linkage. Preserve frozen NWBs and reports.

## Small independent I/O

Inspect actual schema before extracting I/O. The worked examples use:

- `processing/events/events_aligned`: `event`, `t_ephys_s`, `trial_index`,
  `object_uid`, `within_ephys_recording`, `info_json`.
- `units`: `id`, `quality`, ragged `spike_times` with cumulative
  `spike_times_index`. Spike times are already on the ephys clock.
- `intervals/trials`: `id` and `complete`. Some files have no stored `initiated`
  column; the project reader derives it. For the worked PCA, selecting actual
  `trial_initiation` events also excludes uninitiated trials, so that derivation
  is unnecessary for this particular result.
- `processing/behavior/BehavioralTimeSeries/joystick_x`: `data`, `timestamps`.
  Preserve the project's stable timestamp ordering.

These are examples of inspected schemas, not a generic NWB standard. Verify
any new result's exact arrays and selections against the project reader. Do not
paste a hand-written HDF5 reader without inspecting its data contract first.

## Scientific choices

World is `trials/block_type`. Observed trial intention is the canonical task
classifier's full-trial PP/PM/MM/NA action pattern. Object actions are touch/avoid,
with prey/predator outcomes kept separate. Do not describe intention as a latent
belief or causal state. `NA` is a literal label, not missingness.

Read the canonical MWorks source (`../mworks/imitation/`, or its verified current
clone). The original Dropbox path may be unavailable after migration. Classifier
code may be reused/extracted; external files never supply empirical labels.

Stability is an explicit analysis policy. If the target uses it, derive it from
the exact NWB (or a verified content-bound cache); never copy legacy embedded
masks as eligibility. The worked population PCA uses quality `sua,good` with no
stability filter. The worked object-level phi includes all four outcome types,
including bars, just as its original producer does; that is different from the
trial-intention classifier, which excludes bars.

For a world test, joystick movement is the only nuisance. Do not remove previous
or next roles, action/outcome, order, side, or reward history. Preserve an existing
world test's scientific meaning rather than changing it during extraction; flag
an existing over-control if found. The worked intention PCA is descriptive, not
a world test, held-out decoder, or significance claim.
