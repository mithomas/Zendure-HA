"""Device behavior tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from homeassistant.const import EntityCategory

from custom_components.zendure_ha.binary_sensor import ZendureBinarySensor
from custom_components.zendure_ha.const import AcMode, ConnectionMode, DeviceState, SmartMode, SocLimitState
from custom_components.zendure_ha.device import CONST_HEADER, CONST_HEADER_CLOSE, ZendureBattery
from custom_components.zendure_ha.devices.ace1500 import ACE1500
from custom_components.zendure_ha.devices.hub1200 import Hub1200
from custom_components.zendure_ha.devices.hub2000 import Hub2000
from custom_components.zendure_ha.devices.solarflow800 import SolarFlow800Pro
from custom_components.zendure_ha.devices.solarflow4000 import SolarFlow4000AC_Plus
from custom_components.zendure_ha.sensor import ZendureSensor

from .common import add_battery_max_cell_voltage, make_device, make_device_definition

TARGET_SOC_AFTER_UPDATE = 90
MIN_SOC_AFTER_UPDATE = 8
STALE_EMPTY_LEVEL = 50
STALE_EMPTY_RESERVE_LEVEL = 8
STALE_EMPTY_RESERVE_SOC = 10
LOWERED_MIN_SOC = 5
LOWERED_MIN_SOC_RAW = LOWERED_MIN_SOC * 10
RAISED_MIN_SOC = 50
RAISED_MIN_SOC_RAW = RAISED_MIN_SOC * 10


def test_bypass_entity_is_restored_as_a_binary_sensor(hass):
    """Bypass should expose the binary-sensor API expected by manager routing."""
    device = make_device(hass)

    assert isinstance(device.byPass, ZendureBinarySensor)
    assert device.byPass.is_on is False

    device.byPass.update_value(1)

    assert device.byPass.is_on is True


def test_discharge_recovery_active_is_not_exposed_as_an_entity(hass):
    """Recovery state should remain device-owned and surface through SoC Limit."""
    device = make_device(hass)

    assert "dischargeRecoveryActive" not in device.entities
    assert device.discharge_recovery_active is False


@pytest.mark.parametrize(
    ("min_soc", "reserve", "expected"),
    [
        (5, 0, 5),
        (5, 10, 10),
        (20, 10, 20),
    ],
)
def test_discharge_floor_soc_uses_max_of_min_soc_and_reserve(hass, min_soc, reserve, expected):
    """Reserve-aware floor calculations should always use the higher threshold."""
    device = make_device(hass, min_soc=min_soc, reserve=reserve)

    assert device.discharge_floor_soc() == expected


@pytest.mark.parametrize(
    ("level", "min_soc", "reserve", "kwh", "expected_available"),
    [
        (30, 10, 5, 2.0, 0.4),
        (30, 5, 10, 2.0, 0.4),
        (8, 10, 5, 2.0, -0.04),
    ],
)
def test_available_kwh_uses_reserve_aware_floor(hass, level, min_soc, reserve, kwh, expected_available):
    """Available energy should use the higher of min SoC and reserve as its baseline."""
    device = make_device(
        hass,
        level=level,
        min_soc=min_soc,
        reserve=reserve,
        kwh=kwh,
    )

    device.refresh_discharge_state()

    assert device.availableKwh.asNumber == pytest.approx(expected_available)
    assert device.actualKwh == pytest.approx(expected_available)


@pytest.mark.parametrize(
    ("state", "actual_kwh", "expected"),
    [
        (DeviceState.INACTIVE, 0.4, 0.4),
        (DeviceState.INACTIVE, -0.1, 0),
        (DeviceState.SOCEMPTY, 0.4, 0),
        (DeviceState.SOCRESERVE, 0.4, 0),
        (DeviceState.RESERVE_RECOVERY, 0.4, 0),
        (DeviceState.OFFLINE, 0.4, 0.4),
    ],
)
def test_available_kwh_contribution_is_device_owned(hass, state, actual_kwh, expected):
    """Manager aggregate contribution should be derived from device state."""
    device = make_device(hass)
    device.state = state
    device.actualKwh = actual_kwh

    assert device.available_kwh_contribution() == pytest.approx(expected)


@pytest.mark.parametrize(
    ("state", "discharge_limit", "expected"),
    [
        (DeviceState.OFFLINE, 800, False),
        (DeviceState.SOCEMPTY, 800, False),
        (DeviceState.SOCRESERVE, 800, False),
        (DeviceState.INACTIVE, 0, False),
        (DeviceState.INACTIVE, 800, True),
        (DeviceState.RESERVE_RECOVERY, 800, True),
    ],
)
def test_discharge_capability_is_device_owned(hass, state, discharge_limit, expected):
    """General discharge capability should be derived from device state."""
    device = make_device(hass)
    device.state = state
    device.discharge_limit = discharge_limit

    assert device.is_discharge_capable() is expected


@pytest.mark.parametrize(
    ("solar_input", "produced_power", "expected"),
    [
        (120, 0, True),
        (0, -80, True),
        (0, 0, False),
    ],
)
def test_reports_pv_is_device_owned(hass, solar_input, produced_power, expected):
    """PV evidence should be derived from device telemetry."""
    device = make_device(hass)
    device.solarInput.update_value(solar_input)
    device.pwr_produced = produced_power

    assert device.reports_pv() is expected


@pytest.mark.parametrize(
    (
        "state",
        "connection_status",
        "charge_limit",
        "solar_input",
        "produced_power",
        "home_input",
        "battery_input",
        "battery_output",
        "expected",
    ),
    [
        (DeviceState.INACTIVE, SmartMode.CONNECTED, -1000, 120, 0, 80, 0, 0, True),
        (DeviceState.INACTIVE, SmartMode.CONNECTED, -1000, 0, -120, 0, 80, 10, True),
        (DeviceState.OFFLINE, SmartMode.CONNECTED, -1000, 120, 0, 80, 0, 0, False),
        (DeviceState.SOCFULL, SmartMode.CONNECTED, -1000, 120, 0, 80, 0, 0, False),
        (DeviceState.INACTIVE, 0, -1000, 120, 0, 80, 0, 0, False),
        (DeviceState.INACTIVE, SmartMode.CONNECTED, 0, 120, 0, 80, 0, 0, False),
        (DeviceState.INACTIVE, SmartMode.CONNECTED, -1000, 0, 0, 80, 0, 0, False),
    ],
)
def test_reports_active_pv_charge_is_device_owned(
    hass,
    state,
    connection_status,
    charge_limit,
    solar_input,
    produced_power,
    home_input,
    battery_input,
    battery_output,
    expected,
):
    """Active PV charge evidence should be derived from device telemetry."""
    device = make_device(hass, home_input=home_input, battery_input=battery_input, battery_output=battery_output)
    device.state = state
    device.connectionStatus.update_value(connection_status)
    device.charge_limit = charge_limit
    device.solarInput.update_value(solar_input)
    device.pwr_produced = produced_power

    assert device.reports_active_pv_charge() is expected


@pytest.mark.parametrize(
    ("state", "bypass_on", "has_bypass", "home_output", "solar_input", "expected"),
    [
        (DeviceState.SOCFULL, True, True, 120, 120, True),
        (DeviceState.SOCFULL, False, True, 120, 120, False),
        (DeviceState.SOCFULL, True, False, 120, 120, False),
        (DeviceState.INACTIVE, True, True, 120, 120, False),
        (DeviceState.SOCFULL, True, True, 0, 120, False),
        (DeviceState.SOCFULL, True, True, 120, 0, False),
    ],
)
def test_reports_full_bypass_pv_is_device_owned(hass, state, bypass_on, has_bypass, home_output, solar_input, expected):
    """Full bypass PV evidence should be derived from device telemetry."""
    device = make_device(hass, level=100, soc_set=100, home_output=home_output)
    device.state = state
    device.solarInput.update_value(solar_input)
    if has_bypass:
        device.byPass.update_value(bypass_on)
    else:
        delattr(device, "byPass")

    assert device.reports_full_bypass_pv() is expected


@pytest.mark.parametrize(
    ("max_cell_voltage", "max_expected_charge"),
    [
        (3.54, 150),
        (3.55, 80),
        (3.60, 20),
    ],
)
def test_current_charge_surplus_limit_respects_taper(hass, max_cell_voltage, max_expected_charge):
    """Current charge surplus should be capped at the device taper limit."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-surplus",
        product_model="SolarFlow 800 Pro",
        level=50,
        soc_set=100,
        max_cell_voltage=max_cell_voltage,
    )
    device.pwr_produced = -500

    assert device.state is DeviceState.SOCNEARLYFULL
    result = device.current_charge_surplus_limit()
    assert result <= max_expected_charge
    assert result > 0


