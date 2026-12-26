# Changelog

## 1.7.17

- Prevent an optional DeviceManagement probe connection timeout from raising
  `UnboundLocalError` during setup. The failed probe is logged and ignored so
  setup can continue and the normal TCP reconnect path can run.

## 1.7.16

- Keep the Home Occupancy setup checkbox informational. Away detection now
  depends on complete person-tracker coverage and recent tracker reports, not
  on whether the installer reminder was checked.

## 1.7.15

- Require the Home Occupancy confirmation and a fresh report (within 48 hours)
  from every person's source tracker before using away detection. If setup is
  incomplete or presence is stale, assume the home is occupied and skip
  away-day learning.

## 1.7.14

- Require every configured Home Assistant `person` to have a live device
  tracker (plus a valid `zone.home` state and historical person coverage)
  before trusting empty-house detection; otherwise default safely to occupied
  demand assumptions and expose coverage diagnostics.
- Re-send the updated `Charge` SOC target when SMART rolling re-checks raise
  the locked overnight target, preserve pending Self-Gen restoration across
  off-peak window rollover if the end-of-window poll was missed, and skip
  overcharge penalties on deliberate cheap-rate top-up days.
- Align SMART sensor local-day/peak-window boundaries with Home Assistant's
  configured timezone, propagate recent morning demand uplift onto
  pre-useful-solar deficits, fix `0`-value register readback verification, and
  close the shared TCP socket on `DeviceManagement` probe timeouts/errors.

## 1.7.13

- Make low-solar overnight top-up headroom time-aware: battery use before a
  later solar surplus now creates room, instead of reserving space for all
  surplus as though it arrived at once.
- Compare the solar forecast with full-day household demand, prioritise the
  latest seven occupied demand days, and retain older days as light fallback.
- Persist compact solar forecast-versus-actual results and apply only a small
  adaptive charge margin after repeated, uncurtailed forecast misses.
- Tighten AFERIY SOC glitch filtering, apply the same cleaner to average SOC,
  and cancel entry-owned overnight work cleanly when unloading the integration.
- Include SMART solar-accuracy history in diagnostics and improve control-state
  consistency after unsuccessful SOC-limit writes.

## 1.7.12

- Added a 1% SOC start margin to SMART overnight charging so the battery bank
  can drift just below its locked target before automatic charging begins,
  while retaining the existing stable-reading confirmation and minimum-SOC
  safeguard.
- Reuse a healthy shared TCP connection during client initialization and
  apply capped exponential backoff after connection failures. Failed SET
  commands are not automatically retried because the device may already have
  received them.

## 1.7.11

- Let a confirmed early useful-solar handover gradually reduce forecast
  headroom, while retaining the configured reserve plus safety-buffer floor.

## 1.7.10

- Added a compact, persisted SMART overnight outcome journal retaining the
  latest 60 completed cycles without continuous debug logging.
- Compare each locked recommendation with off-peak-end SOC and the SOC when
  live PV remains above whole-house demand for one minute, distinguishing a
  missed charge target, late useful solar and morning demand/capacity error.
- Show the latest morning result on the bundled Overnight Plan card and include
  the rolling outcome history in downloadable diagnostics.
- Refreshed the README hero graphic with a clearer AFERIY PS240 local-control
  banner.

## 1.7.9

- Corrected SMART overnight planning so solar-capable mornings bridge the full
  cumulative battery shortfall until sustained useful solar, rather than
  stopping when early PV merely begins supporting part of the house load.
- Converted learned morning SOC under-runs into separate target headroom, so
  forecast error cannot consume the user-configured handover safety buffer.
- Expanded the PV Surplus Charge Trigger range from `0-50 W` to `0-100 W` to
  match the current AEC Cloud app while retaining `50 W` as the default.
- Removed the redundant runtime Off-Peak Tariff selector. SMART charging now
  relies on the Off-Peak Start and Off-Peak End time entities, while existing
  effective times and integration-option presets remain compatible.
- Added read-only, identity-stable per-unit raw-status and discharge-power
  diagnostics, plus battery-bank topology history that records unit-order,
  identity-set and DeviceManagement role changes for future fault analysis.
- Added a five-minute sustained discharge-imbalance detector for high-SOC units
  that remain idle while another unit supplies meaningful power, providing a
  dependable Home Assistant notification trigger without transient alerts.
- Reduced recorder growth from the new diagnostics by keeping rapidly changing
  SOC and power off raw-status attributes and retaining stable snapshots for
  continuing suspect-frame and discharge-imbalance incidents.

