# Worked examples: tested extraction choices

These are five empirical demonstrations used to refine the skill. The first three use Python's
`random.Random(20261010)`, one uniform draw per result family among mounted
sessions. The two neuron examples use `random.Random(20261011).sample(pool, 2)`
from 460 eligible saved single-unit rows. The full pool and the explicit redraw are in
[examples/sampling.json](../examples/sampling.json).

## A table: event counts

- **Target:** September 2 `analysis/tables/event_counts.csv`, every one of its
  69 counts, derived from 142,574 aligned event rows.
- **Trace:** `events.extract_events` → `event.value_counts()` → the embedded
  session table `processing/events/events_aligned/event`.
- **Extraction:** [event_counts.py](../examples/event_counts.py) and the small
  shared [session_nwb.py](../examples/session_nwb.py). No spike reader, label
  classifier, modeling, or completeness filter contributes to the count.
- **Teaching:** [event-counts.html](../examples/event-counts.html) uses three
  short steps and lets the reader inspect actual outcome-event rows. Four
  outcome categories explain the operation; the reproduced output has all 69.
- **Comparison:** all values match exactly. The equation is a sum of
  indicator functions; the final step checks that all counts sum to the row count.

## A statistic: touch versus joystick direction

- **Target:** September 1 `object_outcome_unit_psth_summary.json`, its
  `touch_direction_phi` and the supporting 2 × 2 table.
- **Trace:** `object_outcome_psth.pre_outcome_direction_epochs` →
  `decoding.object_outcomes` + embedded `joystick_x` →
  `decoding.label_contingency` → phi.
- **Extraction:** [touch_direction.py](../examples/touch_direction.py). Four
  outcome event names supply touch/avoid. All object outcomes, including bars,
  enter this statistic. Search the half-open pre-outcome second; retain samples
  with |x| ≥ 0.04; take the sign of the largest absolute active excursion.
  Excluding objects with no crossing defines the statistic; keep that `if`.
- **Result:** 948 outcomes, 842 matched, 106 without direction. Table rows
  approach/avoid and columns left/right are `[[195,219],[243,185]]`.
  Phi is −0.0968081003001934. All support and numbers match exactly.
- **Teaching:** [touch-direction.html](../examples/touch-direction.html) lets
  the reader inspect 20 actual joystick windows, the threshold and selected
  peak, and change counts to row percentages. Its peak-selection equation is a
  legacy presentation; use prose for that classification rule in new explainers.
  Its phi equation is used in the numeric substitution that follows.

## A figure panel: intention-averaged population PCA

- **Target:** September 4 `population_trial_initiation__intention_events`,
  its four neural trajectories and PCA variance. Neighboring event-density
  panels and behavior-sequence projections are outside the selected panel.
- **Trace:** `population.collect_intention_event_data` +
  `decoding.trial_intentions` + canonical MWorks `trial_intention.py` →
  `build_condition_tensor` → `fit_normalization` → `population_pca`.
- **Extraction:** [population_pca.py](../examples/population_pca.py). It
  carries the classifier's binary-outcome/two-visual-ID path, bar exclusion,
  chronological ordering, and first-valid-object PM exception. It reads
  `info_json`, not a nonexistent `info` dataset. It uses actual initiation
  events rather than assuming a stored `initiated` column. No repo imports.
- **Meaningful simplification:** padded spike counts can be averaged before
  applying the fixed Gaussian because both operations are linear. Padding,
  1-ms bins, 100-ms sigma, truncation at 4 sigma, and range + 5 Hz scaling
  remain. Fit one PCA on all conditions and all 1-ms bins; 40-ms sampling is
  only for display.
- **Result:** same 190 selected units and PP/PM/MM/NA trial counts
  44/84/47/144. PC1 captures 17.3367585464%; PC1+PC2 capture 29.0964922350%.
  Full mean-rate tensor maximum error is 6.4e-14 Hz, explained-variance error
  5.3e-16. Full PCA scores also agree after a possible per-axis sign flip.
  [provenance.json](../examples/provenance.json) records exact comparisons,
  source NWB hashes, producer/helper code hashes, and runtime versions.
- **Teaching:** [population-pca.html](../examples/population-pca.html) takes
  eight steps. It illustrates the classifier, switches raw/normalized rates,
  shows variance captured, and moves through the actual trajectories in
  different PC planes. The steps show alignment, convolution, normalization,
  SVD, explained variance, and projected scores as equations with short symbol legends.
- **A real limit discovered:** the initial seeded draw selected September 15,
  whose saved panel has 230 units but current quality labels select 227, and
  target unit 473 is absent. It was recorded as a historical mismatch. A
  seeded redraw among seven exact-cohort candidates selected September 4.
  Never insert the old tensor as data or quietly use the current cohort and
  call that reproduction.

## A single-neuron figure: initiation raster

- **Target:** September 4 unit 243, the trial-initiation raster panel in its
  saved rates/raster figure. Extract its rows, relative spike coordinates,
  order, group labels, and first-object-onset markers.