def test_current_charge_surplus_limit_is_zero_for_socfull(hass):
    """Current charge surplus should be 0 once the device has reached target SoC."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-full",
        product_model="SolarFlow 800 Pro",
        level=100,
        soc_set=100,
    )
    device.pwr_produced = -500

    assert device.state is DeviceState.SOCFULL
    assert device.current_charge_surplus_limit() == 0


def test_current_charge_surplus_limit_is_full_below_taper_range(hass):
    """Current charge surplus should use the full produced surplus below taper range."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-below-taper",
        product_model="SolarFlow 800 Pro",
        level=90,
        soc_set=100,
    )
    device.pwr_produced = -800

    assert device.state is DeviceState.INACTIVE
    result = device.current_charge_surplus_limit()
    assert result == abs(device.pwr_produced)


@pytest.mark.parametrize(
    ("level", "min_soc", "reserve", "soc_limit", "expected_state"),
    [
        (4, 5, 10, 0, DeviceState.SOCEMPTY),
        (5, 5, 10, 0, DeviceState.SOCEMPTY),
        (6, 5, 10, 0, DeviceState.SOCRESERVE),
        (10, 5, 10, 0, DeviceState.SOCRESERVE),
        (11, 5, 10, 0, DeviceState.INACTIVE),
        (8, 10, 5, 0, DeviceState.SOCEMPTY),
        (8, 5, 10, SocLimitState.EMPTY, DeviceState.SOCEMPTY),
    ],
)
def test_device_state_distinguishes_empty_from_reserve_floor(
    hass,
    level,
    min_soc,
    reserve,
    soc_limit,
    expected_state,
):
    """Device state should expose reserve-band SoC separately from empty SoC."""
    device = make_device(hass, level=20, min_soc=min_soc, reserve=reserve, soc_set=100)
    device.entityUpdate("socLimit", soc_limit)
    device.electricLevel.update_value(level)

    device.refresh_discharge_state()

    assert device.state is expected_state


@pytest.mark.parametrize(
    (
        "level",
        "min_soc",
        "reserve",
        "soc_set",
        "raw_soc_limit",
        "recovery_active",
        "margin",
        "online",
        "expected_state",
        "expected_soc_limit",
    ),
    [
        (50, 10, 10, 80, 0, False, 0, True, DeviceState.INACTIVE, 0),
        (80, 10, 10, 80, 0, False, 0, True, DeviceState.SOCFULL, SocLimitState.FULL),
        (10, 10, 10, 80, 0, False, 0, True, DeviceState.SOCEMPTY, SocLimitState.EMPTY),
        (10, 5, 10, 80, 0, False, 0, True, DeviceState.SOCRESERVE, SocLimitState.RESERVE),
        (
            12,
            10,
            10,
            80,
            0,
            True,
            5,
            True,
            DeviceState.RESERVE_RECOVERY,
            SocLimitState.RESERVE_RECOVERY,
        ),
        (50, 10, 10, 80, 0, False, 0, False, DeviceState.OFFLINE, SocLimitState.NORMAL),
    ],
)
def test_soc_limit_sensor_exposes_effective_device_state(
    hass,
    level,
    min_soc,
    reserve,
    soc_set,
    raw_soc_limit,
    recovery_active,
    margin,
    online,
    expected_state,
    expected_soc_limit,
):
    """SoC Limit should expose the effective derived device state."""
    device = make_device(hass, level=level, min_soc=min_soc, reserve=reserve, soc_set=soc_set)
    device.discharge_recovery_margin_soc = margin
    device.discharge_recovery_active = recovery_active
    device.entityUpdate("socLimit", raw_soc_limit)
    if not online:
        device.connectionStatus.update_value(0)

    device.refresh_discharge_state()

    assert device.state is expected_state
    assert device.socLimit.asInt == expected_soc_limit
    assert cast("ZendureSensor", device.entities["state"]).asInt == expected_state.value


def test_soc_limit_sensor_keeps_last_value_while_device_offline(hass):
    """SoC Limit should not expose offline while the device state does."""
    device = make_device(hass, level=50, min_soc=10, reserve=10, soc_set=80)
    device.entityUpdate("socLimit", SocLimitState.FULL)

    assert device.state is DeviceState.SOCFULL
    assert device.socLimit.asInt == SocLimitState.FULL

    device.connectionStatus.update_value(0)
    device.entityUpdate("socLimit", SocLimitState.EMPTY)

    assert device.state is DeviceState.OFFLINE
    assert cast("ZendureSensor", device.entities["state"]).asInt == DeviceState.OFFLINE.value
    assert device.socLimit.asInt == SocLimitState.FULL

    device.connectionStatus.update_value(SmartMode.CONNECTED)
    device.refresh_discharge_state()

    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY


def test_soc_limit_sensor_drops_threshold_full_when_soc_falls_below_target(hass):
    """A threshold-derived full state should not stick after SoC drops below the target."""
    device = make_device(hass, level=80, min_soc=10, reserve=10, soc_set=80)

    assert device.state is DeviceState.SOCFULL
    assert device.socLimit.asInt == SocLimitState.FULL

    device.electricLevel.update_value(79)
    device.refresh_discharge_state()

    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == 0


def test_raw_soc_limit_full_override_still_forces_effective_full(hass):
    """The device-reported full limit should still force the effective full state."""
    device = make_device(hass, level=50, min_soc=10, reserve=10, soc_set=80)

    device.entityUpdate("socLimit", SocLimitState.FULL)
    device.electricLevel.update_value(40)
    device.refresh_discharge_state()

    assert device.state is DeviceState.SOCFULL
    assert device.socLimit.asInt == SocLimitState.FULL


def test_soc_set_update_refreshes_effective_soc_limit_state(hass):
    """Changing the target SoC should immediately refresh the effective SoC Limit sensor."""
    device = make_device(hass, level=80, min_soc=10, reserve=10, soc_set=80)

    assert device.state is DeviceState.SOCFULL
    assert device.socLimit.asInt == SocLimitState.FULL

    device.entityUpdate("socSet", TARGET_SOC_AFTER_UPDATE * 10)

    assert device.socSet.asNumber == TARGET_SOC_AFTER_UPDATE
    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == 0


async def test_min_soc_update_refreshes_effective_soc_limit_state(hass):
    """Changing minimum SoC should immediately refresh the effective SoC Limit sensor."""
    device = make_device(hass, level=8, min_soc=5, reserve=10, soc_set=80)

    assert device.state is DeviceState.SOCRESERVE
    assert device.socLimit.asInt == SocLimitState.RESERVE

    await device.minSoc.async_set_native_value(MIN_SOC_AFTER_UPDATE)

    assert device.minSoc.asNumber == MIN_SOC_AFTER_UPDATE
    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY


async def test_min_soc_write_clears_stale_empty_soc_limit_when_level_is_above_new_floor(hass):
    """Lowering minimum SoC should clear a cached empty limit when the current SoC is valid again."""
    device = make_device(hass, level=STALE_EMPTY_LEVEL, min_soc=RAISED_MIN_SOC, reserve=LOWERED_MIN_SOC, soc_set=80)
    device.entityUpdate("socLimit", SocLimitState.EMPTY)

    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.availableKwh.asNumber == 0

    await device.minSoc.async_set_native_value(LOWERED_MIN_SOC)

    assert device.minSoc.asNumber == LOWERED_MIN_SOC
    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL
    assert device.availableKwh.asNumber > 0

    device.refresh_discharge_state()

    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL


def test_min_soc_report_clears_stale_empty_soc_limit_when_level_is_above_new_floor(hass):
    """A reported minimum SoC change should clear stale empty state using the same rule."""
    device = make_device(hass, level=STALE_EMPTY_LEVEL, min_soc=RAISED_MIN_SOC, reserve=LOWERED_MIN_SOC, soc_set=80)
    device.entityUpdate("socLimit", SocLimitState.EMPTY)

    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.availableKwh.asNumber == 0

    device.entityUpdate("minSoc", LOWERED_MIN_SOC_RAW)

    assert device.minSoc.asNumber == LOWERED_MIN_SOC
    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL
    assert device.availableKwh.asNumber > 0

    device.refresh_discharge_state()

    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL


async def test_min_soc_write_recalculates_reserve_after_clearing_stale_empty_soc_limit(hass):
    """Clearing stale empty should still let the normal reserve calculation win."""
    device = make_device(
        hass,
        level=STALE_EMPTY_RESERVE_LEVEL,
        min_soc=STALE_EMPTY_RESERVE_SOC,
        reserve=STALE_EMPTY_RESERVE_SOC,
        soc_set=80,
    )
    device.entityUpdate("socLimit", SocLimitState.EMPTY)

    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.available_kwh_contribution() == 0

    await device.minSoc.async_set_native_value(LOWERED_MIN_SOC)

    assert device.minSoc.asNumber == LOWERED_MIN_SOC
    assert device.state is DeviceState.SOCRESERVE
    assert device.socLimit.asInt == SocLimitState.RESERVE
    assert device.available_kwh_contribution() == 0


def test_min_soc_report_recalculates_reserve_after_clearing_stale_empty_soc_limit(hass):
    """Reported min SoC changes should also let normal reserve calculation win."""
    device = make_device(
        hass,
        level=STALE_EMPTY_RESERVE_LEVEL,
        min_soc=STALE_EMPTY_RESERVE_SOC,
        reserve=STALE_EMPTY_RESERVE_SOC,
        soc_set=80,
    )
    device.entityUpdate("socLimit", SocLimitState.EMPTY)

    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.available_kwh_contribution() == 0

    device.entityUpdate("minSoc", LOWERED_MIN_SOC_RAW)

    assert device.minSoc.asNumber == LOWERED_MIN_SOC
    assert device.state is DeviceState.SOCRESERVE
    assert device.socLimit.asInt == SocLimitState.RESERVE
    assert device.available_kwh_contribution() == 0


async def test_min_soc_write_marks_empty_when_level_reaches_new_floor(hass):
    """Raising minimum SoC to the current level should immediately mark the device empty."""
    device = make_device(hass, level=STALE_EMPTY_LEVEL, min_soc=LOWERED_MIN_SOC, reserve=LOWERED_MIN_SOC, soc_set=80)

    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL
    assert device.availableKwh.asNumber > 0

    await device.minSoc.async_set_native_value(RAISED_MIN_SOC)

    assert device.minSoc.asNumber == RAISED_MIN_SOC
    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.availableKwh.asNumber == 0


def test_min_soc_report_marks_empty_when_level_reaches_new_floor(hass):
    """A reported minimum SoC increase should refresh the effective empty state."""
    device = make_device(hass, level=STALE_EMPTY_LEVEL, min_soc=LOWERED_MIN_SOC, reserve=LOWERED_MIN_SOC, soc_set=80)

    assert device.state is DeviceState.INACTIVE
    assert device.socLimit.asInt == SocLimitState.NORMAL
    assert device.availableKwh.asNumber > 0

    device.entityUpdate("minSoc", RAISED_MIN_SOC_RAW)

    assert device.minSoc.asNumber == RAISED_MIN_SOC
    assert device.state is DeviceState.SOCEMPTY
    assert device.socLimit.asInt == SocLimitState.EMPTY
    assert device.availableKwh.asNumber == 0


@pytest.mark.parametrize(
    ("floor", "margin", "recovery_active", "expected"),
    [
        (10, 5, False, 10),
        (10, 5, True, 15),
        (95, 10, True, 100),
    ],
)
def test_available_discharge_baseline_soc_uses_margin_only_while_recovering(
    hass,
    floor,
    margin,
    recovery_active,
    expected,
):
    """The recovery margin only affects the discharge baseline while active."""
    device = make_device(hass, min_soc=floor, reserve=floor)
    device.discharge_recovery_margin_soc = margin
    device.discharge_recovery_active = recovery_active

    assert device.available_discharge_baseline_soc() == expected


@pytest.mark.parametrize(
    (
        "level",
        "min_soc",
        "reserve",
        "margin",
        "recovery_active",
        "kwh",
        "expected_available",
    ),
    [
        (30, 5, 10, 5, False, 2.0, 0.4),
        (30, 5, 10, 5, True, 2.0, 0.3),
        (15, 5, 10, 5, True, 2.0, 0.0),
        (12, 5, 10, 5, True, 2.0, -0.06),
        (15, 10, 10, 0, True, 2.0, 0.1),
        (97, 95, 95, 10, True, 2.0, -0.06),
        (100, 95, 95, 10, True, 2.0, 0.0),
    ],
)
def test_available_kwh_uses_recovery_baseline_when_active(
    hass,
    level,
    min_soc,
    reserve,
    margin,
    recovery_active,
    kwh,
    expected_available,
):
    """Available energy should use the recovery baseline once recovery is active."""
    device = make_device(
        hass,
        level=level,
        min_soc=min_soc,
        reserve=reserve,
        kwh=kwh,
    )
    device.discharge_recovery_margin_soc = margin
    device.discharge_recovery_active = recovery_active

    device.refresh_discharge_state()

    assert device.availableKwh.asNumber == pytest.approx(expected_available)
    assert device.actualKwh == pytest.approx(expected_available)


@pytest.mark.parametrize(
    (
        "level",
        "min_soc",
        "reserve",
        "activate_margin_window",
        "starting_recovery",
        "expected_blocked",
        "expected_recovery",
        "expected_state",
        "expected_available",
    ),
    [
        (10, 10, 10, False, False, True, True, DeviceState.SOCEMPTY, -0.1),
        (10, 5, 10, False, False, True, True, DeviceState.SOCRESERVE, -0.1),
        (12, 10, 10, True, False, True, True, DeviceState.RESERVE_RECOVERY, -0.06),
        (14, 10, 10, False, True, True, True, DeviceState.RESERVE_RECOVERY, -0.02),
        (15, 10, 10, False, True, False, False, DeviceState.INACTIVE, 0.1),
    ],
)
def test_recovery_window_keeps_blocking_state_and_available_energy_consistent(
    hass,
    level,
    min_soc,
    reserve,
    activate_margin_window,
    starting_recovery,
    expected_blocked,
    expected_recovery,
    expected_state,
    expected_available,
):
    """Recovery transitions should keep the derived sensors aligned with the state."""
    device = make_device(hass, level=20, min_soc=min_soc, reserve=reserve, kwh=2.0)
    device.discharge_recovery_margin_soc = 5
    device.discharge_recovery_active = starting_recovery
    device.electricLevel.update_value(level)

    blocked = device.is_discharge_blocked(activate_margin_window=activate_margin_window)

    assert blocked is expected_blocked
    assert device.discharge_recovery_active is expected_recovery
    assert device.state is expected_state
    assert device.availableKwh.asNumber == pytest.approx(expected_available)
    assert device.actualKwh == pytest.approx(expected_available)


@pytest.mark.parametrize(
    ("recovery_active", "expected_hours"),
    [
        (False, 2.0),
        (True, 1.0),
    ],
)
def test_remaining_time_uses_recovery_aware_discharge_baseline(hass, recovery_active, expected_hours):
    """Discharge remaining time should shrink while the recovery margin is active."""
    device = make_device(hass, level=20, min_soc=10, reserve=10, kwh=2.0, battery_input=0, battery_output=100)
    device.discharge_recovery_margin_soc = 5
    device.discharge_recovery_active = recovery_active

    assert device.calcRemainingTime() == pytest.approx(expected_hours)