## 1.7.8

- Preserved the last confirmed complete battery topology when a local poll
  temporarily omits one unit, instead of shrinking the bank and removing its
  Home Assistant entity after only a few polls.
- Restored known Battery SOC entities during setup from DeviceManagement and
  the entity registry, so restarting Home Assistant during a reporting gap
  does not silently rebuild a three-battery installation as two batteries.
- Added diagnostics for incomplete topology, missing-unit count, first-missing
  time, recovery time and outage duration without exposing battery serials.
- Prevented SMART overnight charging from starting a new automatic charge while
  local battery topology is incomplete. Existing locked BMS targets remain
  active and normal end-of-window restoration is retained.
- Expanded regression coverage for temporary omissions, recovery, restart
  handling, entity preservation and the SMART charging interlock.

## 1.7.7

- Hardened multi-unit SOC handling against empty, partial and sudden `0%`
  `Storage_list` snapshots while keeping the last trustworthy readings visible.
- Added confirmed-topology tracking so obsolete higher-numbered Battery SOC
  entities are removed only after a smaller battery list remains stable across
  several successful polls.
- Made Self-Gen/Zero Export explicitly clear the experimental base-feed target
  so Feed mode cannot linger after normal operation is restored.
- Simplified power-flow snapshots to discover the active integration entities
  from Home Assistant instead of relying on installation-specific entity IDs.
- Defined the overnight buffer as protected SOC headroom at useful-solar
  handover, so learned morning demand and negative adaptive corrections cannot
  consume the configured margin above reserve.
- Extended the Charge Power slider down to `200 W` per unit while retaining
  `800 W` as the default for new installations.
- Reused the suspect-frame confirmation period for genuine battery removals and
  expanded public diagnostics with topology progress and acceptance outcomes.
- Removed retired entity implementations and other unused control code, aligned
  package metadata, and expanded regression coverage for topology and register
  safety.

## 1.7.6

- Fixed startup SOC filtering for FOSSiBOT/PS240-compatible units that can briefly
  report an online battery as `0%` while the app and LCD still show the real SOC.
  The integration now rejects that first bad zero instead of writing it into Home
  Assistant history.
- Refreshed Wi-Fi strength and safe device metadata every 30 minutes after a
  successful poll, rather than only at setup/reload.
- Moved Solcast detailed forecast file reads off the event loop and cached them
  for short intervals to reduce dashboard/update load.

## 1.7.5

- Added adaptive SMART Overnight Charging learning for recent heavy mornings,
  so heatwave/AC or other short-term morning demand changes can lift the
  pre-sunrise reserve without adding more dashboard sensors.
- Reduced recorder/status churn from repeated SMART status updates and duplicate
  local control writes.
- Backported the upstream stuck-unavailable recovery fix so a sensor can become
  available again as soon as the device reports a fresh valid value after a
  cleaner hold window expires.

## 1.7.4

- Fixed SMART Overnight Charging so the local charge command uses the locked
  recommended/manual overnight SOC target instead of the normal Charge Limit
  slider. This prevents overnight charging continuing to 100% when Charge Limit
  is set to 100%.
- Improved individual Battery N SOC resilience when the master still reports a
  battery slot but a poll omits that slot's SOC value; the sensor now holds the
  last known value instead of briefly becoming unavailable.
- Added regression tests for the overnight target handoff and individual
  battery SOC hold behaviour.

## 1.7.3

- Added cumulative Energy Dashboard solar reconciliation for additional
  inverters such as Hoymiles. Live power remains responsive while exact energy
  totals correct slower power polling in House Demand history.
- Replaced the separate SMART solar and house-demand scaling sliders with one
  Overnight Buffer slider from 0-20%, defaulting to 3%.
- Kept the existing automatic SMART safeguards on top of the user-set baseline,
  including weak history, incomplete timed data, low solar and close-call days.
- Reduced early-morning solar credit slightly so the pre-sunrise recommendation
  retains a little more battery above the configured minimum SOC.

## 1.7.2

- Added automatic support for additional solar inverters configured in the
  Home Assistant Energy Dashboard. Their live solar power is included in House
  Demand and SMART overnight history without double-counting AFERIY PV.
- Extended SMART History from 14 to 30 days, prioritising the latest 14 accepted occupied days while retaining older days as lighter holiday-resistant fallback history.
- Added visible 35-day Recorder-retention guidance and updated the local Home Assistant configuration to preserve the complete 30-day profile.
- Reduced SMART Recorder-history refresh frequency to hourly to offset the larger history window.
- Fixed SMART History completeness lagging by one day by including the latest complete rolling 24-hour history period.
- Updated the off-peak tariff presets with revised UK tariff windows and added EDF GoElectric 35, EDF E7 Fixed, OVO Simpler Energy E7, Octopus E7, and E.ON Next Pumped Fixed.

