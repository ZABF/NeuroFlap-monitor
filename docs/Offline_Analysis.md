# Offline Analysis

Open **Analysis…** in Monitor's plot control row. The independent window has four pages: 数据质量 (quality), 任务时序 (task timeline), 传感器噪声 (sensor residuals/noise), and 离线 VQF. This version adds analysis tools; ESKF/RTS, Joint and neural-network functions remain separate tasks.

The compact UI names these pages **数据质量**, **任务时序**, **传感器噪声**, and **离线 VQF**. In Monitor, select/import a recording or receive live data in the main window, then open Analysis and use the page's one primary action. The embedded Analysis UI follows that source; it has no independent file picker, data-pair picker or recording selector. **刷新数据** takes a new main-buffer snapshot. Paths and detailed provenance are available by hovering the source description. **导出结果…** becomes available after calculation.

Settings are initially collapsed. Quality uses a searchable three-column channel list with problems expanded on demand. The task timeline hides binding rows in **任务与时间设置** and keeps cycle navigation beside the main plot. Noise uses a left input sidebar and a large result area; time/unit/bias settings, optional model comparison, and detailed statistics are independently expandable. Only parameters relevant to the selected Gaussian/Student-t/AR(1) model appear. Four headline metrics show the current recording; model and external-recording details remain available in the full statistics section. These layout changes do not change analysis algorithms or export data.

For offline-only use, without the live receiver UI:

```bash
python tools/open_analysis.py
python tools/open_analysis.py --csv path/to/capture.csv
```

The feature uses existing NumPy, PyQt5 and pyqtgraph dependencies; it adds no SciPy requirement. CSV loading, quality scans, residual computation and numerical export run in a worker. **取消本次结果** discards pending results, then waits for the current computation to finish; an export that has already started may still create its new run directory. Closing the embedded tool hides it; Monitor waits for outstanding work on application shutdown.

## Data sources

### Embedded in Monitor

- Main window replay → Analysis uses the same imported recording held in memory. It does not reopen a possibly changed on-disk file or require another file selection. The main import preserves malformed measurements for quality inspection alongside its normal finite-only plot data. These originals are tied to the current buffer epoch and cannot reappear after clearing or switching sources.
- Main window live → Analysis uses current captured original channels from DataModel. Opening Analysis obtains a snapshot, and every **检查数据 / 显示时间线 / 分析误差** run automatically obtains the latest buffer before calculation. **刷新数据** can also explicitly update it. Capturing a snapshot does not pause receiving.
- Switching source, loading another recording (including reloading the same path), or clearing the main buffer invalidates old numerical results and plots. If an old background job finishes, its result is discarded. The new source appears automatically. If a new live source is initially empty, the first available samples enable analysis automatically.
- As additional live samples arrive, completed results continue to refer to their fixed input snapshot; the source description indicates that new data is available for the next run. Same-source refresh preserves channel/task bindings and analysis settings. This is source following, not a claim that expensive statistics continuously recompute on every incoming packet.

The snapshot contains original source channels and current clock mapping, not main-plot display scale/offset transformations or the visible pan/zoom range. The full currently loaded recording/buffer is used; choose an explicit analysis time range to restrict residual analysis. Snapshot arrays, identity and configurations can be exported so the exact input is reproducible.

### Standalone offline utility

`python tools/open_analysis.py` retains an independent **打开数据…** menu because it has no main window. It can load NFMonitorCSV or a `sensor_joint_native_v1` paired handoff (`sensor_samples.npz`, then `joint_reference.npz`), with pair ID, file hash and row identity checks. Paired channels auto-bind `.measured`, `.joint` and `.bias`; invalid/quarantined/calibration-active/uncovered points are masked. This extra loader does not appear inside Monitor's Analysis.

Raw captures and earlier exported analysis runs are never rewritten.

## Offline VQF