async def test_sf800_pro_power_charge_sets_ac_input_mode_and_charge_limits(hass):
    """Charging an SF800 Pro should switch it into AC input mode with the requested limit."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro",
        device_name="sf800 pro",
        product_model="SolarFlow 800 Pro",
        ac_mode=AcMode.OUTPUT,
        input_limit=0,
        output_limit=0,
    )
    with patch.object(device, "doCommand", AsyncMock()) as mock_do_command:
        await device.power_charge(-300)

    mock_do_command.assert_awaited_once_with(
        {"properties": {"smartMode": 1, "acMode": 1, "outputLimit": 0, "inputLimit": 300}},
    )


async def test_sf800_pro_zero_charge_clears_stale_input_limit(hass):
    """A zero charge target should clear a stale limit even when measured flow is already zero."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-stale-input-limit",
        device_name="sf800 pro stale input limit",
        product_model="SolarFlow 800 Pro",
        ac_mode=AcMode.INPUT,
        input_limit=8,
        output_limit=0,
        home_input=0,
        home_output=0,
    )
    with patch.object(device, "doCommand", AsyncMock()) as mock_do_command:
        await device.power_charge(0)

    mock_do_command.assert_awaited_once_with(
        {"properties": {"smartMode": 0, "acMode": 1, "outputLimit": 0, "inputLimit": 0}},
    )


async def test_sf800_pro_zero_charge_skips_already_cleared_input_limit(hass):
    """A zero charge target should remain a no-op when measured flow and its limit are zero."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-zero-input-limit",
        device_name="sf800 pro zero input limit",
        product_model="SolarFlow 800 Pro",
        ac_mode=AcMode.INPUT,
        input_limit=0,
        output_limit=0,
        home_input=0,
        home_output=0,
    )
    with patch.object(device, "doCommand", AsyncMock()) as mock_do_command:
        await device.power_charge(0)

    mock_do_command.assert_not_awaited()


async def test_sf800_pro_power_bypass_sets_ac_input_mode(hass):
    """Bypass on an SF800 Pro should switch it into AC input mode without requesting active output power."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-bypass",
        device_name="sf800 pro bypass",
        product_model="SolarFlow 800 Pro",
        ac_mode=AcMode.OUTPUT,
        input_limit=0,
        output_limit=0,
    )
    with patch.object(device, "doCommand", AsyncMock()) as mock_do_command:
        await device.power_bypass()

    mock_do_command.assert_awaited_once_with(
        {"properties": {"smartMode": 0, "acMode": 1, "outputLimit": 0, "inputLimit": 0}},
    )


async def test_http_report_updates_last_http_report_only(hass):
    """Applied HTTP reports should advance only the HTTP freshness sensor."""
    device = make_device(hass)

    assert getattr(device.lastHttpReport, "_attr_native_value", None) is None
    assert getattr(device.lastMqttReport, "_attr_native_value", None) is None

    with patch.object(device, "register_pending_entities"):
        await device.mqttProperties({"properties": {"hyperTmp": 2801}}, "http")

    assert device.lastHttpReport._attr_native_value is not None
    assert getattr(device.lastMqttReport, "_attr_native_value", None) is None
    assert float(device.entities["hyperTmp"]._attr_native_value) == pytest.approx(7.0)


async def test_empty_http_report_does_not_update_report_timestamps(hass):
    """Empty or non-report HTTP payloads should not advance freshness sensors."""
    device = make_device(hass)

    await device.mqttProperties({}, "http")
    await device.mqttProperties({"foo": "bar"}, "http")

    assert getattr(device.lastHttpReport, "_attr_native_value", None) is None
    assert getattr(device.lastMqttReport, "_attr_native_value", None) is None


async def test_mqtt_report_updates_last_mqtt_report_only(hass):
    """Applied MQTT reports should advance only the MQTT freshness sensor."""
    device = make_device(hass)

    with patch.object(device, "register_pending_entities"):
        await device.mqttProperties({"properties": {"hyperTmp": 2801}}, "mqtt")

    assert getattr(device.lastHttpReport, "_attr_native_value", None) is None
    assert device.lastMqttReport._attr_native_value is not None
    assert float(device.entities["hyperTmp"]._attr_native_value) == pytest.approx(7.0)


async def test_http_pack_data_updates_last_http_report(hass):
    """Battery-only HTTP reports should still advance HTTP freshness."""
    device = make_device(hass)

    with patch.object(device, "register_pending_entities"):
        await device.mqttProperties({"packData": [{"sn": "C123456789", "state": 1}]}, "http")

    assert device.lastHttpReport._attr_native_value is not None
    assert getattr(device.lastMqttReport, "_attr_native_value", None) is None
    assert "C123456789" in device.batteries


def test_local_mqtt_availability_message_does_not_update_last_mqtt_report(hass):
    """Ignored local availability topics should not move MQTT freshness."""
    device = cast(
        "SolarFlow800Pro",
        make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-local",
            product_model="SolarFlow 800 Pro",
        ),
    )
    device.connection.update_value(ConnectionMode.ZENSDK_WITH_LOCAL_MQTT)

    device.handleLocalMqttMessage(Mock(), "sensor", "hyperTmp/availability", "online")

    assert getattr(device.lastMqttReport, "_attr_native_value", None) is None


def test_local_mqtt_device_message_updates_last_mqtt_report(hass):
    """Applied hybrid device MQTT updates should advance MQTT freshness."""
    device = cast(
        "SolarFlow800Pro",
        make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-mqtt",
            product_model="SolarFlow 800 Pro",
        ),
    )
    device.connection.update_value(ConnectionMode.ZENSDK_WITH_LOCAL_MQTT)

    with patch.object(device, "register_pending_entities"):
        device.handleLocalMqttMessage(Mock(), "sensor", "hyperTmp", "7")

    assert device.lastMqttReport._attr_native_value is not None
    assert float(device.entities["hyperTmp"]._attr_native_value) == pytest.approx(7.0)


def test_local_mqtt_battery_message_updates_last_mqtt_report(hass):
    """Applied hybrid battery MQTT updates should advance MQTT freshness."""
    device = cast(
        "SolarFlow800Pro",
        make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-battery",
            product_model="SolarFlow 800 Pro",
        ),
    )
    device.connection.update_value(ConnectionMode.ZENSDK_WITH_LOCAL_MQTT)

    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        device.handleLocalMqttBatteryMessage("C123456789", "state", "charging")

    assert device.lastMqttReport._attr_native_value is not None