## 1.7.1

- Added a user-friendly Wi-Fi Signal sensor showing percentage, quality and raw dBm.
- Removed the unused SMART Overnight Accuracy and SMART Morning Accuracy sensors.
- Corrected SMART History completeness so known away or filtered days count as observed history without affecting the demand average.
- Added SMART Solar Forecast and SMART House Demand configuration sliders so users can gently tune the overnight calculation when local behaviour differs from the forecast/history.
- Added expected end-of-peak reserve and SMART tuning visibility to the bundled Overnight Plan card.
- Added rolling SMART overnight re-checks that can raise, but not lower, the locked target during off-peak when the live recommendation materially increases.
- Replaced the simplistic expected reserve calculation with a timed battery simulation that accounts for the battery reaching 100%, clipped solar surplus, and later evening demand.
- Documented the low-solar behaviour: use cheap-rate energy when useful, while leaving room for forecast solar.

## 1.7.0

- Added experimental Feed mode to Operating Mode using the locally discovered base grid-connected feed/discharge register `3026`.
- Added a passive Base Feed Power slider from `0-800 W`; moving the slider only stores the target until Operating Mode is set to Feed.
- Made Self-Gen/Zero Export clear the base feed value so Feed mode does not linger after returning to the normal safe mode.
- Documented that Feed mode is experimental and actual output may differ from the target, especially on systems with smart meter/CT feedback.

## 1.6.4

- Persisted SMART runtime settings across Home Assistant restarts and power cuts, including Overnight Charge mode, Battery Capacity, tariff preset, custom off-peak times, Manual SOC, and Solar Availability.
- Improved local TCP recovery by forcing a reconnect after empty or invalid poll responses while preserving last known good sensor data during short outages.
- Kept SMART configuration controls visible during temporary TCP failures so local settings do not appear to reset when the battery poll is unavailable.
- Improved SMART overnight planning for close-call and low-solar days by allowing cheap-rate top-up while leaving forecast solar headroom.
- Added extra transparency on the bundled Overnight Plan card for cheap-rate top-up decisions and forecast solar headroom.
- Reduced low-value diagnostic noise and recorder-heavy attributes to keep long-term history leaner.

## 1.6.3

- Added SMART Overnight Accuracy as a diagnostic sensor to review the last completed SMART overnight cycle against the configured minimum SOC plus planned buffer.
- Improved AC Charging Power cleanup so stale AC charge readings are suppressed when PV already explains the observed battery charging.
- Changed SMART history projections to exclude the current in-progress day from the 14-day demand profile.
- Improved the bundled Overnight Plan card so Overnight Status and Tariff update from the local integration entities instead of stale dashboard helpers.
- Rewrote the SMART Overnight Charging README section in plainer language and added an important Solcast setup note.
- Documented the PV Surplus Charge Trigger for unmanaged microinverters or other PV sources sharing the same smart meter.

## 1.6.2

- Added a bundled AFERIY Overnight Plan Lovelace card with card-picker registration and README setup instructions.
- Added PV Surplus Charge Trigger as a local `0-50 W` control for systems with unmanaged microinverters or other PV sources on the same electrical system.
- Improved Recommended Overnight SOC so whole-day demand versus solar shortfall is considered before using the morning-bridge-only target path.
- Removed the extra overnight discharge-efficiency uplift so SMART targets follow measured house demand, solar shortfall, reserve, and buffer more closely.
- Added Post-Sunset Need and whole-day net shortfall attributes to explain the battery reserve needed between useful solar ending and the next off-peak window.
- Added SMART History visibility for the 14-day household usage picture used by overnight recommendations.
- Locked the automatic overnight SMART target at the start of the active off-peak window so recalculations after midnight do not move the charging target mid-window.
- Rounded Battery Capacity preset labels to two decimal places and renamed Local Operating Mode to Operating Mode.
- Clarified the Overnight Plan card battery need and timing-check wording.
- Updated the README hero graphic and documented the local PV surplus trigger behaviour.

## 1.6.1

- Returned individual Battery N SOC identification to the master-reported local `Storage_list`.
- Battery Capacity no longer limits or removes individual Battery N SOC entities; it is only an advanced energy-estimate input.
- On startup or integration reload, stale Battery N SOC entities are removed when the master reports a changed battery list.
- Automatic Overnight Charging now reports an unconfirmed charge command as retrying rather than as a final failure.

