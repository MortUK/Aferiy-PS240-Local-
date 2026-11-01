# AFERIY PS240 (Local)

![AFERIY PS240 local battery control for Home Assistant](docs/images/aferiy-ps240-readme-hero-v2.png)

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://www.hacs.xyz/)
[![Version](https://img.shields.io/badge/version-v1.7.13-blue.svg)](CHANGELOG.md)
[![HACS validation](https://github.com/MortUK/Aferiy-PS240-Local-/actions/workflows/hacs.yml/badge.svg)](https://github.com/MortUK/Aferiy-PS240-Local-/actions/workflows/hacs.yml)
[![Hassfest validation](https://github.com/MortUK/Aferiy-PS240-Local-/actions/workflows/hassfest.yml/badge.svg)](https://github.com/MortUK/Aferiy-PS240-Local-/actions/workflows/hassfest.yml)

Local TCP monitoring and control for the AFERIY PS240 from Home Assistant. The integration keeps the existing `aecc_battery` domain so upgrades do not rename your entities or break dashboards and automations.

## What it does

- Monitors battery SOC, PV, charge/discharge power, connection health and per-battery status.
- Controls charge, discharge, idle and self-consumption modes locally.
- Plans SMART overnight charging from household demand, a timed Solcast forecast, reserve and safety buffer. It accounts for house use before crediting solar, and can top up more on low-solar days.
- Includes a dashboard card for the overnight plan, plus diagnostics for battery-bank topology and SMART outcomes.
- Supports additional solar sources configured in Home Assistant's Energy Dashboard.
- Provides a PV-surplus charging trigger (0–100 W), 200–1200 W charge-power setting (800 W default for new installs), and experimental Feed mode.

Local battery control does not require the AFERIY cloud. Solcast forecasts and other Home Assistant integrations are optional inputs to planning.

## Install

### HACS (recommended)

[![Add repository to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=MortUK&repository=Aferiy-PS240-Local-&category=Integration)

In HACS, install **AFERIY PS240 (Local)** from Integrations, then restart Home Assistant.

### Manual

Copy `custom_components/aecc_battery` into `config/custom_components/`, then restart Home Assistant.

## Set up

In **Settings → Devices & services**, add **AFERIY PS240 (Local)** and enter the battery's local IP address, TCP port and a name. Use a static IP or DHCP reservation.

For a multi-unit AFERIY/AEC Cloud bank, add only the master unit. It reports the connected batteries; the integration creates generic `Battery N SOC` sensors and identity-stable diagnostics for each unit. Reload the integration after adding, removing or replacing a battery.

## SMART overnight charging

Choose **On** to use the recommended target, **Manual** for your chosen SOC, or **Off** to disable automatic overnight charging. Configure the off-peak start/end and the **Overnight Buffer** in the integration options. The buffer defaults to 3%; automatic safeguards can add headroom when history or the forecast warrants it.

The planner uses recent occupied-day demand, household use by time of day, Solcast's timed forecast when available, and battery reserve. Solar first serves the house; only forecast surplus is considered available to refill the battery. The plan also covers the morning bridge to useful solar and expected demand after sunset. It adjusts solar headroom using the timing of demand and generation rather than assuming the day's surplus arrives all at once.

For accurate demand estimates when using another inverter, add that inverter's live power and energy sensors under **Settings → Dashboards → Energy → Solar Panels**. To plan as if there is no solar (for example, covered panels), set **Solar Availability** to **Solar Unavailable**.

## Overnight Plan card

The bundled **AFERIY Overnight Plan** card shows the target, demand/solar balance, useful-solar time, buffer, forecast confidence and recent SMART results. Add `/aecc_battery_static/aferiy-overnight-plan-card.js` as a JavaScript module resource, then select the card in the dashboard editor. See [dashboard card setup](docs/dashboard-card.md).

## Docs and support

- [Entities and controls](docs/entities.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Changelog](CHANGELOG.md)
- [Report an issue](https://github.com/MortUK/Aferiy-PS240-Local-/issues)

Feed mode is experimental; its base-feed target is not a guaranteed output. The integration also does not currently provide a reliable way to bypass PS240 solar clipping/export limits. See the docs before enabling advanced controls.

Based on the MIT-licensed [`StekkerDeal/aecc-battery-local`](https://github.com/StekkerDeal/aecc-battery-local) project, itself forked from [`slaapyhoofd/Lunergy-Local-TCP`](https://github.com/slaapyhoofd/Lunergy-Local-TCP). Licensed under MIT; see [LICENSE](LICENSE).
