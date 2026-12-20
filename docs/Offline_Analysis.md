# Offline Analysis

Open **Derived…** for physical time-series transforms. Open **Analysis…** in the plot controls for five diagnostic pages covering 数据质量, 任务时序, 传感器噪声, 舵角拟合质量 and 动力学递推. The embedded window follows the main recording or live buffer. **刷新数据** takes a new snapshot and **导出结果…** saves completed reports.

Settings are initially collapsed. Quality uses a searchable three-column channel list with problems expanded on demand. The task timeline hides binding rows in **任务与时间设置** and keeps cycle navigation beside the main plot. Noise uses a left input sidebar and a large result area; time/unit/bias settings, optional model comparison, and detailed statistics are independently expandable. Only parameters relevant to the selected Gaussian/Student-t/AR(1) model appear. Four headline metrics show the current recording; model and external-recording details remain available in the full statistics section. These layout changes do not change analysis algorithms or export data.

For offline-only use, without the live receiver UI:

```bash
python tools/open_analysis.py
python tools/open_analysis.py --csv path/to/capture.csv
```

The feature uses NumPy, PyQt5 and pyqtgraph, plus `vqf==2.1.2` for offline VQF and `scipy==1.10.1` for servo spline fitting. CSV loading, quality scans, residual computation and numerical export run in a worker. **取消本次结果** discards pending results, then waits for the current computation to finish; an export that has already started may still create its new run directory. Closing the embedded tool hides it; Monitor waits for outstanding work on application shutdown.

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

## Derived functions

Open **Derived…**, choose a function in the **Offline** row, then click **Insert function**.
For servo curves, choose the measured angle from the variable list first.
For VQF, choose 6D or 9D and check the axis references. The editor prefers
`SensorTask.output` and keeps the chosen names in the expression across refreshes.

| Expression | Output |
|---|---|
| `servo_angle([PwmServoTask.output.left_deg])` | Fitted angle in degrees |
| `servo_velocity([PwmServoTask.output.left_deg])` | Angular velocity in deg/s |
| `servo_acceleration([PwmServoTask.output.left_deg])` | Angular acceleration in deg/s² |
| `vqf_roll([gx],[gy],[gz],[ax],[ay],[az])` | Roll in degrees. Use `vqf_pitch` or `vqf_yaw` for the other axes |
| `vqf_yaw([gx],[gy],[gz],[ax],[ay],[az],[mx],[my],[mz])` | Heading from the 9D quaternion |
| `vqf_qw`, `vqf_qx`, `vqf_qy`, `vqf_qz` | Selected 6D or 9D quaternion components |
| `vqf_bias_x`, `vqf_bias_y`, `vqf_bias_z`, `vqf_rest` | Gyro bias in rad/s or rest flag |

Substitute the actual channel names for the short axis names. Inputs must be
distinct raw measurements on one clock. Display shifts and scaling are ignored
on input. Output curves can be transformed, nested in other expressions or
compared with onboard estimates, e.g. `unwrap([heading])` after creating a
curve called `heading`.

- Servo accepts three optional numbers after the angle. For example,
  `servo_angle([angle],60,12,100)` selects a 60 ms support gap, 12 ms smoothing
  and 100 Hz output. Supply measured angles with deg or rad units.
- VQF accepts gyro XYZ in dps or rad/s, acceleration XYZ in g or m/s² and
  optional magnetic XYZ in µT, mT or T. Untagged captures without units need
  sensor metadata before VQF can determine physical units.
- Two optional trailing numbers set the match tolerance (ms) and minimum block
  size (samples). Defaults are 2 ms and 32 points for 6D. For 9D the tolerance
  applies to the nearest magnetic sample and defaults to 10 ms for 50 Hz
  magnetometers. The IMU axes retain their 2 ms bound in 9D. A magnetic sample
  may be reused. Unmatched samples split the solution into independent blocks.
- Each clock session is matched separately. Each continuous block uses its
  median sample interval. Gaps and clock resets restart the estimator. Large
  jitter within a block may affect accuracy. Six-axis yaw lacks an absolute
  reference. Magnetic disturbances can affect nine-axis heading.

Both algorithms use future measurements. The first visible evaluation captures
the input and computes in the background. Panning and zooming reuse the full
solution. **Snapshot → Refresh offline curves** explicitly updates live results.
**Snapshot → Export** writes all outputs of the chosen calculation with plot
timestamps in ms, session and block identifiers. Regular raw CSV export stays
unchanged. A new source or a cleared buffer invalidates pending results.