## 1.6.0

- Added integration-owned Automatic Overnight Charging with Off, On, and Manual modes.
- Added local SMART configuration controls for tariff preset, custom off-peak start/end times, and manual overnight SOC.
- Starts automatic charging one minute after off-peak begins, monitors System Average Battery SOC throughout the window, and restores Self-Gen/Zero Export five minutes before off-peak ends.
- Added Overnight Status and integration-owned House Demand Energy and House Demand Daily sensors.
- Made Recommended Overnight SOC and the Battery Capacity preset available as standard configuration features.
- Replaced the Solar Unavailable switch with a Solar Availability dropdown offering Solar Available and Solar Unavailable.
- Removed redundant Battery SOC, Local Unit Battery SOC, Runtime Left, manual Battery Capacity, and old Solar Unavailable entities.
- Made individual Battery N SOC entities follow the installed module count selected through Battery Capacity and remove stale higher-numbered slots after restart.
- Documented that changing the installed battery module count may require a full Home Assistant restart to rebuild individual battery SOC entities.

## 1.5.6

- Made AC Charging Power prefer the system-total cloud/local summary field before falling back to the local unit field.
- Stabilised individual per-battery SOC sensors by holding the last valid reading through short bad-value bursts.
- Changed Energy Charged to use Total Charge Power and prevent negative source power from reducing the total-increasing counter.
- Renamed Operating Mode to Local Operating Mode and clarified that cloud/app-originated changes may not update the selector.
- Added diagnostic labelling for control time slot 2 and documented AEC Cloud app schedule/export findings from Proxyman captures.
- Documented the recommended local-first overnight charging approach using Home Assistant as the scheduler.

## 1.5.5

- Fixed Hassfest validation for zeroconf discovery by using the required lowercase manifest matcher.
- Made zeroconf service-name handling case-insensitive.

## 1.5.4

- Added Home Assistant zeroconf/mDNS discovery for local AECC/SXD devices.
- Added a Master Device selector during setup and reconfiguration while keeping manual IP entry available.
- De-duplicated discovered devices by IP/port and prefers serial-number labels when available.
- Clearly warns multi-unit users to add only the master/coordinator, not executor units.
- Optimised setup discovery with shorter scans, parallel mDNS fallback, and a short cache so settings load faster.

## 1.5.3

- Added dynamic per-battery SOC sensors based on the units reported by local TCP, avoiding unused fixed Array sensors.
- Kept System Average Battery SOC as the main multi-unit SOC source for estimates and overnight automation logic.
- Made House Demand available without enabling advanced energy estimate sensors.
- Hid the manual Battery Capacity number by default because the capacity preset is the preferred control.
- Removed unreliable per-battery PV/output sensors after local testing showed they do not provide useful per-unit values.
- Updated the Home Assistant device manufacturer display to Richard Owen to avoid implying manufacturer support.

## 1.5.2

- Changed the PS240 Self-Gen restore path to the tested schedule-3 pattern with AI smart discharge enabled and AI smart charge disabled.
- Improved smart overnight charging so strong solar days credit more of the early pre-useful-solar ramp, reducing overcharging on clear summer mornings.
- Added regression tests to protect the PS240 Self-Gen register pattern and diagnostics redaction.
- Updated the GitHub lint workflow to run the regression tests.

## 1.5.1

- Extended the smart overnight demand-history lookback from 7 to 14 days.
- Weighted recent house-demand history more strongly while keeping older valid days as smoothing data.
- Added a small same-weekday boost so matching weekday patterns have more influence.
- Exposed demand-history weighting details on the Recommended Overnight SOC sensor attributes.
- Resolved the Solar Unavailable switch entity ID from the entity registry instead of relying on a hardcoded dashboard-style name.

## 1.5.0

- Added Recommended Overnight SOC target breakdown attributes for dashboards.
- Added Solcast/data-history freshness checks and a safer stale-data minimum target.
- Added forecast confidence adjustments for uncertain or very low solar forecasts.
- Changed Pre-Sunrise Need to run until sustained forecast solar should cover house demand when timed Solcast data is available.
- Added a conservative pre-useful-solar guard so weak early forecast solar only gets partial credit before it affects the SOC target.
- Added a low-solar-day credit so forecast solar can reduce the battery-size-aware SOC target even if it never fully covers house load.
- Added a Solar Unavailable integration switch that treats forecast solar as 0 kWh and reports Batteries Only.
- Made the options helper checklist labels render directly in the form if Home Assistant translation caching falls back to raw keys.