class TestZenSdkDataRefresh:
    """Verify ZenSDK devices poll on every coordinator cycle or configured interval."""

    async def test_data_refresh_polls_on_non_zero_update_count(self, hass):
        """dataRefresh must call httpGet on cycles after the first when in ZenSDK mode."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-poll",
            product_model="SolarFlow 800 Pro",
        )
        device.connection.update_value(ConnectionMode.ZENSDK)

        with patch.object(device, "httpGet", new_callable=AsyncMock, return_value={}) as mock_get:
            await device.dataRefresh(5)
            mock_get.assert_awaited_once()

    async def test_data_refresh_skips_cloud_mode(self, hass):
        """dataRefresh must not poll via HTTP when the device is in CLOUD mode."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-cloud",
            product_model="SolarFlow 800 Pro",
        )
        device.connection.update_value(ConnectionMode.CLOUD)

        with patch.object(device, "httpGet", new_callable=AsyncMock, return_value={}) as mock_get:
            await device.dataRefresh(5)
            mock_get.assert_not_awaited()

    @pytest.mark.parametrize(
        "connection_mode",
        [ConnectionMode.ZENSDK, ConnectionMode.ZENSDK_WITH_LOCAL_MQTT],
    )
    async def test_data_refresh_respects_custom_polling_interval(self, hass, connection_mode):
        """dataRefresh should throttle HTTP polling to the per-device pollingInterval."""
        device = cast(
            "SolarFlow800Pro",
            make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="sf800-interval",
                product_model="SolarFlow 800 Pro",
            ),
        )
        device.connection.update_value(connection_mode)
        await device.pollingInterval.async_set_native_value(900)

        t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC).replace(tzinfo=None)
        with (
            patch("custom_components.zendure_ha.device.datetime") as mock_dt,
            patch.object(device, "httpGet", new_callable=AsyncMock, return_value={}) as mock_get,
        ):
            mock_dt.now.return_value = t0
            mock_dt.min = datetime.min
            await device.dataRefresh(1)
            assert mock_get.await_count == 1

            # 60s and 840s later: still within the 900s interval -> skipped
            mock_dt.now.return_value = t0 + timedelta(seconds=60)
            await device.dataRefresh(2)
            mock_dt.now.return_value = t0 + timedelta(seconds=840)
            await device.dataRefresh(14)
            assert mock_get.await_count == 1

            # 900s later: interval elapsed -> polls again
            mock_dt.now.return_value = t0 + timedelta(seconds=900)
            await device.dataRefresh(15)
            assert mock_get.await_count == 2

    async def test_polling_interval_extends_lastseen_ttl(self, hass):
        """A polling interval above 5 minutes should keep lastseen valid until the next poll."""
        device = cast(
            "SolarFlow800Pro",
            make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="sf800-ttl",
                product_model="SolarFlow 800 Pro",
            ),
        )
        device.connection.update_value(ConnectionMode.ZENSDK)
        await device.pollingInterval.async_set_native_value(900)

        before = datetime.now()
        with patch.object(device, "register_pending_entities"):
            await device.mqttProperties({"properties": {"electricLevel": 55}}, "http")

        assert device.lastseen >= before + timedelta(seconds=960)


class TestHttpConnectionClose:
    """Verify HTTP requests use Connection: close to prevent stale pooled sockets."""

    @staticmethod
    def _request_context(response: MagicMock) -> MagicMock:
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response)
        context.__aexit__ = AsyncMock(return_value=None)
        return context

    def test_const_header_no_connection_close(self):
        """CONST_HEADER must not contain Connection: close (keep-alive by default)."""
        assert "Connection" not in CONST_HEADER

    def test_const_header_close_has_connection_close(self):
        """CONST_HEADER_CLOSE must contain Connection: close."""
        assert CONST_HEADER_CLOSE["Connection"] == "close"

    async def test_http_get_sends_connection_close_when_healthy(self, hass):
        """httpGet must pass Connection: close even when there are no prior failures."""
        device = cast(
            "SolarFlow800Pro",
            make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="sf800-hdr",
                product_model="SolarFlow 800 Pro",
            ),
        )
        device.ipAddress = "192.168.1.99"

        mock_response = MagicMock()
        mock_response.raise_for_status = Mock()
        mock_response.json = AsyncMock(return_value={"properties": {"solarInputPower": 100}})
        device.session.get = Mock(return_value=self._request_context(mock_response))

        await device.httpGet("properties/report")

        call_kwargs = device.session.get.call_args
        headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers")
        assert headers["Connection"] == "close"

    async def test_http_get_sends_connection_close_after_failure(self, hass):
        """httpGet must pass Connection: close after a prior failure."""
        device = cast(
            "SolarFlow800Pro",
            make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="sf800-hdr2",
                product_model="SolarFlow 800 Pro",
            ),
        )
        device.ipAddress = "192.168.1.99"
        device._http_failures = 1

        mock_response = MagicMock()
        mock_response.raise_for_status = Mock()
        mock_response.json = AsyncMock(return_value={"properties": {"solarInputPower": 100}})
        device.session.get = Mock(return_value=self._request_context(mock_response))

        await device.httpGet("properties/report")

        call_kwargs = device.session.get.call_args
        headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers")
        assert headers["Connection"] == "close"

    async def test_http_post_sends_connection_close_after_failure(self, hass):
        """httpPost must pass Connection: close after a prior failure."""
        device = cast(
            "SolarFlow800Pro",
            make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="sf800-hdr3",
                product_model="SolarFlow 800 Pro",
            ),
        )
        device.ipAddress = "192.168.1.99"
        device._http_failures = 2

        mock_response = MagicMock()
        mock_response.raise_for_status = Mock()
        device.session.post = Mock(return_value=self._request_context(mock_response))

        await device.httpPost("properties/write", {"properties": {"outputLimit": 100}})

        call_kwargs = device.session.post.call_args
        headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers")
        assert headers["Connection"] == "close"


@pytest.mark.parametrize(
    ("level", "soc_set"),
    [
        (50, 100),
        (97, 100),
        (99, 100),
        (100, 100),
        (79, 80),
        (80, 80),
    ],
)
def test_sf800_pro_taper_charge_limit_is_independent_of_soc_target(hass, level, soc_set):
    """SF800 Pro should use maximum cell voltage regardless of SoC target distance."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-taper",
        product_model="SolarFlow 800 Pro",
        level=level,
        soc_set=soc_set,
        max_cell_voltage=3.55,
    )

    assert device.taper_charge_limit == 80


@pytest.mark.parametrize(
    ("max_cell_voltage", "expected_taper"),
    [
        (3.53, None),
        (3.54, 150),
        (3.55, 80),
        (3.60, 20),
        (3.61, 20),
    ],
)
def test_sf800_pro_taper_charge_limit_by_max_cell_voltage(hass, max_cell_voltage, expected_taper):
    """SF800 Pro should derive its taper limit from maximum cell voltage."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-voltage-taper",
        product_model="SolarFlow 800 Pro",
        level=50,
        soc_set=100,
        max_cell_voltage=max_cell_voltage,
    )

    assert device.taper_charge_limit == expected_taper


def test_sf800_pro_has_no_soc_taper_without_max_cell_voltage(hass):
    """SF800 Pro should not taper from SoC when maximum cell voltage is unavailable."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-no-voltage-taper",
        product_model="SolarFlow 800 Pro",
        level=99,
        soc_set=100,
    )

    assert device.taper_charge_limit is None
    assert device.effective_charge_limit == device.charge_limit


@pytest.mark.parametrize("max_cell_voltage", [0, "unavailable"])
def test_sf800_pro_ignores_invalid_max_cell_voltage(hass, max_cell_voltage):
    """SF800 Pro should not taper from a non-usable maximum cell voltage."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-invalid-voltage-taper",
        product_model="SolarFlow 800 Pro",
        level=99,
        soc_set=100,
    )
    add_battery_max_cell_voltage(hass, device, max_cell_voltage)

    assert device.taper_charge_limit is None


def test_sf800_pro_does_not_apply_single_pack_taper_to_multiple_batteries(hass):
    """SF800 Pro should not apply the single-pack voltage policy to multiple batteries."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-multiple-battery-taper",
        product_model="SolarFlow 800 Pro",
        max_cell_voltage=3.60,
    )
    add_battery_max_cell_voltage(hass, device, 3.60, battery_id="C12E345679")

    assert device.taper_charge_limit is None


def test_sf800_pro_voltage_taper_has_no_hysteresis(hass):
    """SF800 Pro should immediately follow a lower maximum-cell-voltage tier."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-stateless-voltage-taper",
        product_model="SolarFlow 800 Pro",
        max_cell_voltage=3.60,
    )
    max_voltage = cast("ZendureSensor", next(iter(device.batteries.values())).entities["maxVol"])

    assert device.taper_charge_limit == 20

    max_voltage.update_value(354)

    assert device.taper_charge_limit == 150