### Time and session semantics

Monitor's internal milliseconds are converted to seconds. Aligned channels share one recording origin, recorded in metadata. If a v4 channel has unmapped clock sessions, its entire time axis uses native seconds and is labeled `native:<clock domain>`. It cannot be combined with an aligned or unrelated-domain channel. No per-channel zeroing is applied. Session changes split quality adjacency, trigger association, reference matching and temporal analysis. Unknown or misaligned clocks must be corrected before cross-source interpretation.

## Fitted-servo driven dynamics rollout

The **动力学递推** page chains the latest exp003 16D discrete next-step dynamics model to two offline measured-angle fits. Choose a model package (`model.npz`, `normalizer.json`, `model_config.json`), left and right measured servo angle channels, a start time/duration and initial state. The current sibling `NeuroFlap_Modeling/assets/models/dynamics_discrete/exp003_next_2s_quality/*/seed11` is prefilled when present; browse to any of the ten fixed-seed exp003 model packages to compare seeds. Model weights load as numeric arrays only (`allow_pickle=False`); model manifest hashes are verified when available. Unsupported architectures, time semantics, malformed weights and nonfinite model outputs are rejected.

Derived, fit diagnostics and dynamics share recent fits for identical channels, samples, clock, units and settings. Dynamics uses the settings from 舵角拟合质量. Inputs are spline angle and analytic spline rate in radians/rad/s. The model consumes `[servo angles(2), servo rates(2), attitude rotation6d(6), body-frame velocity(3), body-frame angular rate(3)]`; predicts body-specific-force XYZ and body-angular-acceleration XYZ at the interval right endpoint; and holds that prediction over the preceding 10 ms. The 16D GRU advances from quaternion, body angular velocity, world linear velocity, and world position using RK4 with sixteen 0.625 ms substeps per 10 ms. It then consumes the predicted next body state and next measured servo input for the next GRU step. This matches the released exp003 `next` output timing and input ordering.

Initial state controls are XYZ roll/pitch/yaw in degrees, body-frame velocity in m/s, body-frame angular rate in rad/s, and world-frame position in m. Quaternion integration uses a world-from-body quaternion and normalizes it at every RK4 substep. World Z points up and gravity is `[0,0,-9.80665] m/s²`. Body/world velocity, position, network specific force, angular acceleration, and world/body linear acceleration are available. `d(v_body)/dt` is also included and differs from physical body-frame acceleration by the rotating-frame term `-omega × v_body`; the two quantities must not be confused. Attitude Euler angles are display values only and can wrap at ±180°.

GRU history matters: a user-supplied initial body state alone does not specify its 50 prior input frames. Until a measured state-history input is added, the page initializes hidden state by repeating the complete initial 16D input for 50 frames. This is explicitly marked **approximate**; initial/transient rollout behavior may differ from a physically warmed-up GRU. The page stops at the common left/right spline support boundary, never restarts across a gap and never extrapolates the servo fit. A requested longer duration is capped at that boundary.

The three plotted state axes remain directly overlaid (network output blue; selected main-page curves yellow), rather than reducing the comparison to error metrics. **添加主页面曲线对比** uses a frozen snapshot of the main page's displayed curve values, including its phase/scale/offset transforms and derived expressions. The network input always remains the untransformed raw fitted servo curve. Select a field component and main curve; optional multiplier/offset convert display units. The Analysis source and curve snapshot share aligned recording seconds. Main-curve/source clock domain must match; unaligned native clock-domain curves are excluded. Session counters can differ across individual sources, so servo overlap is determined by aligned time, domain and each channel's independently segmented spline support.

Export includes `dynamics.csv`, `dynamics.npz` (quaternions, state, network outputs, all derived quantities and source curve snapshots), `dynamics.json` (initial conditions, model identity/hashes, warmup policy, both servo fits, units, comparison bindings and limitations) and `dynamics_<field>_<axis>.png` for the currently shown plots. Model files are referenced by absolute path and hashes in the run; they are not copied or modified. Each export gets a new analysis directory.

This is an open-loop rollout driven by measured actuator angle, not a command-to-servo prediction and not a closed-loop simulation. Errors accumulate without correction from measured body state; initial hidden-state approximation, model error and fitted derivatives can affect long rollouts. Compare waveforms over the selected dataset range before interpreting long-horizon differences.