## 1.4.22

- Simplified the installer helper checklist again to Solcast installed and Home Occupancy enabled.
- Removed Shelly Smart Meter from the checklist because AECC grid readings are used for control and estimates; Shelly comparison remains diagnostic only.

## 1.4.21

- Simplified the installer helper checklist to Solcast installed, Shelly Smart Meter installed, and Home Occupancy enabled.
- Removed Octopus Energy and Recorder from the options checklist to avoid implying they are integration requirements.
- Clarified that helper checkboxes are reminders, while the integration currently looks for known Solcast, Shelly, and `zone.home` entities rather than auto-discovering every installation.

## 1.4.20

- Clarified that Octopus Energy sensors are optional helpers for automations and diagnostics, not required by the core local battery integration.
- Renamed installer-facing dependency wording to external helper wording.

## 1.4.19

- Added off-peak tariff presets for Snug Octopus, Octopus Go, Octopus Intelligent Go, E.ON Next Drive, British Gas Electric Driver, and British Gas Economy 7.
- Changed the default off-peak preset to Octopus Intelligent Go, 23:30-05:30.
- Made named tariff presets store their listed hours automatically; custom mode keeps manual start and end times.
- Added installer-facing external dependency confirmation checkboxes for Solcast, whole-home grid metering, Recorder history, Octopus Energy sensors, and home occupancy.

## 1.4.18

- Improved the Recommended Overnight SOC calculation with a dynamic buffer that grows when demand history, timed solar forecast data, or pre-sunrise coverage is weaker.
- Split occupied-house and empty-house demand floors, using `zone.home` occupancy while keeping the previous away-mode attributes as compatibility aliases.
- Added specific Pre-Sunrise Need attributes for the period after cheap-rate charging ends and before useful solar starts.
- Added battery discharge and grid charge efficiency allowances so the target better reflects real usable energy.
- Added a plain-English recommendation reason attribute for dashboard cards.
- Added a warning-only target jump guard for unusually large target changes.

## 1.4.17

- Replaced the personal away-mode check with household occupancy from `zone.home`, so demand estimates work for any Home Assistant household rather than one named person.
- Skipped historic demand profile days where the home was empty for most of the forecast window.
- Removed the personal default brand profile alias and kept the public default on the generic AFERIY profile.
- Added Grid Meter Agreement and Charging Reason diagnostic sensors.
- Included the new diagnostic fields in power-flow snapshots.
- Always create the Firmware Version diagnostic sensor, even when the battery has not exposed a value yet.

## 1.4.16

- Added configurable off-peak tariff start and end times, defaulting to Octopus Go 23:30-05:30.
- Updated the recommended overnight SOC and morning shortfall calculations to use the configured off-peak window.
- Added a diagnostic schedule-3 self-consumption restore service for export/clipping testing without changing the stable Self mode.
- Cleaned up duplicate or unused dashboard entities while keeping internal raw values available for calculations.
- Renamed the main PS240 controls and estimates for a cleaner Home Assistant UI.

## 1.4.15

- Synced local PS240 control fixes from the live Home Assistant install.
- Updated estimated house demand to use AECC grid meter flow, including signed grid history.
- Restored extended-power compatibility for existing local entries.

## 1.4.14

- Added backwards-compatible power option constants for mixed local upgrades.
- Kept the PS240 self-consumption restore path aligned with the live local fix.

## 1.4.13

- Simplified the setup and reconfigure forms for the AFERIY PS240.
- Removed the extended 2400 W power option from the UI and normal control writes.
- Read register 3039 for diagnostics so PS240 output-limit behaviour can be investigated safely.

## 1.4.12

- Removed unsupported `domains` key from `hacs.json` for HACS validation.
- Re-ran validation after adding repository topics required by HACS.

## 1.4.11

- Sorted manifest keys for Hassfest validation.

## 1.4.10

- Declared the optional recorder integration relationship for Hassfest validation.

## 1.4.9

- Added connection health, last successful update, consecutive poll failure, and last command result sensors.
- Added options for polling interval and advanced energy estimate sensors.
- Disabled advanced estimate sensors by default for a cleaner public install.
- Added HACS, hassfest, and Python syntax GitHub Actions.
- Added issue templates, entity documentation, and troubleshooting notes.
- Added HACS/Home Assistant badges to the README.

## 1.4.8

- Initial AFERIY PS240 (Local) public package.