@pytest.mark.parametrize(
    ("max_cell_voltage", "expected_effective"),
    [
        (None, -1000),
        (3.53, -1000),
        (3.54, -150),
        (3.55, -80),
        (3.60, -20),
    ],
)
def test_sf800_pro_effective_charge_limit_reflects_voltage_taper(hass, max_cell_voltage, expected_effective):
    """effective_charge_limit should match the taper cap in watts (negative) or the device limit."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-effective",
        product_model="SolarFlow 800 Pro",
        level=50,
        soc_set=100,
        max_cell_voltage=max_cell_voltage,
    )

    assert device.effective_charge_limit == expected_effective


@pytest.mark.parametrize(
    ("level", "soc_set", "max_cell_voltage", "expected_state"),
    [
        (99, 100, None, DeviceState.INACTIVE),
        (50, 100, 3.53, DeviceState.INACTIVE),
        (50, 100, 3.54, DeviceState.SOCNEARLYFULL),
        (79, 80, 3.55, DeviceState.SOCNEARLYFULL),
        (99, 100, 3.60, DeviceState.SOCNEARLYFULL),
        (100, 100, 3.60, DeviceState.SOCFULL),
        (80, 80, 3.55, DeviceState.SOCFULL),
    ],
)
def test_sf800_pro_state_transitions_around_voltage_taper_thresholds(
    hass, level, soc_set, max_cell_voltage, expected_state
):
    """SF800 Pro should derive near-full from voltage while retaining SoC-full precedence."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-state",
        product_model="SolarFlow 800 Pro",
        level=level,
        soc_set=soc_set,
        max_cell_voltage=max_cell_voltage,
    )

    device.refresh_discharge_state()

    assert device.state is expected_state


def test_base_device_has_no_taper_by_default(hass):
    """Base ZendureDevice should return None for taper_charge_limit (no taper)."""
    device = make_device(hass, level=95)

    assert device.taper_charge_limit is None
    assert device.effective_charge_limit == device.charge_limit


def test_sf800_pro_socnearlyfull_state_uses_nearly_full_soc_limit_sensor(hass):
    """SOCNEARLYFULL should expose a distinct SoC Limit sensor value."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-sensor",
        product_model="SolarFlow 800 Pro",
        level=98,
        soc_set=100,
        max_cell_voltage=3.55,
    )

    device.refresh_discharge_state()

    assert device.state is DeviceState.SOCNEARLYFULL
    assert device.socLimit.asInt == SocLimitState.NEARLY_FULL
    state_sensor = cast("ZendureSensor", device.entities["state"])
    assert state_sensor.asInt == DeviceState.SOCNEARLYFULL.value
    assert state_sensor.translation_key == "device_state"


def test_raw_device_state_update_does_not_overwrite_derived_state_sensor(hass):
    """Device-level raw state telemetry should not replace the derived device state sensor."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-derived-state",
        product_model="SolarFlow 800 Pro",
        level=98,
        soc_set=100,
        max_cell_voltage=3.55,
    )
    state_sensor = cast("ZendureSensor", device.entities["state"])

    assert device.state is DeviceState.SOCNEARLYFULL
    assert state_sensor.asInt == DeviceState.SOCNEARLYFULL.value

    changed = device.entityUpdate("state", 1)

    assert changed is False
    assert device.state is DeviceState.SOCNEARLYFULL
    assert state_sensor.asInt == DeviceState.SOCNEARLYFULL.value


@pytest.mark.parametrize(
    (
        "online",
        "home_output",
        "battery_output",
        "battery_input",
        "solar_input",
        "pwr_produced",
        "expected",
    ),
    [
        # 1. Device Offline: should return False
        (False, 100, 200, 0, 0, 0, False),
        # 2. Low Home Output (<= POWER_TOLERANCE of 5): should return False
        (True, 5, 200, 0, 0, 0, False),
        (True, 0, 200, 0, 0, 0, False),
        # 3. Direct Battery Output (battery_output - battery_input > 5): should return True
        (True, 100, 10, 0, 100, 0, True),
        (True, 100, 6, 0, 100, 0, True),  # 6 - 0 = 6 > 5
        (True, 100, 10, 5, 100, 0, False),  # 10 - 5 = 5 <= 5, solar input covers it (100 - 100 = 0 <= 5)
        # 4. Produced Solar Evidence (home_output - produced_evidence > 5)
        # produced_evidence = max(0, -pwr_produced, solar_input)
        # Case 4a: home_output - solar_input > 5 (no battery telemetry shown, but home output exceeds solar input)
        (True, 200, 0, 0, 100, 0, True),  # 200 - 100 = 100 > 5
        # Case 4b: home_output - solar_input <= 5
        (True, 100, 0, 0, 100, 0, False),  # 100 - 100 = 0 <= 5
        # Case 4c: home_output - (-pwr_produced) > 5 (using pwr_produced evidence)
        (True, 200, 0, 0, 50, -150, True),  # produced_evidence = max(0, 150, 50) = 150. 200 - 150 = 50 > 5
        # Case 4d: home_output - (-pwr_produced) <= 5
        (True, 150, 0, 0, 50, -150, False),  # produced_evidence = 150. 150 - 150 = 0 <= 5
    ],
)
def test_reports_battery_backed_home_output(
    hass,
    online,
    home_output,
    battery_output,
    battery_input,
    solar_input,
    pwr_produced,
    expected,
):
    """Verify reports_battery_backed_home_output under various telemetry states."""
    device = make_device(
        hass,
        device_cls=SolarFlow800Pro,
        device_id="sf800-pro-battery-backed-output",
        product_model="SolarFlow 800 Pro",
        level=50,
    )
    # Configure telemetry state
    device.connectionStatus.update_value(SmartMode.CONNECTED if online else 0)
    device.homeOutput.update_value(home_output)
    device.batteryOutput.update_value(battery_output)
    device.batteryInput.update_value(battery_input)
    device.solarInput.update_value(solar_input)
    device.pwr_produced = pwr_produced

    assert device.reports_battery_backed_home_output() is expected


@pytest.mark.parametrize(
    ("level", "min_soc", "reserve", "margin", "expected_state", "expected_limit"),
    [
        (5, 10, 20, 5, DeviceState.SOCEMPTY, SocLimitState.EMPTY),
        (10, 10, 20, 5, DeviceState.SOCEMPTY, SocLimitState.EMPTY),
        (11, 10, 20, 5, DeviceState.SOCSAFETYMARGIN, SocLimitState.SAFETY_MARGIN),
        (15, 10, 20, 5, DeviceState.SOCSAFETYMARGIN, SocLimitState.SAFETY_MARGIN),
        (16, 10, 20, 5, DeviceState.SOCRESERVE, SocLimitState.RESERVE),
        (20, 10, 20, 5, DeviceState.SOCRESERVE, SocLimitState.RESERVE),
        (21, 10, 20, 5, DeviceState.INACTIVE, SocLimitState.NORMAL),
        (12, 10, 20, 0, DeviceState.SOCRESERVE, SocLimitState.RESERVE),
    ],
)
def test_soc_safety_margin_state_transitions(hass, level, min_soc, reserve, margin, expected_state, expected_limit):
    """Device transitions into SOCSAFETYMARGIN within the safety zone, and SOCRESERVE above it."""
    device = make_device(hass, level=level, min_soc=min_soc, reserve=reserve)
    device.set_min_soc_safety_margin(margin)

    assert device.state is expected_state
    assert device.socLimit.asInt == expected_limit.value


def test_soc_safety_margin_precedence_over_low_overlapping_reserve(hass):
    """When reserve is lower than minSoc + margin, safety margin strictly takes precedence."""
    # min_soc=10, reserve=12, margin=5 -> safety_floor=15
    device = make_device(hass, level=11, min_soc=10, reserve=12)
    device.set_min_soc_safety_margin(5)

    assert device.socReserve.asNumber == 12  # unmutated!
    assert device.state is DeviceState.SOCSAFETYMARGIN
    assert device.discharge_floor_soc() == 15
    assert device.is_discharge_capable() is False
    assert device.available_kwh_contribution() == 0

    device.electricLevel.update_value(12)
    device.update_device_state()
    assert device.state is DeviceState.SOCSAFETYMARGIN

    device.electricLevel.update_value(15)
    device.update_device_state()
    assert device.state is DeviceState.SOCSAFETYMARGIN

    # Clearing the safety margin skips SOCRESERVE because level > reserve (12)
    device.electricLevel.update_value(16)
    device.update_device_state()
    assert device.state is DeviceState.INACTIVE
    assert device.is_discharge_capable() is True


