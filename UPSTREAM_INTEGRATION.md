# Upstream Integration and Synchronization Ledger

This document tracks the synchronization state between this fork (`custom`) and the upstream repository (`https://github.com/zendure/zendure-ha.git`, branches `upstream/master` and `upstream/main`).

Per `AGENTS.md`, **every future upstream synchronization or audit must read this document first** to identify the last audited commit SHAs/tags, avoid re-evaluating already-checked functionality or excluded v2 architectural rewrites, and **update this document automatically** when new upstream commits are audited or ported.

---

## 1. Audited Upstream Baseline Ledger

| Audit Date | Upstream Branch | Audited Up To SHA | Upstream Version / PR | Git Tag | Fork Commit(s) |
|---|---|---|---|---|---|
| 2026-10-16 | `upstream/master` | `8d59bac4` | `1.4.4+` (PR #1701) | `sync/upstream-2026-10-16` | `6dab7564` |
| 2026-11-15 | `upstream/master` | `e67b04e4` | `1.4.6` (PR #1760) | `sync/upstream-2026-11-15` | `facb562e` |
| 2026-12-18 | `upstream/master` | `0b7b848f` | `1.4.6+` (PR #1879) | `sync/upstream-2026-12-18` | `85732aa0`..`81f9a96e` |
| 2026-12-18 | `upstream/main` | `40d7845f` | `2.0.0-pre7+` (PR #1880) | `sync/upstream-v2-2026-12-18` | `85732aa0`..`81f9a96e` |

---

## 2. Architectural Divergence: `custom` vs Upstream `2.0-beta` (`upstream/main`)

Upstream `2.0-beta` (`upstream/main`, starting at `6960d7a8` and synced from `ZenMaster`) is a full rewrite around `ConfigSubentry` records and a simplified pro-rata / LP regulator. This fork (`custom`) intentionally retains the 1.x config entry and entity model while layering a comprehensive primary-aware routing pipeline, energy-based transition gates, fuse group protections, and custom energy accounting on top.

| Area / Responsibility | `custom` Branch (Fork Architecture) | Upstream `2.0-beta` (`upstream/main`) | Sync Policy |
|---|---|---|---|
| **Coordinator & Routing** | `custom_components/zendure_ha/manager.py` (`ZendureManager`, snapshot facts, primary/secondary priority, `TRANSFER` mode, 200 Ws transition gates, covered-secondary output stop, P1 spike filter) | `coordinator.py` + `distribution.py` (`Distribution`, pro-rata / headroom distribution, no primary device or transfer mode) | **Never overwrite `manager.py`** with `distribution.py`. Port only isolated sensor/P1 helper improvements. |
| **Circuit / Fuse Limits** | `custom_components/zendure_ha/fusegroup.py` (`FuseGroup` shared circuit limits from 600 W to 5000 W) | Removed completely (`Fuse groups are gone`) in favor of whole-house phase guard | **Retain `fusegroup.py`** and per-device `fuseGroup` select options. |
| **Device & Transport Layer** | `custom_components/zendure_ha/device.py` (`ZendureDevice`, `ZendureLegacy`, `ZendureZenSdk`, `ZendureZenSDKWithLocalMQTT`, `ZendureBattery`) + `devices/*.py` | `device.py` (`DistributionDevice`) + `zendure/device.py`, `zendure/solarflow.py`, `zendure/battery.py` | Port hardware fixes, battery pack detection, and transport safety fixes surgically into `device.py` and `devices/*.py`. |
| **Cloud API & Discovery** | `custom_components/zendure_ha/api.py` (`/api/ha/deviceList` `productModel` mapping in `Api.createdevice`, cloud/local MQTT client management) | `zendure/driver.py` (`PRODUCTS` table, mDNS/BLE/broker newcomer discovery, built-in `ZendureBroker`) | Port new `productModel` entries into `Api.createdevice` and `devices/*.py`; exclude broker-only aliases and built-in broker. |
| **Custom Sensors & State** | Extended `SocLimitState` (`RESERVE`, `RESERVE_RECOVERY`, `SAFETY_MARGIN`, `NEARLY_FULL`), `aggr_net_grid_charge`, `available_kwh`, `total_available_kwh`, `global_soc`, `managed_device_count`, `lastHttpReport`, `lastMqttReport` (see `CUSTOM_SENSORS.md`) | Basic `soc_limit` (0/1/2), `kwh`, `rte`, `next_calibration` | **Preserve all custom entities, translation keys, and device-owned state**. |

---

## 3. Checked Functionality Ledger

### A. Ported from Upstream into `custom`

#### Sync 2026-12-18 (`upstream/main` `2.0.0-pre1`..`2.0.0-pre7` up to `40d7845f` & `upstream/master` up to `0b7b848f`)

| Upstream Commit / PR | Upstream Change Summary | Fork Commit | Target Files in `custom` |
|---|---|---|---|
| `efd9623f`, `1763e487` (#1855 / #1752) | Wait for `packType` before creating `"B"`-serial battery packs on `SolarFlow4000` / `SolarFlow3000` so delta MQTT reports after reload do not misclassify an 8.0 kWh `I8000` as a 0.96 kWh `AB1000S`. | `85732aa0` | `device.py`, `test_device.py` |
| `59845688`, `a3378888`, `6960d7a8` (#1820, #1827) | Add `SolarFlow 3000 Mix AC+` (`-3000 W / 3000 W`), `SolarFlow 3600 Max`, `SolarFlow 3680 Mix AC+`, `SolarFlow 3680 Mix Pro`, `SolarFlow 4000 Mix AC+`, and `SolarFlow 4000 Mix Pro` (`-3600 W / 3600 W`). | `f7aeb773` | `devices/solarflow4000.py`, `api.py`, `README.md`, `test_device.py` |
| `77fec72d` (#1822) | Resolve P1 watt multiplier (`W` vs `kW`) dynamically from each incoming state's `unit_of_measurement` so a `kW` P1 sensor whose integration loads after `zendure_ha` scales by `1000` instead of remaining stuck at `1`. | `d707f747` | `manager.py`, `test_manager.py` |
| `2fa0d71c` (#1868 / #1836) | Track `async_track_entity_registry_updated_event` for configured `CONF_P1METER` and `CONF_TOTAL_SOLAR` sensors so renaming an entity in Home Assistant updates `config_entry.data` and rebinds tracking automatically. | `2c15d643` | `manager.py`, `test_manager.py` |
| `d3e98553` (#1835) | Preserve entities belonging to other integrations (`other.platform != DOMAIN`) when a migration target `entity_id` collides in `Migration.async_migrate`. | `502553cb` | `migration.py`, `test_migration.py` |
| `04e73cc7` (#1805) | Mask WiFi credentials (`password`, `psw`, `pwd`, `passwd`, `wifiPsw`) and `token` in `bleCommand` log messages while sending unmasked bytes over BLE GATT. | `81f9a96e` | `device.py`, `test_device.py` |

#### Sync 2026-11-15 (`upstream/master` up to `e67b04e4`)

| Upstream Commit / PR | Upstream Change Summary | Fork Commit | Target Files in `custom` |
|---|---|---|---|
| `37f7c0ca` (#1765), `89b9edbc` (#1766) | Only classify `"B"`-serial packs with `packType == 70` as `I8000` (8.0 kWh) when parent is `SolarFlow4000`; classify as `AB1000S` (0.96 kWh) on `SF800` and other parents. | `facb562e` | `device.py`, `test_device.py` |
| `4a45305e` (#1764) | Initialize `_attr_native_value` before `super().__init__()` in `ZendureRestoreNumber` so restored `manual_power` is not overwritten on startup. | `facb562e` | `number.py`, `test_number.py` |
| `683b2394` (#1739) | Add `group600_1200` and `group600_2400` fuse group options. | `facb562e` | `device.py`, `manager.py`, `translations/*.json`, `test_manager.py` |
| `e67b04e4` (#1760) | Categorize unmapped raw device properties as `EntityCategory.DIAGNOSTIC` with dedicated MDI icons and guard `check_entities` against `ValueError` on duplicate registry IDs. | `facb562e` | `entity.py`, `sensor.py`, `binary_sensor.py`, `translations/*.json`, `test_device.py` |
| `99e181b7` (#1759) | Add `SF800 Pro2` to supported devices in `README.md`. | `facb562e` | `README.md` |

#### Sync 2026-10-16 (`upstream/master` up to `8d59bac4`)

| Upstream Commit / PR | Upstream Change Summary | Fork Commit | Target Files in `custom` |
|---|---|---|---|
| `84bfe2c6` (#1529), `94db9b70` (#1556), `46fc9ad6`, `55c1c1d0` (#1527), `926894f4` (#1552), `6eb2a266` | `SolarFlow 4000 AC+` model & `I8000` battery detection, `group4000`/`group5000` fuse groups, standalone `ACE 1500` `hubMode` select with flash rate-limiting, `Hub1200`/`Hub2000` 0 W charge limits, manager `global_soc` sensor, `ZendureNumber` clamping, ZenSDK kickstart sign fix, typed `ApiError` config flow diagnostics, Polish translations, and `paho-mqtt>=2.1.0`. | `6dab7564` | `api.py`, `config_flow.py`, `device.py`, `devices/*`, `manager.py`, `number.py`, `translations/*.json`, `requirements*.txt` |

---

### B. Already Covered or Superior in `custom` (No Port Needed)

The following `2.0-beta` (`upstream/main`) and `1.4.x` (`upstream/master`) changes have been audited and verified as already implemented or superseded by stronger mechanisms in `custom`:

| Upstream Commit / PR | Upstream Feature / Fix | How `custom` Already Handles It |
|---|---|---|
| `05421738` (#1816) | Trigger immediate distribution run when `manual_power` or `mode` changes instead of waiting for next P1 tick. | Already implemented in `custom` (`a4249481`): `update_manual_power`, `update_operation`, `update_primary_device`, `update_transfer_target`, and `update_transfer_target_soc` in `manager.py` call `await self._force_routing_update()`. |
| `c21ea19b` (#1804) | Exclude battery heater draw (`heatState`) from charged energy (`aggrCharge`) kWh counter. | Already implemented in `custom` (`47d4b706`): `device.py` passes `0 if self.heatState.is_on else value` to `self.aggrCharge.aggregate(...)` and orders `heatState` updates in `mqttProperties` so pre-heating power never leaks across heating intervals. |
| `c21ea19b` (#1804) | Empty report payload is not treated as a sign of life (`_msg_update`). | Already implemented in `custom`: `ZendureDevice._report_has_device_data()` requires non-empty `properties` or `packData` before advancing `self.lastseen`, `lastHttpReport`, or `lastMqttReport`. |
| `fbb9ba87` (#1869) | Skip P1 reading when grid total state is `"unavailable"`, `"unknown"`, or non-numeric. | Already implemented in `custom`: `_p1_value_from_event()` and `_force_routing_update()` in `manager.py` return `None` on missing or non-numeric state, leaving current device targets untouched. |
| `e2b73d49` (#1875), `3e7862c2`, `a399d23d` (#1863) | Wait up to 5 s (`POWER_MAX_TIME`) for measured power to match setpoint before sending next command; poll `properties/read` every 1 s after broker command. | Handled more accurately by `custom`'s routing pipeline (`MANAGER_RULES.md`): `custom` accounts for in-flight charge/discharge and PV pass-through, fast-tracks charge-lag (`P1_CHARGE_LAG_FAST_DEVIATION`) and battery-backed export trims (`P1_EXPORT_TRIM_FAST_DEVIATION`), and protects physical AC mode flips with 200 Ws energy transition gates without freezing P1 responsiveness for 5 s. |
| `6a7ee68e` (#1866) | Add `SMART_PASSTHROUGH` mode (smart discharging where every device delivers at least its own solar). | Covered in `custom` by primary-aware `MATCHING` / `MATCHING_DISCHARGE` (which prioritize primary and secondary PV/bypass pass-through before any battery discharge) and `MATCHING_CHARGE` (which clamps home output to `PRODUCED_ONLY` so no battery power is discharged while solar passes through). |
| `78cd76ee` (#1874) | Query 30 days of recorder daily `max` statistics on startup to populate `next_calibration`. | Handled more efficiently in `custom`: `self.nextCalibration` is a `ZendureRestoreSensor` in `device.py` that persists its timestamp across Home Assistant restarts without querying 30 days of recorder history per device on boot, and updates on both `electricLevel == 100` and `socStatus == 0`. |
| `8f183c0f` (#1876) | Do not pre-create a static `pack_state` sensor per battery pack; only create it dynamically as a diagnostic sensor if reported. | Already the behavior in `custom`: `ZendureBattery` does not pre-create `packState`; `EntityDevice.entityUpdate` only creates it dynamically if a pack reports it. |
| `6880b16f` (#1665) | Charge holdoff debounce in 1.x `manager.py`. | Superseded in `custom` by the per-device 200 Ws / 10 s output -> input and 2 s input -> output energy transition gates (`67c10d15`, `4b208ec4`). |
| `fb3ec2d6` (#1738) | Simplified `soc_limit` translation labels in 1.x. | Intentionally superseded in `custom` by extended `SocLimitState` values (`Normal`, `Full`, `Nearly full`, `Empty`, `Safety margin`, `Reserve`, `Reserve recovery`). |

---

### C. Intentionally Excluded Upstream / V2 Changes

The following changes in `upstream/main` (`2.0-beta`) and `upstream/master` are **intentionally excluded** and must not be re-proposed in future syncs unless explicitly requested by the user:

| Upstream Commit / PR | Excluded Change | Reason for Exclusion |
|---|---|---|
| `6960d7a8`, `46a9e216`, `15e5e785`, `4af3def0` | V2 architecture rewrite (`ConfigSubentry` per device, `coordinator.py`, `distribution.py`, `zendure/driver.py`, `zendure/solarflow.py`, `V2-OVERVIEW.md`). | Replaces `ZendureManager`, removes `FuseGroup`, breaks existing entity IDs, and drops primary-aware routing, `TRANSFER` mode, transition gates, and custom sensors. |
| `6960d7a8` | Removal of `FuseGroup` (`fusegroup.py`). | `custom` relies on `FuseGroup` capacities (`group600_1200` through `group5000`) for safe per-circuit charge and discharge allocation. |
| `6960d7a8`, `a26eb897`, `ae8a57fd`, `c03ff1cb`, `79250a64`, `0188141c` | Built-in MQTT broker (`zendure/broker.py`), cloud-to-local MQTT bridge, BLE WiFi provisioning panel sequence, and `Mqtt.SetConfig` auto-repointing. | `custom` uses explicit connection modes (`CLOUD`, `LOCAL`, `ZENSDK`, `ZENSDK_WITH_LOCAL_MQTT`) and external MQTT brokers without auto-rebooting devices via `Mqtt.SetConfig`. |
| `6960d7a8`, `59845688`, `b44d1dd6` (#1817) | Standalone Zendure CT clamp / smart meter device class (`zendure/smartmeter.py`: `smartMeter3CT`, `smartMeter1CT-S`, `smartMeterP1`, `smartPlug`). | Depends on V2 subentry discovery and broker architecture; `custom` reads the household P1 sensor directly via `CONF_P1METER`. |
| `75e4943f`, `11ffa65c`, `48508987`, `34042ace`, `e12a95b0`, `9f3bb732` (#1865) | V2 P1 device auto-profiler (scanning all entities of a P1 device by `unique_id` fragments, 3-phase regression button `detect_phase`). | `custom` uses an explicit `EntitySelector(domain="sensor", device_class="power")` for `CONF_P1METER` (`f8b1761c`) and single-setpoint primary-aware routing. |
| `6960d7a8` | `"solarflowpro"` MQTT broker product alias for `Hyper 2000`. | Only used by V2's raw MQTT broker auto-discovery; `custom` instantiates devices from Cloud API `productModel` (`"Hyper 2000"` / `"Hyper2000_3.0"`), and using `"solarFlowPro"` as `productModel` would corrupt `entity_prefix`. |
| `1978bc1a` (#1864), `cb05da28`, `df90deda` | Steering `Hyper 2000` via `hemsEP` behind `hemsState=1` and calling `power_off()` on all devices during integration unload. | `hemsEP` requires HEMS firmware and locks out Zendure app modes; `custom` is focused on `ZendureZenSdk` / `ZendureZenSDKWithLocalMQTT` SolarFlow devices. |
| `11886942`, `9db2a80e` (#1867) | Automatic attachment of `ACE 1500` to `Hub 1200`/`2000` via `bindSn` as the Hub's negative charge profile. | `custom` already implements explicit `ACE 1500` `hubMode` (`paired` vs `standalone`) with 50 W quantization and 30 s flash-wear throttling (`6dab7564`). |
| `8f183c0f` (#1876) | Disable `hemsState` binary sensor by default. | In `custom`, `hemsState` is actively updated on `properties/energy` (`device.py`) and consumed by `setStatus()` and `manager.py`. |
| `161da1e3` (#1750), `2e1d895d` (#1757), `8e08a474` (#1758), `f9abae62` (#1776), `4daeb383` (#1856) | Migrating test harness to `pytest-homeassistant 2026.11` and bumping `ruff` to `0.17.7`. | Keep `custom`'s working local `.venv` test pins (`pytest-homeassistant-custom-component==0.13.370`, `ruff==0.16.10`) until the local Python/HA test environment is upgraded. |
| `86ed4043` (#1877), `cd8d990d` (#1879), `83f853ac` (#1878), `7b6db6df` (#1880) | README Buy Me a Coffee button image URL/width tweaks. | Cosmetic upstream README changes not needed in fork. |

---

## 4. Procedure for the Next Upstream Sync

When asked to check or synchronize with upstream in the future:

1. **Read this file (`UPSTREAM_INTEGRATION.md`) first** to note the latest tags in Section 1 (`sync/upstream-2026-12-18` and `sync/upstream-v2-2026-12-18`) and review Sections 2 and 3 so already-checked or excluded items are not re-evaluated.
2. **Fetch upstream and inspect only new commits since the last tags**:
   ```bash
   git fetch upstream --tags
   git log --oneline sync/upstream-2026-12-18..upstream/master
   git log --oneline sync/upstream-v2-2026-12-18..upstream/main
   ```
3. **Evaluate and present candidate changes**:
   - Filter out V2-only architectural changes (Section 2 & Section 3C) and functionality already covered in `custom` (Section 3B).
   - Present a concise summary of any new candidate bug fixes, hardware models, or improvements to the user, allowing the user to exclude specific items before integrating.
4. **Port approved changes and test**:
   - Port approved improvements surgically into `custom`'s architecture (`device.py`, `devices/*.py`, `api.py`, `manager.py`, `migration.py`, etc.).
   - Add focused unit/regression tests and run `scripts/test` and `scripts/check` outside the sandbox.
5. **Update this document and tag**:
   - Add a new row to Section 1 of `UPSTREAM_INTEGRATION.md` and record newly ported, covered, or excluded commits in Section 3.
   - Update the baseline ledger in `AGENTS.md`.
   - Place new git tags on the audited upstream heads:
     ```bash
     git tag sync/upstream-YYYY-MM-DD <upstream-master-sha>
     git tag sync/upstream-v2-YYYY-MM-DD <upstream-main-sha>
     ```