- **Sampling:** `random.Random(20261011).sample(pool, 2)` over 460 saved `sua`
  rows with finite nested tests. Assign the first draw to raster and the
  second to selectivity. No significance or effect-size screening.
- **Trace:** `unit_rates.collect_triggers` / `_raster_frame` → stable trials,
  canonical observed trial labels and embedded initiation/onset events →
  one unit's NWB spike train.
- **Extraction:** [single_neuron_raster.py](../examples/single_neuron_raster.py),
  [unit_preparation.py](../examples/unit_preparation.py), and the small reader.
  Recompute stability from this NWB: completed initiated display windows,
  70/25-trial forward/backward anomaly scans, cutoff 0.1; blocks ≥150 trials,
  mean >0.25 Hz, CV <1.3, compatibility floor 0.25. Intersect with whole-trial
  availability and within-recording events. No legacy mask is loaded.
- **Result:** stable interval [0,358), 319 trials; PP/PM/MM/NA = 44/84/47/144;
  633 spike marks within [−1,+2] s. All rows, marks, and onset offsets agree
  with the saved backing CSVs to round-trip precision.
- **Teaching:** [single-neuron-raster.html](../examples/single-neuron-raster.html)
  shows the recorded trial-rate sequence against original trial index, movable
  70/25-trial forward/reverse windows, normalized likelihood scores and the 0.1
  two-score cut rule, and the actual block-size/rate/CV retention criteria.
  It also lets the reader drag through actual trials, compare absolute/relative
  coordinates, filter displayed groups, and move a 100 ms counting window.
  The alignment step includes a fixed full-recording 1 s count-rate trace with
  a linked initiation marker. Its slider uses the same time scale, snaps to the
  nearest initiation, and aligns its thumb with the marker; buttons/arrow keys
  follow time order across the condition-grouped raster rows.
  A linked unsmoothed 100 ms PSTH averages the displayed rows, shares the
  raster time scale/highlight, and exports counts/rates in `psth.csv`.
  The bin rate is a labelled explanatory view; the original smoothed PSTH
  and six other phase panels are outside the selected raster.

## A single-neuron statistic: unique variance and nested F

- **Target:** September 2 unit 180's additive coefficients, direction/intention
  unique R², F, and parametric p in `selectivity_classes_units.csv`.
- **Trace:** `pre_outcome_direction_epochs` → unit-specific stable objects →
  `window_rates_hz` → `partition_unit` / `unique_variance`.
- **Extraction:** [single_neuron_selectivity.py](../examples/single_neuron_selectivity.py)
  and the same meaningful selection helper. Include bars and all four
  outcomes; assign direction from the maximum active joystick excursion
  in [outcome−1 s,outcome), threshold 0.04. Response is an unsmoothed
  spike count / 1 s. Fit [intercept, right, touch] and each two-column
  reduction. Compute added SS, unique SS / total SS, and F with 1/1193 d.f.
- **Result:** 1,196 identical selected objects. Touch unique R² =
  0.145637702004474, F = 205.717035363949; direction unique R² =
  0.007534765746903, F = 10.643052247330. F, p, unique variance, and
  coefficients agree with the selected saved row to floating-point precision.
- **Selection detail:** current NWB-derived stability has 341 completed,
  initiated trials in [0,345); the legacy record counted 346 stable trials.
  The object IDs, labels, support and selected statistic remain identical.
  Report this difference; do not claim an exact legacy trial-count reproduction.
- **Scope:** a single-neuron F/unique-variance statistic needs this neuron's
  data. A target q-value or class label would also require the original
  correction cohort; those are not reproduced here. The permutation control
  and neighboring PSTH are outside this target, so no cohort RNG loop is extracted.
- **Teaching:** [single-neuron-selectivity.html](../examples/single-neuron-selectivity.html)
  walks from object labels through count rates, least squares, reduced RSS,
  unique R², and F/p. A response-width slider recalculates an explicitly
  labelled alternative window from actual spikes. Another slider highlights
  real objects after residualizing the other factor. The saved 1 s result stays available.

## What changed the skill

Inspect the serialized NWB schema before extracting readers; preserve literal
`NA` when reading comparison CSVs (`keep_default_na=False`); compare the actual
cohort before making a historical-result claim; simplify equivalent mathematics
without dropping its scientifically meaningful parameters. These are targeted
lessons from the demonstrations, not an invitation to add defensive frameworks
to the extracted code.

The user refined the teaching style after v1: keep explanations procedural and
omit interpretive sentences unrelated to the calculation. Later review of the
September 15 unit 4 explainer sharpened this guidance: describe classification
in plain language, omit equations and symbols that the walkthrough never uses
again, and make each axis explicit about its quantity and units. For example,
"Unit 4 firing rate (spikes/s)" identifies both the signal and what is counted per
second. Preserve meaningful drag controls and keep effective parameters visible;
define symbols beside equations that are retained for subsequent calculations.

Window-based selection is taught with an actual rate trace, movable windows,
score plot, acceptance criteria, and the final retained interval. Generic
preservation/navigation footers are omitted from the main walkthrough.