The **离线 VQF** page selects three gyro axes and three accelerometer axes from the current main-window snapshot. It prefers `SensorTask.output.gyro_*` and `SensorTask.output.acc_*` when several derived copies exist. Units are converted from `dps`/`deg/s` to rad/s and from `g` to m/s²; the applied multipliers are shown after a run. Optionally enable magnetometer XYZ for 9D mode. It aligns existing channel timestamps, splits sessions and gaps, and runs `vqf.offlineVQF` independently on each contiguous block. It does not interpolate, extrapolate or bridge missing data. The output includes scalar-first `[w,x,y,z]` quaternions, XYZ roll/pitch/yaw display, gyro-bias estimates, rest flags and (9D) magnetic disturbance outputs. The package dependency is pinned to `vqf==2.1.2`.

This is the published VQF offline/acausal algorithm: future samples are used to calculate the current estimate. It is appropriate for an offline orientation reference or comparison with Joint/ESKF; it is not a real-time estimator and must not be silently used as a live control signal. Six-axis mode has no absolute yaw reference; 9D mode remains subject to magnetic disturbance rejection. Blocks and their parameters are recorded in the Analysis run configuration.

### Time and session semantics

Monitor's internal milliseconds are converted to seconds. Aligned channels share one recording origin, recorded in metadata. If a v4 channel has unmapped clock sessions, its entire time axis uses native seconds and is labeled `native:<clock domain>`. It cannot be combined with an aligned or unrelated-domain channel. No per-channel zeroing is applied. Session changes split quality adjacency, trigger association, reference matching and temporal analysis. Unknown or misaligned clocks must be corrected before cross-source interpretation.

## Quality page

Set a gap threshold in seconds and click **分析所有通道**. By default, each channel uses the larger of this threshold and1.5×its median positive sampling interval; disable the adaptive checkbox for a strict common threshold. The actual per-channel threshold is shown and exported. This avoids treating normal low-rate channels as missing fast-rate samples. The table reports sample/session counts, median sample rate, maximum gap, time reversals, repeated timestamps, conflicts, invalid values and invalid timestamps. Median sample rate uses positive adjacent intervals within the same session; it does not claim a configured hardware sampling rate.

Select a channel to see its original waveform, positive-interval histogram and event table. Selecting an event zooms to its time. Events retain source indices and session IDs, including issues that have no valid timestamp. Optional per-channel numeric limits report out-of-range measurements; they do not clip or repair data. Static-data, calibration and flight labels are not automatically inferred from small variance or motor command.

## Task execution timeline

Choose a **Trigger参考通道**. Each finite sample is a trigger by default; enable **仅上升沿** for a boolean pulse (`<=0.5` to `>0.5`, no invented edge at the beginning). A measurement channel such as IMU accel_x can be used as a sample-time reference, but it is not automatically treated as a hardware interrupt timestamp.

Task rows bind a task name, an execution-duration channel, its unit and the meaning of its sample timestamp:

- **开始**: interval is `[timestamp, timestamp + duration]`.
- **结束**: interval is `[timestamp - duration, timestamp]`.

Monitor's NF task-latency descriptors are published at input-capture time with value `input_age_us - output_age_us`, so these bindings default to **开始/us**. This is the exported input-to-output interval, not a claim about CPU scheduler entry or per-core occupancy. Arbitrary channels must be bound with verified duration/time semantics. The tool does not reconstruct CPU task times from ordinary sensor outputs.

Each interval associates with the latest preceding trigger in the same clock domain/session, subject to the configured maximum association age. Rows sort by median start delay relative to that trigger. Association by time is not proof of causality or shared event ID. Unmatched/domain-incompatible intervals are excluded; domains with no compatible triggers are reported.

Use cycle index / previous / next to browse a long recording, choose how many trigger periods to show, and switch between relative trigger time and recording time. Drag to pan and scroll to zoom. Hover a bar for trigger, start/end, duration, start/finish delay and whether it crosses the next trigger. Yellow indicates crossing the next reference trigger, not necessarily a missed deadline.

## Residual/noise page

Bind measurement, reference, and optionally reference bias. Apply explicit measurement/reference multipliers if units require conversion. Bias uses the reference multiplier. Coordinates, physical quantity and units must agree; the UI does not rotate vectors or guess a conversion. Select a recording-time interval if needed.

The residual definition is:

```text
measurement * measurement_scale
  - (reference + optional_reference_bias) * reference_scale
```

The reference is linearly queried at measurement times, with exact timestamps preserved. There is no extrapolation and no interpolation across nonfinite reference points or gaps larger than the configured limit. Conflicting duplicates and ambiguous time-reversal overlap become invalid reference points; identical duplicates may collapse. Axes/sessions are not silently concatenated into one continuous signal. Continuous Joint functions can later supply exact query values; paired handoff values already correspond to original sensor timestamps.

Outputs include overlaid measurement/reference, residual waveform, histogram, normal Q-Q, population mean/std, RMSE, MAD robust scale, 5/95% quantiles, skewness and excess kurtosis. ACF and one-sided Hann-window Welch PSD are computed separately for continuous, near-uniform blocks (at least32 points, RMS interval jitter≤5%, maximum deviation≤20%). Missing nominal samples split blocks. Plots show the longest eligible block and label its exact range/session; exports retain all eligible blocks. An empty temporal plot explicitly indicates insufficient suitable sampling, not zero correlation/power.

### Noise models and comparisons

Built-in configurable baselines:

- Gaussian white noise: `mean`, `sigma`.
- Student-t heavy tails: `mean`, `sigma`, `df>2`; sigma is standard deviation, not the raw t scale parameter.
- AR(1) colored noise: `mean`, stationary `sigma`, `abs(rho)<1`; rho is per sample. Stationary innovations are scaled by `sqrt(1-rho²)`.

Load/save JSON using **加载噪声模型 / 保存噪声模型**. Example:

```json
{"kind":"ar1","mean":0.0,"sigma":0.08,"rho":0.85}
```

Model overlays use deterministic random seed123 and show generated distribution/quantiles and theoretical ACF. These are descriptive comparisons, not a fitted calibration, significance test, or an automatically selected sensor model.

For paired `*_x/y/z.measured` and `.joint/.bias` channels, **计算同组XYZ残差协方差** matches exact measurement timestamps/session across axes; UWB uses XY. Hover the result label for covariance (measurement units squared) and correlation. It does not interpolate one measurement axis onto another.

To compare another recording/dataset, first select it in the main window (or use the standalone loader), analyze with the same settings, and export its run. Load that run's `noise.json` via **对比另一份分析结果…**. This overlays a saved result; it does not change Analysis's current input source. Measurement/reference multipliers, gap thresholds, unit declarations and bias-correction policy must match. The user still verifies coordinate conventions, reference method and comparable operating conditions; the UI cannot establish those from channel names alone. Compare selected motion/command regimes, not just pooled whole recordings.

## Export and reproducibility

**导出本次分析…** chooses a parent directory and creates a unique `analysis_<UTC>_<microseconds>Z` child:

- `manifest.json`: recording source, hash, metadata, configurations and output hashes.
- `source_snapshot.npz` when analyzing an in-memory Monitor snapshot, preserving the actual source arrays and descriptors used in the run. Code hashes are also recorded in the manifest.
- `quality.json`, `quality_summary.csv`, `quality_events.csv`.
- `timing.json`, `task_intervals.csv`.
- `noise.json`, `residual.csv` (invalid matches explicitly flagged), optional covariance within noise.json.
- `comparison.json` if an external analysis was overlaid.
- PNGs of applicable current plot views; quality PNGs show the selected channel and timeline PNGs the selected trigger window. Numerical export covers all calculated rows.

When using same-source Joint, these are fitted-reference residuals, not independent truth errors. Joint smoothing, bias priors, UWB preprocessing, timing and actual sensor errors all affect the results. Do not directly treat these variances as calibrated intrinsic sensor noise densities, bias random walks, or filter Q/R.

## Checks

```bash
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -q
```

The existing full suite includes `tools/clean_ch3_segments.py`, which requires SciPy in the test environment. The new Analysis runtime and its own tests do not require it. Tests cover malformed/duplicate/session timestamps, task anchors/ordering, clock-domain rejection, gap-safe reference alignment, numerical moments/PSD, paired dataset validation, asynchronous UI, and immutable exports.