def test_soc_safety_margin_takes_precedence_during_discharge_recovery(hass):
    """Rising SoC through the safety margin yields SOCSAFETYMARGIN before RESERVE_RECOVERY."""
    # min_soc=10, reserve=10, recovery_margin=10 -> baseline=20. safety_margin=5 -> safety_floor=15.
    device = make_device(hass, level=10, min_soc=10, reserve=10)
    device.set_discharge_recovery_margin(10)
    device.set_min_soc_safety_margin(5)

    # Trigger recovery mode at the floor
    assert device.is_discharge_blocked() is True
    assert device.discharge_recovery_active is True
    assert device.state is DeviceState.SOCEMPTY

    # Level 12: in safety margin -> SOCSAFETYMARGIN takes precedence
    device.electricLevel.update_value(12)
    device.update_device_state()
    assert device.state is DeviceState.SOCSAFETYMARGIN

    # Level 16: above safety margin (15), but below baseline (20) -> RESERVE_RECOVERY
    device.electricLevel.update_value(16)
    device.update_device_state()
    assert device.state is DeviceState.RESERVE_RECOVERY

    # Level 21: below baseline (15 + 10 = 25) -> still RESERVE_RECOVERY
    device.electricLevel.update_value(21)
    device.update_device_state()
    assert device.state is DeviceState.RESERVE_RECOVERY

    # Level 26: above baseline (25) -> normal
    device.electricLevel.update_value(26)
    device.refresh_recovery_state()
    assert device.state is DeviceState.INACTIVE
    assert device.is_discharge_blocked() is False


def test_sf4000_mix_internal_battery_identification():
    """SF4000 internal 8 kWh battery is identified by packType 70 only when parent is SolarFlow4000."""
    name, model, kwh = ZendureBattery.get_battery_type("B12345678", pack_type=70, parent_is_sf4000=True)
    assert model == "I8000"
    assert kwh == 8.0
    assert "I8000" in name

    # Other devices reporting packType 70 with B serial are AB1000S
    _name_sf800, model_sf800, kwh_sf800 = ZendureBattery.get_battery_type(
        "B12345678", pack_type=70, parent_is_sf4000=False
    )
    assert model_sf800 == "AB1000S"
    assert kwh_sf800 == 0.96

    # Standard AB1000S without packType 70
    _name_std, model_std, kwh_std = ZendureBattery.get_battery_type("B12345678", pack_type=None)
    assert model_std == "AB1000S"
    assert kwh_std == 0.96


async def test_sf4000_b_serial_pack_waits_for_pack_type_before_creation(hass):
    """Delta packData without packType on SF4000 defers B-serial pack creation until packType arrives."""
    definition = make_device_definition(
        device_id="sf4000_wait",
        device_name="SF4000 Wait",
        product_model="solarflow 4000 ac+",
    )
    sf4000 = SolarFlow4000AC_Plus(hass, "sf4000_wait", "SF4000 Wait", definition)

    # First delta report after reload omits packType: B-serial pack must wait
    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        await sf4000.mqttProperties({"packData": [{"sn": "BO4X12345678", "socLevel": 40}]}, "mqtt")
    assert "BO4X12345678" not in sf4000.batteries
    assert sf4000.kWh == 0.0

    # Full report with packType=70 creates the 8.0 kWh I8000 internal pack
    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        await sf4000.mqttProperties({"packData": [{"sn": "BO4X12345678", "packType": 70, "socLevel": 40}]}, "mqtt")
    assert "BO4X12345678" in sf4000.batteries
    assert sf4000.batteries["BO4X12345678"].kWh == 8.0
    assert sf4000.kWh == 8.0

    # Subsequent delta report without packType updates existing pack without changing capacity
    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        await sf4000.mqttProperties({"packData": [{"sn": "BO4X12345678", "socLevel": 45}]}, "mqtt")
    assert sf4000.batteries["BO4X12345678"].kWh == 8.0
    assert sf4000.kWh == 8.0

    # Non-B serial on SF4000 or B serial on SF800 is created immediately without packType
    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        await sf4000.mqttProperties({"packData": [{"sn": "FO4X12345678", "socLevel": 50}]}, "mqtt")
    assert sf4000.batteries["FO4X12345678"].kWh == 2.88

    sf800 = make_device(hass, device_id="sf800_wait", device_name="SF800", product_model="solarflow 800")
    with patch("custom_components.zendure_ha.entity.EntityDevice.register_pending_entities"):
        await sf800.mqttProperties({"packData": [{"sn": "BO1X12345678", "socLevel": 40}]}, "mqtt")
    assert sf800.batteries["BO1X12345678"].kWh == 0.96


def test_raw_property_sensor_diagnostic_categorization(hass):
    """Raw unmapped property sensors get DIAGNOSTIC category unless excluded, and explicit sensors get icons."""
    device = make_device(hass, device_id="dev_diag", device_name="SF800", product_model="solarflow 800")

    # Explicit sensor icons
    assert device.socStatus.entity_description.icon == "mdi:battery-check"
    assert device.socLimit.entity_description.icon == "mdi:battery-alert"
    assert device.byPass.entity_description.icon == "mdi:electric-switch"
    assert device.connectionStatus.entity_description.icon == "mdi:cloud-check"
    assert device.aggrSwitchCount.entity_description.icon == "mdi:counter"

    # Unmapped property gets DIAGNOSTIC category and mapped icon
    with patch.object(device, "register_pending_entities"):
        device.entityUpdate("acStatus", 1)
    ac_sensor = device.entities.get("acStatus")
    assert ac_sensor is not None
    assert ac_sensor.entity_description.entity_category == EntityCategory.DIAGNOSTIC
    assert ac_sensor.entity_description.icon == "mdi:current-ac"

    # Excluded property stays in main category (entity_category is None)
    with patch.object(device, "register_pending_entities"):
        device.entityUpdate("is_error", 0)
    err_sensor = device.entities.get("is_error")
    assert err_sensor is not None
    assert err_sensor.entity_description.entity_category is None
    assert err_sensor.entity_description.icon == "mdi:alert-circle"


async def test_solarflow_4000_device_initialization(hass):
    """SolarFlow 4000 initializes with correct limits and offgrid sensor."""
    definition = make_device_definition(
        device_id="sf4000_1",
        device_name="SF4000",
        product_model="solarflow 4000 ac+",
    )
    device = SolarFlow4000AC_Plus(hass, "sf4000_1", "SF4000", definition)
    assert device.charge_limit == -3200
    assert device.discharge_limit == 2400
    assert device.maxSolar == -2400
    assert hasattr(device, "offGrid")
    assert hasattr(device, "aggrOffGrid")
    assert device.pwr_offgrid == 0


@pytest.mark.parametrize(
    ("product_model", "expected_charge", "expected_discharge", "expected_solar"),
    [
        ("SolarFlow 3000 Mix AC+", -3000, 3000, -2400),
        ("solarFlow3000MixAC+", -3000, 3000, -2400),
        ("SolarFlow 3600 Max", -3600, 3600, -3000),
        ("solarFlow3600Max", -3600, 3600, -3000),
        ("SolarFlow 3680 Mix AC+", -3600, 3600, -3000),
        ("SolarFlow 3680 Mix Pro", -3600, 3600, -3000),
        ("SolarFlow 4000 Mix AC+", -3600, 3600, -3000),
        ("SolarFlow 4000 Mix Pro", -3600, 3600, -3000),
    ],
)
async def test_solarflow_mix_and_max_device_models_initialization(
    hass,
    product_model,
    expected_charge,
    expected_discharge,
    expected_solar,
):
    """Mix and Max series models map in Api.createdevice with their rated limits."""
    from custom_components.zendure_ha.api import Api

    key = product_model.lower().strip()
    cls = Api.createdevice.get(key) or Api.createdevice.get(key.replace(" ", ""))
    assert cls is not None
    definition = make_device_definition(
        device_id="sf_mix_test",
        device_name="SF Mix",
        product_model=product_model,
    )
    device = cls(hass, "sf_mix_test", "SF Mix", definition)
    assert device.charge_limit == expected_charge
    assert device.discharge_limit == expected_discharge
    assert device.maxSolar == expected_solar
    assert hasattr(device, "offGrid")
    assert hasattr(device, "aggrOffGrid")