## Offline measured servo angle fitting

Open **舵角拟合质量**, select the measured angle (automatically preferring `PwmServoTask.output.left_deg`), and click **检查拟合**. Select the right measured channel and rerun to inspect the other servo. This uses the main window's recording or a static snapshot of its live buffer, just like the other Analysis pages. Original measurements and source files are never modified. Only the latest selected servo result is retained in the window; export before running another channel if you want to keep both runs.

Three plot tabs show **舵角 / 角速度 / 角加速度** in deg, deg/s and deg/s². The angle plot overlays original measurements (gray), rejected finite readings (red), the fitted spline (blue), and repaired support (yellow). Separate fitted blocks are drawn separately. A uniform 100 Hz grid is used for display and export, not for fitting. Matching timestamps on that grid are tagged as accepted measurements; other samples distinguish ordinary interpolation from repaired support. All plotted blue values remain fitted estimates, including those at original timestamps.

The fitter is a self-contained copy of the reviewed modeling preprocessing recipe:

- Source: `NeuroFlap_Modeling/workbench/preprocessing/_core/steps/servo_trajectory.py`.
- Source SHA256: `5c9bafb7c7bda4210dd5f7a30a1d653d71b2aa15ec904ab6efd66ff8109f6d1c`.
- The ordinary support gap is set to **60 ms**, matching the active modeling preprocessing configuration; smoothing time is **12 ms**, knots are spaced **10 ms**, Huber threshold is **2°**, angle range is **±90°**, and at least **6 accepted points** are required for a block. The native recipe's exceptional short-outlier bridge remains limited to **65 ms**, at most two rejected readings, with cadence and two-sided support checks.
- Repeated timestamps agree within 0.001° or become conflicts. Range/nonfinite/conflict rejection, local return-spike detection and robust local trend review precede fitting. The fitted cubic B-spline uses a Huber data penalty and integrated jerk smoothing, with bounded angle coefficients. Derivatives are analytic spline derivatives.
- Sessions, invalid clocks and clock reversals split fitting runs. Larger unsupported measurement gaps split spline blocks. Small missing-data/outlier intervals may be reconstructed within supported blocks and remain marked; no values are extrapolated outside a block.
- Input units are inferred only from declared deg/rad units or the two known `PwmServoTask.output.*_deg` measurements. For unknown units, select deg or rad explicitly. The UI does not infer units from arbitrary waveform magnitudes.

**单位与拟合设置** is collapsed by default. It exposes input units, support gap, smoothing time and display/export rate. The independent Python API is `derived.servo.fit_servo_angle(channel, ...)`; no modeling-project installation or absolute source path is required at runtime.

**导出结果…** writes `servo_fit.csv` (time, session, run, block, angle, velocity, acceleration and sample kind), `servo_native.csv` (native measurements, duplicate/conflict/outlier flags and fitted derivatives), `servo_fit.json` (summary, complete recipe settings, support decisions and provenance), `servo_splines.npz` (numeric knots/coefficients plus `description_json`, loadable with `allow_pickle=False`), and three plot PNGs. The manifest records source identity, settings, code and output hashes. Each export creates a new run directory.

This is an offline fit of the same measured signal, using future samples. Its reported RMSE is agreement with retained measurements, not an independent accuracy or neural-model score. It does not use servo commands or predict a command response. Smoothing and block boundaries affect derivatives, especially angular acceleration.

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

The full suite and offline servo fitter require SciPy, included in requirements.txt. Tests cover malformed/duplicate/session timestamps, task anchors/ordering, clock-domain rejection, gap-safe reference alignment, numerical moments/PSD, paired dataset validation, asynchronous UI, and immutable exports.

## Live source identity

Live UDP base packets are accepted only from the IP and base port selected in the connection controls. Other senders cannot overwrite that endpoint or install task schemas. Auxiliary clock/diagnostic traffic uses its separately validated peer handler.

When reconnecting from a live source or beginning a new live schema sync, the previous dynamic task catalogue is removed until the new schema arrives. Curve expressions and saved display transforms remain in the workspace; their unavailable raw dependencies are marked invalid. An imported replay remains visible and labeled as replay until live activation succeeds. Task names are supplied by the connected device schema; Monitor does not populate Madgwick, RLS or CPG tasks by default.