async def test_hub_charge_power_is_always_zero(hass):
    """Hub1200 and Hub2000 do not support AC charging and always report 0W charge."""
    def1200 = make_device_definition(device_id="hub1", device_name="Hub 1200", product_model="hub 1200")
    def2000 = make_device_definition(device_id="hub2", device_name="Hub 2000", product_model="hub 2000")
    hub1200 = Hub1200(hass, "hub1", "Hub 1200", def1200)
    hub2000 = Hub2000(hass, "hub2", "Hub 2000", def2000)

    assert hub1200.charge_limit == 0
    assert hub2000.charge_limit == 0

    with patch.object(hub1200, "mqttInvoke") as mock_invoke_1200:
        res1200 = await hub1200.charge(-500)
        assert res1200 == 0
        mock_invoke_1200.assert_called_once()

    with patch.object(hub2000, "mqttInvoke") as mock_invoke_2000:
        res2000 = await hub2000.charge(-500)
        assert res2000 == 0
        mock_invoke_2000.assert_called_once()


async def test_ace1500_standalone_mode(hass):
    """ACE1500 toggling hubMode adjusts discharge limits to 0 in standalone mode."""
    def_ace = make_device_definition(device_id="ace1", device_name="ACE 1500", product_model="ace 1500")
    ace = ACE1500(hass, "ace1", "ACE 1500", def_ace)
    assert ace.charge_limit == -900
    assert ace.discharge_limit == 800

    # Flip to standalone
    await ace._onHubModeChange(Mock(value=1), None)
    assert ace.charge_limit == -900
    assert ace.discharge_limit == 0

    # Flip back to paired
    await ace._onHubModeChange(Mock(value=0), None)
    assert ace.charge_limit == -900
    assert ace.discharge_limit == 800


async def test_zensdk_charge_kickstart_walk_sign_logic(hass):
    """ZenSDK kickstarts charge when limitInput >= POWER_START and homeInput == 0."""
    device = make_device(hass)
    device.limitInput.update_value(200)
    assert device.homeInput.asInt == 0

    with patch.object(device, "doCommand", new_callable=AsyncMock) as mock_cmd:
        power = await device.charge(-SmartMode.POWER_START)
        assert power == -min(200 + 4, 2 * SmartMode.POWER_START)
        mock_cmd.assert_called_once()
        sent_props = mock_cmd.call_args[0][0]["properties"]
        assert sent_props["inputLimit"] == -power
        assert sent_props["acMode"] == 1


def test_aggr_net_grid_charge_lifecycle_ac_vs_dc_only(hass):
    """aggrNetGridCharge should only be instantiated on AC-capable devices."""
    from custom_components.zendure_ha.devices.aio2400 import AIO2400
    from custom_components.zendure_ha.devices.hyper2000 import Hyper2000

    def_hub = make_device_definition(device_id="h1", device_name="Hub 1200", product_model="hub1200")
    hub = Hub1200(hass, "h1", "Hub 1200", def_hub)
    assert hub.supports_ac_charge is False
    assert hub.aggrNetGridCharge is None

    def_aio = make_device_definition(device_id="aio1", device_name="AIO 2400", product_model="aio2400")
    aio = AIO2400(hass, "aio1", "AIO 2400", def_aio)
    assert aio.supports_ac_charge is False
    assert aio.aggrNetGridCharge is None

    def_hyper = make_device_definition(device_id="hyp1", device_name="Hyper 2000", product_model="hyper2000")
    hyper = Hyper2000(hass, "hyp1", "Hyper 2000", def_hyper)
    assert hyper.supports_ac_charge is True
    assert hyper.aggrNetGridCharge is not None
    assert hyper.aggrNetGridCharge.entity_description.native_unit_of_measurement == "kWh"
    assert hyper.aggrNetGridCharge.entity_description.device_class == "energy"
    assert hyper.aggrNetGridCharge.entity_description.state_class == "total_increasing"

    sf = make_device(hass, device_id="sf1", device_name="SF800 Pro")
    assert sf.supports_ac_charge is True
    assert sf.aggrNetGridCharge is not None


def test_aggr_charge_does_not_leak_pre_heating_power_across_heat_state_window(hass):
    """Entering heatState flushes prior charge power and does not integrate across heating."""
    device = make_device(hass)
    t0 = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    device.aggrCharge.lastValueUpdate = t0
    device.aggrDischarge.lastValueUpdate = t0

    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t0):
        device.entityUpdate("outputPackPower", 200)

    # 30 minutes of real charging before heating turns on (200 W * 0.5 h = 0.1 kWh)
    t1 = t0 + timedelta(minutes=30)
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t1):
        device.entityUpdate("heatState", 1)
        device.entityUpdate("outputPackPower", 90)

    assert device.aggrCharge.asNumber == pytest.approx(0.1)
    assert device.aggrCharge.last_value == 0.0

    # 60 minutes of battery heating at 90-100 W
    t2 = t1 + timedelta(minutes=30)
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t2):
        device.entityUpdate("outputPackPower", 100)

    t3 = t1 + timedelta(minutes=60)
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t3):
        device.entityUpdate("heatState", 0)
        device.entityUpdate("outputPackPower", 0)

    # Heating interval [t1, t3] must not add any energy to aggrCharge
    assert device.aggrCharge.asNumber == pytest.approx(0.1)
    assert device.aggrCharge.last_value == 0.0


async def test_mqtt_properties_same_payload_heat_state_and_output_pack_power(hass):
    """Same-payload outputPackPower and heatState updates do not accumulate heating energy."""
    device = make_device(hass)
    t0 = datetime(2026, 1, 12, 10, 0, tzinfo=UTC)
    device.aggrCharge.lastValueUpdate = t0
    device.aggrDischarge.lastValueUpdate = t0

    # Payload where outputPackPower appears before heatState when heating starts
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t0):
        await device.mqttProperties({"properties": {"outputPackPower": 90, "heatState": 1}}, "mqtt")

    assert device.heatState.is_on is True
    assert device.aggrCharge.asNumber == pytest.approx(0.0)
    assert device.aggrCharge.last_value == 0.0

    # 1 hour later, heating stops in a single payload where heatState appears before outputPackPower
    t1 = t0 + timedelta(hours=1)
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t1):
        await device.mqttProperties({"properties": {"heatState": 0, "outputPackPower": 0}}, "mqtt")

    assert device.heatState.is_on is False
    assert device.aggrCharge.asNumber == pytest.approx(0.0)
    assert device.aggrCharge.last_value == 0.0

    # Subsequent real charging after heating finishes is counted normally
    t2 = t1 + timedelta(hours=1)
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t1):
        await device.mqttProperties({"properties": {"outputPackPower": 300}}, "mqtt")
    with patch("custom_components.zendure_ha.device.dt_util.now", return_value=t2):
        await device.mqttProperties({"properties": {"outputPackPower": 0}}, "mqtt")

    assert device.aggrCharge.asNumber == pytest.approx(0.3)


async def test_ble_command_masks_wifi_credentials_and_tokens_in_logs(hass, caplog):
    """bleCommand must mask password and token fields in log output while writing raw bytes over GATT."""
    import json
    import logging

    device = make_device(hass)
    client = Mock()
    client.write_gatt_char = AsyncMock()
    payload = {
        "iotUrl": "192.168.1.10",
        "messageId": 1002,
        "method": "token",
        "password": "s3cret-wifi-password",
        "ssid": "HomeWiFi",
        "token": "tok3n-value-123",
    }

    with caplog.at_level(logging.INFO, logger="custom_components.zendure_ha.device"):
        await device.bleCommand(client, payload)

    assert "s3cret-wifi-password" not in caplog.text
    assert "tok3n-value-123" not in caplog.text
    assert '"password": "***"' in caplog.text
    assert '"token": "***"' in caplog.text

    client.write_gatt_char.assert_awaited_once()
    written_bytes = client.write_gatt_char.await_args.args[1]
    written_data = json.loads(bytes(written_bytes).decode("utf-8"))
    assert written_data["password"] == payload["password"]
    assert written_data["token"] == payload["token"]
