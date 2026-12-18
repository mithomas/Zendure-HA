"""Manager-level reserve-threshold and routing tests."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from custom_components.zendure_ha.const import (
    CONF_TOTAL_SOLAR,
    AcMode,
    DeviceState,
    ManagerMode,
    ManagerState,
    SmartMode,
)
from custom_components.zendure_ha.devices.solarflow800 import SolarFlow800Pro
from custom_components.zendure_ha.fusegroup import FuseGroup
from custom_components.zendure_ha.manager import (
    ZendureManager,
    _InputSourceSummary,
    _P1RoutingSample,
    _PowerRoutingIntent,
    _PvFloorSummary,
    _TransitionDirection,
)

from .common import (
    attach_devices,
    config_entry_data,
    make_device,
    make_manager,
    make_p1_event,
)

LOW_SOC_DEVICE_CASES = (
    pytest.param(5, DeviceState.SOCEMPTY, id="socempty"),
    pytest.param(10, DeviceState.SOCRESERVE, id="socreserve"),
)

PV_HOME_PRIORITY_DEVICE_CASES = (pytest.param(10, DeviceState.SOCRESERVE, id="socreserve"),)


def _power_routing_intent_from_execute(execute: AsyncMock) -> _PowerRoutingIntent:
    execute_args = execute.await_args
    assert execute_args is not None
    return execute_args.args[0]


def _manager_power_routing_intent(manager: ZendureManager) -> _PowerRoutingIntent:
    return _power_routing_intent_from_execute(cast("AsyncMock", manager._execute_power_routing))


def _prepare_mock(manager: ZendureManager) -> Mock:
    return cast("Mock", manager._prepare_power_routing)


def _execute_mock(manager: ZendureManager) -> AsyncMock:
    return cast("AsyncMock", manager._execute_power_routing)


async def _run_prepared_power_routing(manager: ZendureManager, p1: int, time: datetime) -> bool:
    try:
        manager._reset_power_distribution_state()
        setpoint = await manager._poll_devices_and_prepare_routing_state(p1)
        intent, routing, _setpoint = manager._prepare_power_routing(p1, time, setpoint)
        await manager._execute_power_routing(intent, time, routing)
    finally:
        manager._restore_p1_update_timing(datetime.now())
    return True


def _mock_prepared_power_routing(manager: ZendureManager, *, setpoint: int = 0) -> tuple[Mock, Mock, int]:
    prepared = (Mock(), Mock(), setpoint)
    manager._poll_devices_and_prepare_routing_state = AsyncMock(return_value=setpoint)
    manager._prepare_power_routing = Mock(return_value=prepared)
    manager._execute_power_routing = AsyncMock()
    return prepared


class TestManagedDeviceCount:
    async def test_tracks_configured_fuse_groups(self, hass):
        """Count configured devices, including offline devices, as fuse groups change."""
        manager = make_manager(hass)
        assert manager.managedDeviceCount.asInt == 0

        first = make_device(hass, device_id="managed-offline")
        second = make_device(hass, device_id="initially-unused")
        unresolved = make_device(hass, device_id="unresolved")
        first.state = DeviceState.OFFLINE
        second.fuseGroup.update_value(0)
        unresolved.fuseGroup._selected_key = None
        unresolved.fuseGroup._attr_current_option = "unknown"

        attach_devices(manager, first, second, unresolved)

        assert manager.managedDeviceCount.asInt == 1

        second.fuseGroup.update_value(1)
        await manager.update_fusegroups()
        assert manager.managedDeviceCount.asInt == 2

        first.fuseGroup.update_value(0)
        await manager.update_fusegroups()
        assert manager.managedDeviceCount.asInt == 1

        unresolved.fuseGroup.update_value(4)
        await manager.update_fusegroups()
        assert manager.managedDeviceCount.asInt == 2

        second.fuseGroup._selected_key = None
        second.fuseGroup._attr_current_option = "unavailable"
        await manager.update_fusegroups()
        assert manager.managedDeviceCount.asInt == 1

    async def test_fusegroup_600_limits(self, hass):
        """group600_1200 and group600_2400 set correct discharge and charge limits."""
        manager = make_manager(hass)
        device = make_device(hass, device_id="device-600")
        attach_devices(manager, device)

        device.fuseGroup.update_value(2)  # group600_1200
        await manager.update_fusegroups()
        assert device.fuseGrp.maxpower == 600
        assert device.fuseGrp.minpower == -1200

        device.fuseGroup.update_value(3)  # group600_2400
        await manager.update_fusegroups()
        assert device.fuseGrp.maxpower == 600
        assert device.fuseGrp.minpower == -2400


class TestAvailableKwh:
    def test_refresh_available_kwh_updates_when_device_thresholds_change(self, hass):
        """Two devices at 20% and 30% should update aggregate available kWh when one reserve and SoC change."""
        manager = make_manager(hass)
        first = make_device(hass, device_id="device-1", level=20, min_soc=10, reserve=10, kwh=2.0)
        second = make_device(hass, device_id="device-2", level=30, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, first, second)

        assert manager.availableKwh.asNumber == pytest.approx(0.6)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.6)

        second.entityUpdate("socReserve", 25)
        assert manager.availableKwh.asNumber == pytest.approx(0.3)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.3)

        second.entityUpdate("electricLevel", 25)
        assert manager.availableKwh.asNumber == pytest.approx(0.2)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.2)

    def test_refresh_available_kwh_updates_when_capacity_changes(self, hass):
        """A single 30% device should double aggregate available kWh when total capacity doubles from 2 to 4 kWh."""
        manager = make_manager(hass)
        device = make_device(hass, level=30, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, device)

        assert manager.availableKwh.asNumber == pytest.approx(0.4)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.4)

        device.kWh = 4.0
        device.totalKwh.update_value(4.0)
        device.refresh_discharge_state()

        assert manager.availableKwh.asNumber == pytest.approx(0.8)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.8)

    def test_refresh_available_kwh_updates_when_discharge_recovery_margin_changes(self, hass):
        """A 12% device with a 10% floor should move in and out of recovery as the margin changes."""
        manager = make_manager(hass)
        device = make_device(hass, level=12, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, device)

        assert manager.availableKwh.asNumber == pytest.approx(0.04)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.04)

        manager.discharge_recovery_margin._attr_native_value = 5
        manager._refresh_discharge_recovery_margin(None, None)
        assert device.actualKwh == pytest.approx(-0.06)
        assert device.state is DeviceState.RESERVE_RECOVERY
        assert manager.availableKwh.asNumber == pytest.approx(0)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0)

        manager.discharge_recovery_margin._attr_native_value = 0
        manager._refresh_discharge_recovery_margin(None, None)
        assert manager.availableKwh.asNumber == pytest.approx(0.04)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.04)

    def test_refresh_available_kwh_updates_when_min_soc_safety_margin_changes(self, hass):
        """A 14% device with a 10% min_soc should see available kWh decrease when safety margin increases."""
        manager = make_manager(hass)
        device = make_device(hass, level=14, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, device)

        # Baseline: floor is max(10, 10, 10+0) = 10. Available = (14 - 10) / 100 * 2.0 = 0.08 kWh.
        assert manager.availableKwh.asNumber == pytest.approx(0.08)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.08)

        # Increase safety margin to 5%: effective floor is max(10, 10, 10+5) = 15.
        # socReserve is not reset (still 10) and device transitions to SOCSAFETYMARGIN.
        manager.min_soc_safety_margin._attr_native_value = 5
        manager._refresh_min_soc_safety_margin(None, None)
        assert device.socReserve.asNumber == 10
        assert device.state is DeviceState.SOCSAFETYMARGIN
        assert device.discharge_floor_soc() == 15
        assert manager.availableKwh.asNumber == pytest.approx(0)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0)

        # Reset safety margin to 0: floor returns to 10 and state returns to INACTIVE.
        manager.min_soc_safety_margin._attr_native_value = 0
        manager._refresh_min_soc_safety_margin(None, None)
        assert device.state is DeviceState.INACTIVE
        assert manager.availableKwh.asNumber == pytest.approx(0.08)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.08)

    def test_refresh_available_kwh_clamps_negative_device_contributions(self, hass):
        """Manager aggregates should count any negative per-device available energy as zero."""
        manager = make_manager(hass)
        charged = make_device(hass, device_id="charged-device", level=20, min_soc=10, reserve=10, kwh=2.0)
        empty = make_device(hass, device_id="empty-device", level=5, min_soc=10, reserve=10, kwh=2.0)
        high_reserve = make_device(hass, device_id="high-reserve-device", level=20, min_soc=10, reserve=30, kwh=2.0)
        attach_devices(manager, charged, empty, high_reserve)

        assert charged.actualKwh == pytest.approx(0.2)
        assert empty.actualKwh < 0
        assert high_reserve.actualKwh < 0
        assert manager.availableKwh.asNumber == pytest.approx(0.2)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.2)

    def test_total_available_kwh_clamps_negative_offline_device_contributions(self, hass):
        """Stable aggregate should keep positive offline energy but not subtract negative offline energy."""
        manager = make_manager(hass)
        positive = make_device(hass, device_id="positive-offline-device", level=20, min_soc=10, reserve=10, kwh=2.0)
        negative = make_device(hass, device_id="negative-offline-device", level=5, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, positive, negative)

        positive.lastseen = datetime.min
        positive.setStatus()
        positive.update_device_state()
        negative.lastseen = datetime.min
        negative.setStatus()
        negative.update_device_state()
        manager.refresh_energy_kwh()

        assert positive.actualKwh == pytest.approx(0.2)
        assert negative.actualKwh < 0
        assert manager.availableKwh.asNumber == pytest.approx(0)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.2)

    def test_total_available_kwh_keeps_offline_devices_included(self, hass):
        """Stable aggregate should keep the last energy of devices that temporarily go offline."""
        manager = make_manager(hass)
        first = make_device(hass, device_id="device-1", level=20, min_soc=10, reserve=10, kwh=2.0)
        second = make_device(hass, device_id="device-2", level=30, min_soc=10, reserve=10, kwh=2.0)
        attach_devices(manager, first, second)

        second.lastseen = datetime.min
        second.setStatus()
        second.update_device_state()
        manager.refresh_energy_kwh()

        assert manager.availableKwh.asNumber == pytest.approx(0.2)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.6)

    def test_total_available_kwh_ignores_unused_fusegroup_setting(self, hass):
        """Stable aggregate should include devices even when their fusegroup select is set to unused."""
        manager = make_manager(hass)
        first = make_device(hass, device_id="device-1", level=20, min_soc=10, reserve=10, kwh=2.0)
        second = make_device(hass, device_id="device-2", level=30, min_soc=10, reserve=10, kwh=2.0)
        second.fuseGroup.update_value(0)
        attach_devices(manager, first, second)

        assert manager.availableKwh.asNumber == pytest.approx(0.6)
        assert manager.totalAvailableKwh.asNumber == pytest.approx(0.6)


class TestUpdateOperation:
    @pytest.mark.parametrize("offline_only", [False, True], ids=["no-devices", "offline-devices"])
    async def test_does_not_create_a_notification_when_no_devices_are_available(self, hass, caplog, offline_only):
        """Starting manager operation without available devices should only log a warning."""
        devices = ()
        device = None
        power_off_mock = None
        if offline_only:
            device = make_device(hass, device_id="offline-device", device_name="offline device", level=50)
            device.connectionStatus.update_value(0)
            power_off_mock = AsyncMock()
            device.power_off = power_off_mock
            devices = (device,)

        manager = make_manager(hass, devices=devices)
        manager.p1meterEvent = Mock()
        operation_entity = Mock(value=ManagerMode.MATCHING.value)

        with (
            patch("homeassistant.components.persistent_notification.async_create") as mock_notify,
            caplog.at_level(logging.WARNING),
        ):
            await manager.update_operation(operation_entity, ManagerMode.MATCHING.value)

        mock_notify.assert_not_called()
        assert "No devices online, not possible to start the operation" in caplog.text
        assert manager.operation == ManagerMode.MATCHING
        if power_off_mock is not None:
            power_off_mock.assert_not_awaited()


class TestPrimaryAwareModeFolding:
    """Verify primary-aware routing is selected by primary device, not by mode."""

    @staticmethod
    def _manager_with_dispatch_mocks(
        hass,
        *,
        operation: ManagerMode,
        primary: bool = False,
        manual_power: int = 0,
    ) -> tuple[ZendureManager, dict[str, AsyncMock]]:
        device = make_device(hass, device_id="folded-primary", device_name="folded primary", level=50)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=operation,
            manual_power=manual_power,
            primary_device_id=device.deviceId if primary else None,
        )
        device.power_get = AsyncMock(return_value=True)
        mocks = {"execute": AsyncMock()}
        manager._execute_power_routing = mocks["execute"]
        return manager, mocks

    @staticmethod
    def _power_routing_intent(mocks: dict[str, AsyncMock]) -> _PowerRoutingIntent:
        mocks["execute"].assert_awaited_once()
        return _power_routing_intent_from_execute(mocks["execute"])

    async def test_matching_uses_normal_paths_without_primary(self, hass):
        manager, mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.MATCHING)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.home_output_budget == 200
        assert not intent.route_input
        assert not intent.selected_primary_home_output

        mocks["execute"].reset_mock()
        await _run_prepared_power_routing(manager, -200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.input_budget == -200
        assert intent.route_input
        assert not intent.selected_primary_input

    async def test_matching_uses_primary_aware_paths_with_primary(self, hass):
        manager, mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.MATCHING, primary=True)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.home_output_budget == 200
        assert not intent.route_input
        assert intent.selected_primary_home_output

        mocks["execute"].reset_mock()
        await _run_prepared_power_routing(manager, -200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.input_budget == -200
        assert intent.route_input
        assert intent.selected_primary_input

    async def test_matching_discharge_uses_primary_aware_path_only_with_primary(self, hass):
        normal, normal_mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.MATCHING_DISCHARGE)
        primary, primary_mocks = self._manager_with_dispatch_mocks(
            hass,
            operation=ManagerMode.MATCHING_DISCHARGE,
            primary=True,
        )

        await _run_prepared_power_routing(normal, 200, datetime.now())
        await _run_prepared_power_routing(primary, 200, datetime.now())

        normal_intent = self._power_routing_intent(normal_mocks)
        primary_intent = self._power_routing_intent(primary_mocks)
        assert normal_intent.home_output_budget == 200
        assert not normal_intent.selected_primary_home_output
        assert primary_intent.home_output_budget == 200
        assert primary_intent.selected_primary_home_output

    async def test_matching_charge_uses_primary_aware_path_only_with_primary(self, hass):
        normal, normal_mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.MATCHING_CHARGE)
        primary, primary_mocks = self._manager_with_dispatch_mocks(
            hass,
            operation=ManagerMode.MATCHING_CHARGE,
            primary=True,
        )

        await _run_prepared_power_routing(normal, -200, datetime.now())
        await _run_prepared_power_routing(primary, -200, datetime.now())

        normal_intent = self._power_routing_intent(normal_mocks)
        primary_intent = self._power_routing_intent(primary_mocks)
        assert normal_intent.input_budget == -200
        assert not normal_intent.selected_primary_input
        assert primary_intent.input_budget == -200
        assert primary_intent.selected_primary_input

    @pytest.mark.parametrize(
        ("manual_power", "route_input", "expected"),
        [
            pytest.param(200, False, 200, id="output"),
            pytest.param(-200, True, -200, id="input"),
        ],
    )
    async def test_manual_uses_primary_aware_path_only_with_primary(self, hass, manual_power, route_input, expected):
        normal, normal_mocks = self._manager_with_dispatch_mocks(
            hass,
            operation=ManagerMode.MANUAL,
            manual_power=manual_power,
        )
        primary, primary_mocks = self._manager_with_dispatch_mocks(
            hass,
            operation=ManagerMode.MANUAL,
            primary=True,
            manual_power=manual_power,
        )

        await _run_prepared_power_routing(normal, 0, datetime.now())
        await _run_prepared_power_routing(primary, 0, datetime.now())

        normal_intent = self._power_routing_intent(normal_mocks)
        primary_intent = self._power_routing_intent(primary_mocks)
        assert normal_intent.route_input is route_input
        assert primary_intent.route_input is route_input
        assert (normal_intent.input_budget if route_input else normal_intent.home_output_budget) == expected
        assert (primary_intent.input_budget if route_input else primary_intent.home_output_budget) == expected
        assert not normal_intent.selected_primary_input
        assert not normal_intent.selected_primary_home_output
        assert primary_intent.selected_primary_input
        assert primary_intent.selected_primary_home_output

    async def test_store_solar_uses_strict_primary_charge_path_with_primary(self, hass):
        manager, mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.STORE_SOLAR, primary=True)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.input_budget == -200
        assert intent.route_input
        assert intent.selected_primary_input
        assert intent.strict_home_output_stop

    async def test_store_solar_uses_strict_normal_charge_path_without_primary(self, hass):
        manager, mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.STORE_SOLAR)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.input_budget == -200
        assert intent.route_input
        assert not intent.selected_primary_input
        assert intent.strict_home_output_stop

    async def test_store_solar_clamps_positive_output_to_zero_with_primary(self, hass):
        manager, mocks = self._manager_with_dispatch_mocks(hass, operation=ManagerMode.STORE_SOLAR, primary=True)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        intent = self._power_routing_intent(mocks)
        assert intent.home_output_budget == 0
        assert not intent.route_input
        assert not intent.selected_primary_home_output
        assert intent.strict_home_output_stop


class TestManualPrimaryRouting:
    """Verify manual output targets remain total AC output targets."""

    async def test_reducing_output_does_not_subtract_primary_solar(self, hass):
        """A manual reduction must command the target without subtracting local solar."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="manual-primary-mixed-output",
            device_name="manual primary mixed output",
            product_model="SolarFlow 800 Pro",
            level=50,
            ac_mode=AcMode.OUTPUT,
            output_limit=500,
            home_output=500,
            battery_output=300,
        )
        primary.solarInput.update_value(200)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MANUAL,
            manual_power=250,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.pwr_produced == -200
        primary.power_discharge.assert_awaited_once_with(250)
        primary.power_charge.assert_not_awaited()


class TestStoreSolarRouting:
    """Verify store-solar treats home output as clamped to zero."""

    async def test_positive_pv_output_is_stopped_instead_of_forwarded_to_home(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="store-solar-pv-output",
            device_name="store solar pv output",
            product_model="SolarFlow 800 Pro",
            level=80,
            home_output=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.STORE_SOLAR,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        device.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        device.power_discharge.assert_awaited_once_with(0)
        device.power_charge.assert_not_awaited()
        device.power_bypass.assert_not_awaited()

    async def test_strict_charge_keeps_full_bypassing_device_in_pass_through(self, hass):
        """A full bypassing device has no battery capacity left; its PV pass-through should be preserved."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="store-solar-bypass-full",
            device_name="store solar bypass full",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_output=300,
            battery_output=300,
        )
        device.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.STORE_SOLAR,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        device.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -500, datetime.now())

        # Full device stays in bypass — no stop command, no charge command.
        device.power_discharge.assert_not_awaited()
        device.power_charge.assert_not_awaited()

    async def test_strict_charge_stops_non_full_bypassing_device(self, hass):
        """A non-full bypassing device can still accept charge; strict stop must halt its output."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="store-solar-bypass-non-full",
            device_name="store solar bypass non full",
            product_model="SolarFlow 800 Pro",
            level=70,  # below soc_set=80 default, so not SOCFULL
            home_output=300,
            battery_output=300,
        )
        device.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.STORE_SOLAR,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        device.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -500, datetime.now())

        device.power_discharge.assert_awaited_once_with(0)
        device.power_charge.assert_not_awaited()

    async def test_selected_primary_charges_before_idle_secondary(self, hass):
        primary = make_device(
            hass,
            device_id="store-solar-primary-charge",
            device_name="store solar primary charge",
            level=70,
        )
        secondary = make_device(
            hass,
            device_id="store-solar-secondary-charge",
            device_name="store solar secondary charge",
            level=40,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.STORE_SOLAR,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        primary.power_charge.assert_awaited_once_with(-300)
        secondary.power_charge.assert_not_awaited()


class TestSmartMatchingPrimaryAware:
    async def test_taper_export_stuck(self, hass, freezer):
        """Test that primary taper floor doesn't cause infinite holdoff loop."""
        from datetime import datetime, timedelta
        from unittest.mock import AsyncMock, PropertyMock, patch

        from custom_components.zendure_ha.const import AcMode, DeviceState, ManagerMode
        from tests.components.zendure_ha.common import make_device, make_manager, make_p1_event

        primary = make_device(
            hass,
            device_id="A1",
            device_name="Primary",
            level=99,
            ac_mode=AcMode.OUTPUT,
            home_output=343,
            battery_input=600,
            battery_output=0,
        )
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_discharge = AsyncMock(return_value=343)

        # Mock SolarFlow 800 taper behavior using patch so it doesn't break other tests
        with patch(
            "custom_components.zendure_ha.devices.solarflow800.SolarFlow800.taper_charge_limit",
            new_callable=PropertyMock,
        ) as mock_taper:
            mock_taper.return_value = 600
            primary.pwr_max = 1200
            primary.charge_limit = -1200
            primary.discharge_limit = 1200
            primary.update_device_state(None, DeviceState.RESERVE_RECOVERY.value)

            # We must explicitly set pwr_produced or solarInput so that local_production is calculated.
            primary.pwr_produced = -950
            primary.solarInput.update_value(950)

            secondary = make_device(
                hass,
                device_id="A2",
                device_name="Secondary",
                level=50,
                ac_mode=AcMode.INPUT,
                home_input=0,
                battery_input=80,
                battery_output=0,
            )
            secondary.power_charge = AsyncMock(return_value=-600)
            secondary.power_discharge = AsyncMock(return_value=0)

            secondary.pwr_max = 1200
            secondary.charge_limit = -1200
            secondary.discharge_limit = 1200
            secondary.update_device_state(None, DeviceState.INACTIVE.value)
            secondary.pwr_produced = 0
            secondary.solarInput.update_value(0)

            manager = make_manager(
                hass,
                devices=[primary, secondary],
                operation=ManagerMode.MATCHING,
                primary_device_id="A1",
            )

            # Initial routing cycle with small demand, so it outputs 343W from primary.
            await manager._p1_changed(make_p1_event(170))

            # Now simulate export: p1 meter reads -170W because primary is pushing 343W.
            freezer.tick(timedelta(seconds=15))
            # We need to simulate that primary is now outputting 343.
            primary.homeOutput.update_value(343)
            await manager._p1_changed(make_p1_event(-170))

            # Secondary is expected to be in input mode with homeInput = 0.
            # The manager should have held off charging and set charge_time.
            assert manager.charge_time > datetime.now()

            # Reset mock to see the next calls
            secondary.power_charge.reset_mock()

            # Loop for 5 minutes, as if the grid keeps exporting -170W.
            # The primary keeps outputting 343W.
            for _i in range(10):
                freezer.tick(timedelta(seconds=30))
                await manager._p1_changed(make_p1_event(-170))

            # Secondary should have started AC charging to absorb the export
            # We assert it was called with a negative power (charging)
            assert secondary.power_charge.await_count > 0
            last_charge_call = secondary.power_charge.await_args_list[-1].args[0]
            assert last_charge_call < 0

    async def test_includes_idle_devices_that_already_have_produced_power(self, hass):
        """Idle devices that already contribute produced power should still join discharge candidate selection."""
        active = make_device(
            hass,
            device_id="active",
            device_name="active",
            level=40,
            home_output=100,
            battery_output=100,
        )
        idle_produced = make_device(
            hass,
            device_id="idle-solar",
            device_name="idle solar",
            level=20,
            battery_input=120,
        )
        idle_plain = make_device(
            hass,
            device_id="idle",
            device_name="idle",
            level=60,
        )
        manager = make_manager(
            hass,
            devices=(active, idle_produced, idle_plain),
            operation=ManagerMode.MATCHING,
            primary_device_id=active.deviceId,
        )
        active.power_get = AsyncMock(return_value=True)
        idle_produced.power_get = AsyncMock(return_value=True)
        idle_plain.power_get = AsyncMock(return_value=True)
        active.power_discharge = AsyncMock(side_effect=lambda power: power)
        idle_produced.power_discharge = AsyncMock(side_effect=lambda power: power)
        idle_plain.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        idle_produced.power_discharge.assert_awaited_once_with(100)
        active.power_discharge.assert_not_awaited()
        idle_plain.power_discharge.assert_not_awaited()

    async def test_stops_a_blocked_primary_before_discharge_allocation(self, hass):
        """A selected primary blocked at its floor should be stopped before the manager allocates discharge elsewhere."""
        primary = make_device(
            hass,
            device_id="primary",
            device_name="primary",
            level=40,
            home_output=100,
            battery_output=100,
        )
        other = make_device(
            hass,
            device_id="other",
            device_name="other",
            level=50,
            home_output=100,
            battery_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, other),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        other.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        other.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.is_discharge_blocked = Mock(return_value=True)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.power_discharge.await_args_list[0] == call(0)
        other.power_discharge.assert_awaited_once_with(200)

    async def test_prioritizes_the_selected_primary_before_other_discharge_devices(self, hass):
        """When several devices can discharge, the selected primary should receive the first allocation."""
        primary = make_device(
            hass,
            device_id="primary",
            device_name="primary",
            level=60,
            home_output=100,
            battery_output=100,
        )
        other = make_device(
            hass,
            device_id="other",
            device_name="other",
            level=40,
            home_output=100,
            battery_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, other),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        other.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        other.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_discharge.assert_awaited_once_with(200)
        other.power_discharge.assert_awaited_once_with(0)

    @pytest.mark.parametrize(
        ("level", "state", "expected"),
        [
            pytest.param(10, DeviceState.SOCRESERVE, 245, id="reserve-allows-pv-only-output"),
            pytest.param(5, DeviceState.SOCEMPTY, 0, id="empty-keeps-pv-for-recovery"),
        ],
    )
    async def test_low_soc_primary_pv_only_output_capacity_respects_recovery_state(self, hass, level, state, expected):
        """SOCRESERVE can serve PV-only output, while SOCEMPTY keeps solar for recovery."""
        primary = make_device(
            hass,
            device_id=f"pv-only-primary-{state.value}",
            device_name=f"pv only primary {state.value}",
            level=level,
            min_soc=5,
            reserve=10,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=245,
            input_limit=0,
            output_limit=0,
        )
        primary.solarInput.update_value(245)
        primary.pwr_produced = -245
        primary.update_device_state(None, state.value)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )

        assert manager._available_discharge_power(primary, primary_aware=True, allow_produced_only=True) == expected

    @pytest.mark.parametrize(
        ("level", "margin", "expected"),
        [
            pytest.param(8, 0, 245, id="without-margin-reserve-allows-pv-only-output"),
            pytest.param(8, 5, 0, id="with-safety-margin-pv-kept-for-charging"),
            pytest.param(12, 5, 245, id="above-safety-margin-pv-allows-home-output"),
        ],
    )
    async def test_low_soc_primary_pv_only_output_capacity_respects_min_soc_safety_margin(
        self, hass, level, margin, expected
    ):
        """When SoC is within min_soc_safety_margin, solar is reserved for battery charging."""
        primary = make_device(
            hass,
            device_id="pv-only-primary-safety-margin",
            device_name="pv only primary safety margin",
            level=level,
            min_soc=5,
            reserve=15,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=245,
            input_limit=0,
            output_limit=0,
        )
        primary.solarInput.update_value(245)
        primary.pwr_produced = -245
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            min_soc_safety_margin=margin,
        )

        assert primary.socReserve.asNumber == 15
        if margin > 0 and level <= 5 + margin:
            assert primary.state is DeviceState.SOCSAFETYMARGIN
        else:
            assert primary.state is DeviceState.SOCRESERVE
        assert manager._available_discharge_power(primary, primary_aware=True, allow_produced_only=True) == expected

    async def test_min_soc_safety_margin_blocks_battery_discharge_allocation(self, hass):
        """When device SoC is within min_soc_safety_margin, manager blocks discharge allocation."""
        primary = make_device(
            hass,
            device_id="primary-safety",
            device_name="primary safety",
            level=14,
            min_soc=10,
            reserve=10,
            home_output=100,
            battery_output=100,
        )
        other = make_device(
            hass,
            device_id="other-normal",
            device_name="other normal",
            level=50,
            min_soc=10,
            reserve=10,
            home_output=100,
            battery_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, other),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            min_soc_safety_margin=5,
        )
        primary.power_get = AsyncMock(return_value=True)
        other.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        other.power_discharge = AsyncMock(side_effect=lambda power: power)

        # Primary is at 14%, below manager effective floor of 10 + 5 = 15% -> SOCSAFETYMARGIN.
        assert primary.state is DeviceState.SOCSAFETYMARGIN
        assert manager._available_discharge_power(primary, primary_aware=True) == 0
        assert manager._available_discharge_power(other, primary_aware=True) > 0

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.power_discharge.await_args_list[0] == call(0)
        other.power_discharge.assert_awaited_once_with(200)

    async def test_soc_safety_margin_included_in_local_charge_summary(self, hass):
        """Devices in SOCSAFETYMARGIN have their chargeable produced home accounted in local_charge_summary."""
        primary = make_device(
            hass,
            device_id="primary-safety-summary",
            device_name="primary safety summary",
            level=12,
            min_soc=10,
            reserve=20,
            ac_mode=AcMode.OUTPUT,
            home_output=200,
            battery_input=200,
            output_limit=800,
        )
        primary.solarInput.update_value(200)
        primary.pwr_produced = -200

        secondary = make_device(
            hass,
            device_id="secondary-safety-summary",
            device_name="secondary safety summary",
            level=14,
            min_soc=10,
            reserve=20,
            ac_mode=AcMode.OUTPUT,
            home_output=150,
            battery_input=150,
            output_limit=800,
        )
        secondary.solarInput.update_value(150)
        secondary.pwr_produced = -150

        # With min_soc_safety_margin=5:
        # primary (12%) and secondary (14%) are <= 10 + 5 = 15% -> SOCSAFETYMARGIN
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            min_soc_safety_margin=5,
        )
        manager.discharge = [primary, secondary]

        assert primary.state is DeviceState.SOCSAFETYMARGIN
        assert secondary.state is DeviceState.SOCSAFETYMARGIN

        routing = manager._power_routing_snapshot(
            primary,
            primary_aware=True,
            pv_charge_first=True,
            p1=0,
        )
        assert routing.route(primary).pv_charge_first is True
        assert routing.route(secondary).pv_charge_first is True

        local_charge = routing.local_charge_summary(primary, include_charge_first_home=True)
        assert local_charge.active_pv_charge_first_home == 350
        assert local_charge.active_non_primary_empty_chargeable == 150

        # Now test when margin is 0: both devices are in SOCRESERVE, so pv_charge_first is False
        manager.min_soc_safety_margin._attr_native_value = 0
        manager._refresh_min_soc_safety_margin(None, None)
        assert primary.state is DeviceState.SOCRESERVE
        assert secondary.state is DeviceState.SOCRESERVE

        routing_no_margin = manager._power_routing_snapshot(
            primary,
            primary_aware=True,
            pv_charge_first=True,
            p1=0,
        )
        assert routing_no_margin.route(primary).pv_charge_first is False
        assert routing_no_margin.route(secondary).pv_charge_first is False

        local_charge_no_margin = routing_no_margin.local_charge_summary(primary, include_charge_first_home=True)
        assert local_charge_no_margin.active_pv_charge_first_home == 0
        assert local_charge_no_margin.active_non_primary_empty_chargeable == 0

    @pytest.mark.parametrize(
        ("level", "reserve", "margin", "recovery_active", "state", "expected"),
        [
            (5, 10, 0, False, DeviceState.SOCEMPTY, False),
            (12, 10, 5, False, DeviceState.SOCSAFETYMARGIN, False),
            (15, 20, 0, False, DeviceState.SOCRESERVE, False),
            (15, 10, 0, True, DeviceState.RESERVE_RECOVERY, False),
            (50, 10, 0, False, DeviceState.INACTIVE, True),
        ],
    )
    async def test_has_active_local_input_source_rejects_all_low_soc_states(
        self, hass, level, reserve, margin, recovery_active, state, expected
    ):
        """Active local input source should reject all low-SoC states but accept normal states."""
        device = make_device(
            hass,
            device_id=f"input-dev-{state.name.lower()}",
            level=level,
            min_soc=10,
            reserve=reserve,
            ac_mode=AcMode.INPUT,
            home_input=200,
            battery_input=200,
        )
        device.solarInput.update_value(200)
        device.pwr_produced = -200
        if margin > 0:
            device.set_min_soc_safety_margin(margin)
        if recovery_active:
            device.set_discharge_recovery_margin(10)
            device.discharge_recovery_active = True
            device.refresh_discharge_state()
        else:
            device.update_device_state()

        assert device.state is state

        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            min_soc_safety_margin=margin,
        )
        routing = manager._power_routing_snapshot(device, primary_aware=True, pv_charge_first=False, p1=0)

        assert routing.has_active_local_input_source() is expected

    @pytest.mark.parametrize(
        ("level", "state", "expected_capacity"),
        [
            pytest.param(10, DeviceState.SOCRESERVE, 52, id="reserve-replaces-secondary-output"),
            pytest.param(5, DeviceState.SOCEMPTY, 0, id="empty-keeps-pv-local"),
        ],
    )
    async def test_low_soc_primary_replacement_capacity_uses_1106_export_pattern(
        self,
        hass,
        level,
        state,
        expected_capacity,
    ):
        """Unused primary PV from the 11:00:08 pattern is usable only after reserve recovery."""
        primary = make_device(
            hass,
            device_id=f"primary-1106-{state.value}",
            device_name=f"primary 1106 {state.value}",
            level=level,
            min_soc=5,
            reserve=10,
            ac_mode=AcMode.OUTPUT,
            home_output=193,
            battery_input=52,
            input_limit=0,
            output_limit=194,
        )
        primary.solarInput.update_value(245)
        primary.pwr_produced = -245
        primary.update_device_state(None, state.value)
        secondary = make_device(
            hass,
            device_id=f"secondary-1106-{state.value}",
            device_name=f"secondary 1106 {state.value}",
            level=40,
            min_soc=5,
            reserve=10,
            ac_mode=AcMode.OUTPUT,
            home_output=419,
            battery_output=214,
            input_limit=0,
            output_limit=205,
        )
        secondary.solarInput.update_value(205)
        secondary.pwr_produced = -205
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            discharge_devices=(primary, secondary),
        )
        routing = manager._power_routing_snapshot(primary, primary_aware=True)

        assert routing.selected_primary_output_replacement_capacity == expected_capacity

    async def test_uses_bypass_when_a_full_sf800_pro_is_reduced_to_zero(self, hass):
        """A full SF800 Pro should switch to bypass instead of receiving a zero-watt discharge command."""
        manager = make_manager(hass)
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro",
            device_name="sf800 pro",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_input=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_bypass = AsyncMock(return_value=0)
        device.power_discharge = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        device.power_bypass.assert_awaited_once()
        device.power_discharge.assert_not_called()

    async def test_does_not_send_another_bypass_command_when_a_full_sf800_pro_is_already_in_bypass(self, hass):
        """A full SF800 Pro already reporting pass on should not receive another bypass command for a zero target."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-already-bypassing",
            device_name="sf800 pro already bypassing",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_input=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.byPass.update_value(1)
        device.power_get = AsyncMock(return_value=True)
        device.power_bypass = AsyncMock(return_value=0)
        device.power_discharge = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        device.power_bypass.assert_not_awaited()
        device.power_discharge.assert_not_called()

    async def test_power_charge_skips_devices_that_are_already_in_bypass(self, hass):
        """Charging should not stop a device that is already reporting bypass on."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-charge-bypass",
            device_name="sf800 pro charge bypass",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_input=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
        )
        device.byPass.update_value(1)
        device.homeOutput.update_value(100)
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        device.power_discharge.assert_not_awaited()

    async def test_uses_bypass_when_a_full_non_primary_sf800_pro_is_reduced_to_zero(self, hass):
        """A full non-primary SF800 Pro should also switch to bypass when the selected primary covers the full discharge request."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-bypass-target-covered",
            device_name="sf800 pro primary bypass target covered",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-full-zero-target",
            device_name="sf800 pro secondary full zero target",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=10,
            battery_output=10,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(return_value=0)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert secondary.state is DeviceState.SOCFULL
        primary.power_discharge.assert_awaited_once_with(210)
        secondary.power_bypass.assert_awaited_once()
        secondary.power_discharge.assert_not_awaited()

    async def test_prefers_the_selected_primary_for_battery_remainder_when_both_devices_already_feed_home(self, hass):
        """A primary already passing through solar should still take the battery-backed remainder."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-bypass-remainder",
            device_name="sf800 pro primary bypass remainder",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=99,
            home_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-battery-remainder",
            device_name="sf800 pro secondary battery remainder",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=70,
            max_cell_voltage=3.54,
        )
        FuseGroup("group3600", 3600, primary.charge_limit or -1000, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.byPass.update_value(1)
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        assert secondary.state is DeviceState.SOCNEARLYFULL
        primary.power_discharge.assert_awaited_once_with(170)
        secondary.power_discharge.assert_awaited_once_with(30)
        primary.power_bypass.assert_not_awaited()
        secondary.power_bypass.assert_not_awaited()

    async def test_prefers_the_selected_primary_for_battery_remainder_when_it_is_99_percent_and_already_bypassing(
        self,
        hass,
    ):
        """A non-full primary already reporting bypass should still take the battery-backed remainder."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-99-bypass-remainder",
            device_name="sf800 pro primary 99 bypass remainder",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            max_cell_voltage=3.54,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-99-battery-remainder",
            device_name="sf800 pro secondary 99 battery remainder",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=70,
            max_cell_voltage=3.54,
        )
        FuseGroup("group3600-bypass99", 3600, primary.charge_limit or -1000, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.byPass.update_value(1)
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        assert secondary.state is DeviceState.SOCNEARLYFULL
        primary.power_discharge.assert_awaited_once_with(170)
        secondary.power_discharge.assert_awaited_once_with(30)
        primary.power_bypass.assert_not_awaited()
        secondary.power_bypass.assert_not_awaited()

    async def test_keeps_a_recovering_secondary_out_of_discharge(self, hass):
        """A recovering secondary should not be used for battery discharge while a healthy primary can cover the load."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary",
            device_name="sf800 pro primary",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary",
            device_name="sf800 pro secondary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=10,
            battery_output=10,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -10, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        assert secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(100)
        secondary.power_discharge.assert_awaited_once_with(0)
        secondary.power_bypass.assert_not_awaited()

    async def test_recovering_secondary_reroutes_local_solar_to_home_during_positive_demand(self, hass):
        """A recovering secondary should still contribute its local PV to home demand in discharge mode."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-recovery-home-load",
            device_name="sf800 pro primary recovery home load",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=5,
            soc_set=100,
            home_output=800,
            battery_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-recovery-home-load",
            device_name="sf800 pro secondary recovery home load",
            product_model="SolarFlow 800 Pro",
            level=6,
            min_soc=5,
            reserve=5,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=125,
            output_limit=0,
            home_input=125,
            battery_input=250,
        )
        FuseGroup("group3600", 3600, primary.charge_limit or -1000, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 1000, datetime.now())

        assert secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(800)
        secondary.power_discharge.assert_awaited_once_with(125)
        secondary.power_charge.assert_not_awaited()
        secondary.power_bypass.assert_not_awaited()

    async def test_routes_discharge_remainder_away_from_a_recovering_primary(self, hass):
        """If the selected primary is still recovering, the remaining discharge load should stay on the non-recovering device."""
        first = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-first",
            device_name="sf800 pro first",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=255,
            max_cell_voltage=3.54,
        )
        second = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-second",
            device_name="sf800 pro second",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        manager = make_manager(
            hass,
            devices=(first, second),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=second.deviceId,
        )
        first.power_get = AsyncMock(return_value=True)
        second.power_get = AsyncMock(return_value=True)
        first.power_discharge = AsyncMock(side_effect=lambda power: power)
        second.power_discharge = AsyncMock(side_effect=lambda power: power)
        first.power_bypass = AsyncMock(return_value=0)
        second.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 81, datetime.now())

        assert first.state is DeviceState.SOCNEARLYFULL
        assert second.state is DeviceState.RESERVE_RECOVERY
        first.power_discharge.assert_awaited_once_with(336)
        second.power_discharge.assert_not_awaited()
        second.power_bypass.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_transfers_discharge_to_the_secondary_after_the_primary_becomes_empty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        """Once the selected primary is empty, the secondary should take over the discharge load."""
        first = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-first-empty-primary",
            device_name="sf800 pro first empty primary",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        second = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-second-empty-primary",
            device_name="sf800 pro second empty primary",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=255,
            max_cell_voltage=3.54,
        )
        manager = make_manager(
            hass,
            devices=(first, second),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=first.deviceId,
        )
        first.power_get = AsyncMock(return_value=True)
        second.power_get = AsyncMock(return_value=True)
        first.power_discharge = AsyncMock(side_effect=lambda power: power)
        second.power_discharge = AsyncMock(side_effect=lambda power: power)
        first.power_bypass = AsyncMock(return_value=0)
        second.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 81, datetime.now())

        assert first.state is low_soc_state
        assert second.state is DeviceState.SOCNEARLYFULL
        first.power_discharge.assert_not_awaited()
        second.power_discharge.assert_awaited_once_with(336)
        first.power_bypass.assert_not_awaited()

    async def test_spills_discharge_remainder_to_the_secondary_when_the_primary_hits_its_limit(self, hass):
        """
        When demand exceeds the selected primary's discharge limit, the secondary should immediately take the battery-backed remainder.

        The encoded example has the primary already at its limit and another chunk of demand
        arriving on top, so the secondary must absorb the remainder in the same cycle.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-1200w",
            device_name="sf800 pro primary 1200w",
            product_model="SolarFlow 800 Pro",
            level=90,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=800,
            battery_output=800,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-1200w",
            device_name="sf800 pro secondary 1200w",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 400, datetime.now())

        primary.power_discharge.assert_awaited_once_with(800)
        secondary.power_discharge.assert_awaited_once_with(400)

    async def test_passes_current_solar_through_to_the_home_before_other_routing(self, hass):
        """Current solar should be passed through to home demand before the manager does other battery routing."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-pass-through",
            device_name="sf800 pro pass through",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert device.state is DeviceState.SOCFULL
        device.power_discharge.assert_awaited_once_with(200)

    async def test_spends_primary_solar_before_secondary_solar_before_primary_battery(self, hass):
        """
        The selected primary's produced solar should be spent before secondary produced solar.

        With 400W of remaining home demand, the manager should first spend the primary's 350W of PV
        and only then use 50W from the secondary's available PV.
        """
        system_1 = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-solar-pass-through-701",
            device_name="sf800 pro secondary solar pass through",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=70,
        )
        system_2_primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-solar-plus-discharge-702",
            device_name="sf800 pro primary solar plus discharge",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=350,
        )
        system_1.name = "secondary solar 701"
        system_2_primary.name = "primary solar 702"
        manager = make_manager(
            hass,
            devices=(system_1, system_2_primary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=system_2_primary.deviceId,
        )
        system_1.power_get = AsyncMock(return_value=True)
        system_2_primary.power_get = AsyncMock(return_value=True)
        system_1.power_discharge = AsyncMock(side_effect=lambda power: power)
        system_2_primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 400, datetime.now())

        system_1.power_discharge.assert_awaited_once_with(50)
        system_2_primary.power_discharge.assert_awaited_once_with(350)

    async def test_spends_secondary_solar_before_spilling_true_battery_remainder(self, hass):
        """
        Both produced solar sources should be consumed before any true battery spill is used.

        The selected primary still carries as much of the remainder as it can before a
        separate secondary battery receives the final spill remainder.
        """
        secondary_solar = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-produced-703",
            device_name="sf800 pro secondary produced spill",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=70,
        )
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-produced-704",
            device_name="sf800 pro primary produced spill",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=350,
        )
        spill_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-spill-705",
            device_name="sf800 pro secondary spill target",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        secondary_solar.name = "secondary produced 703"
        primary.name = "primary produced 704"
        spill_secondary.name = "spill secondary 705"
        manager = make_manager(
            hass,
            devices=(secondary_solar, primary, spill_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        secondary_solar.power_get = AsyncMock(return_value=True)
        primary.power_get = AsyncMock(return_value=True)
        spill_secondary.power_get = AsyncMock(return_value=True)
        secondary_solar.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        spill_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 700, datetime.now())

        secondary_solar.power_discharge.assert_awaited_once_with(70)
        primary.power_discharge.assert_awaited_once_with(800)
        spill_secondary.power_discharge.assert_awaited_once_with(30)

    async def test_two_system_demand_prefers_primary_battery_before_secondary_battery_when_no_solar_is_available(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-no-solar-both-batteries",
            device_name="sf800 pro primary no solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-no-solar-both-batteries",
            device_name="sf800 pro secondary no solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    async def test_two_system_demand_uses_primary_solar_before_any_secondary_contribution_when_only_primary_has_solar(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-solar-both-batteries",
            device_name="sf800 pro primary primary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-solar-both-batteries",
            device_name="sf800 pro secondary primary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    async def test_two_system_demand_uses_idle_secondary_solar_before_secondary_battery(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-secondary-solar-both-batteries",
            device_name="sf800 pro primary secondary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-secondary-solar-both-batteries",
            device_name="sf800 pro secondary secondary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(100)
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    async def test_two_system_demand_uses_primary_solar_then_secondary_solar_when_both_batteries_are_available(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar-both-batteries",
            device_name="sf800 pro primary both solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar-both-batteries",
            device_name="sf800 pro secondary both solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_primary_battery_only_when_secondary_battery_is_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-no-solar-primary-battery-only",
            device_name="sf800 pro primary no solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-no-solar-primary-battery-only",
            device_name="sf800 pro secondary no solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_rolls_primary_solar_into_primary_battery_when_secondary_battery_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-solar-primary-battery-only",
            device_name="sf800 pro primary primary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-solar-primary-battery-only",
            device_name="sf800 pro secondary primary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_secondary_solar_but_not_secondary_battery_when_only_primary_battery_is_available(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-secondary-solar-primary-battery-only",
            device_name="sf800 pro primary secondary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-secondary-solar-primary-battery-only",
            device_name="sf800 pro secondary secondary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(100)
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_keeps_secondary_battery_unavailable_even_when_both_systems_have_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar-primary-battery-only",
            device_name="sf800 pro primary both solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar-primary-battery-only",
            device_name="sf800 pro secondary both solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_secondary_battery_only_when_primary_battery_is_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-no-solar-secondary-battery-only",
            device_name="sf800 pro primary no solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-no-solar-secondary-battery-only",
            device_name="sf800 pro secondary no solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_primary_solar_before_secondary_battery_when_primary_battery_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-solar-secondary-battery-only",
            device_name="sf800 pro primary primary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-solar-secondary-battery-only",
            device_name="sf800 pro secondary primary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 500, datetime.now())

        assert primary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_only_idle_secondary_solar_when_primary_battery_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-secondary-solar-secondary-battery-only",
            device_name="sf800 pro primary secondary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-secondary-solar-secondary-battery-only",
            device_name="sf800 pro secondary secondary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_primary_solar_then_secondary_solar_before_secondary_battery_when_primary_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar-secondary-battery-only",
            device_name="sf800 pro primary both solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar-secondary-battery-only",
            device_name="sf800 pro secondary both solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_has_no_available_source_when_both_batteries_are_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-no-solar-no-batteries",
            device_name="sf800 pro primary no solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-no-solar-no-batteries",
            device_name="sf800 pro secondary no solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_only_primary_solar_when_both_batteries_are_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-solar-no-batteries",
            device_name="sf800 pro primary primary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-solar-no-batteries",
            device_name="sf800 pro secondary primary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_only_secondary_solar_when_both_batteries_are_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-secondary-solar-no-batteries",
            device_name="sf800 pro primary secondary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-secondary-solar-no-batteries",
            device_name="sf800 pro secondary secondary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_demand_uses_both_solar_sources_when_both_batteries_are_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar-no-batteries",
            device_name="sf800 pro primary both solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar-no-batteries",
            device_name="sf800 pro secondary both solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    async def test_two_system_solar_charges_empty_secondary_when_on_discharge_path_and_all_solar_goes_to_home(
        self,
        hass,
    ):
        """
        Secondary at low SoC that has all its solar passing to home should stop home output for recovery.

        This covers the case where the secondary was previously on a discharge path
        (homeOutput > 0) and its solar exactly matches homeOutput (charge_surplus == 0).
        The manager must redirect that solar into the secondary battery without requesting AC input.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-empty-secondary-solar-charges",
            device_name="sf800 pro primary empty secondary solar charges",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-empty-secondary-solar-charges",
            device_name="sf800 pro secondary empty secondary solar charges",
            product_model="SolarFlow 800 Pro",
            level=5,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=300,  # all solar passing to home from previous discharge path
        )
        # secondary: pwr_produced = min(0, 0+0-0-300) = -300 (300 W solar → home)
        # charge_surplus = max(0, 300 - 300) = 0  (no leftover solar beyond homeOutput)
        # chargeable_produced_home = 300  (solar can be redirected to battery)
        assert secondary.state is DeviceState.SOCEMPTY

        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda p: p)
        secondary.power_charge = AsyncMock(side_effect=lambda p: p)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        # p1 = -200: secondary is exporting 300 W to home, home only needs 100 W
        await _run_prepared_power_routing(manager, -200, datetime.now())

        secondary.power_charge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(0)

    async def test_socempty_secondary_local_pv_only_uses_zero_output_not_ac_input(self, hass):
        """SOCEMPTY local PV recovery must not be translated into active AC input."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-1000-primary",
            device_name="sf800 pro 1000 primary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=194,
            battery_input=3,
            output_limit=195,
        )
        primary.solarInput.update_value(197)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-1000-secondary",
            device_name="sf800 pro 1000 secondary",
            product_model="SolarFlow 800 Pro",
            level=5,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=107,
            battery_input=47,
            output_limit=108,
        )
        secondary.solarInput.update_value(154)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda p: p)
        secondary.power_charge = AsyncMock(side_effect=lambda p: p)
        primary.power_discharge = AsyncMock(side_effect=lambda p: p)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        await _run_prepared_power_routing(manager, -7, datetime.now())

        assert secondary.state is DeviceState.SOCEMPTY
        secondary.power_charge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(0)

    async def test_two_system_solar_at_reserve_keeps_secondary_pv_on_home_when_household_uses_it(self, hass):
        """A secondary in reserve should keep normal household-load-first PV routing."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-reserve-secondary-solar-home",
            device_name="sf800 pro primary reserve secondary solar home",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-reserve-secondary-solar-home",
            device_name="sf800 pro secondary reserve secondary solar home",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=300,
        )
        assert secondary.state is DeviceState.SOCRESERVE

        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        secondary.power_charge = AsyncMock(side_effect=lambda p: p)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        secondary.power_discharge.assert_awaited_once_with(100)
        secondary.power_charge.assert_not_awaited()

    async def test_two_system_active_demand_prefers_primary_battery_before_secondary_battery_when_no_solar_is_available(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-no-solar-both-batteries",
            device_name="sf800 pro active primary no solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-no-solar-both-batteries",
            device_name="sf800 pro active secondary no solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(300)
        assert secondary.power_discharge.await_args_list[-1] == call(0)

    async def test_two_system_active_demand_uses_primary_solar_before_any_secondary_contribution_when_only_primary_has_solar(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-solar-both-batteries",
            device_name="sf800 pro active primary primary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-solar-both-batteries",
            device_name="sf800 pro active secondary primary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(300)
        assert secondary.power_discharge.await_args_list[-1] == call(0)

    async def test_two_system_active_demand_uses_secondary_solar_before_secondary_battery(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-secondary-solar-both-batteries",
            device_name="sf800 pro active primary secondary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-secondary-solar-both-batteries",
            device_name="sf800 pro active secondary secondary solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(100)
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    async def test_two_system_active_demand_uses_primary_solar_then_secondary_solar_when_both_batteries_are_available(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-both-solar-both-batteries",
            device_name="sf800 pro active primary both solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-both-solar-both-batteries",
            device_name="sf800 pro active secondary both solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    async def test_two_system_active_demand_keeps_current_secondary_solar_pass_through_before_extra_primary_pv(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-asymmetric-solar-both-batteries",
            device_name="sf800 pro active primary asymmetric solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=500,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-asymmetric-solar-both-batteries",
            device_name="sf800 pro active secondary asymmetric solar both batteries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert primary.power_discharge.await_args_list[-1] == call(300)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    async def test_active_asymmetric_solar_follow_on_zero_p1_cycle_stays_on_discharge_path(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-asymmetric-solar-follow-on",
            device_name="sf800 pro active primary asymmetric solar follow on",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=500,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-asymmetric-solar-follow-on",
            device_name="sf800 pro active secondary asymmetric solar follow on",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 0, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.home_output_budget == 200
        assert not intent.route_input

    async def test_active_asymmetric_solar_follow_on_zero_p1_cycle_does_not_zero_both_and_start_charging(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-asymmetric-solar-no-charge",
            device_name="sf800 pro active primary asymmetric solar no charge",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=500,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-asymmetric-solar-no-charge",
            device_name="sf800 pro active secondary asymmetric solar no charge",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        assert primary.power_discharge.await_args_list[-1] == call(100)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    async def test_primary_only_follow_on_zero_p1_cycle_stays_on_discharge_path(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-only-follow-on",
            device_name="sf800 pro active primary primary only follow on",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
            battery_output=0,
            battery_input=150,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-only-follow-on",
            device_name="sf800 pro active secondary primary only follow on",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 0, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.home_output_budget == 250
        assert not intent.route_input

    async def test_primary_only_follow_on_false_negative_p1_cycle_stays_on_discharge_path(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-only-false-negative-follow-on",
            device_name="sf800 pro active primary primary only false negative follow on",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
            battery_output=0,
            battery_input=150,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-only-false-negative-follow-on",
            device_name="sf800 pro active secondary primary only false negative follow on",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -250, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.home_output_budget == 250
        assert not intent.route_input

    async def test_primary_only_follow_on_false_negative_p1_cycle_enters_charge_only_after_debounce_window(self, hass):
        start = datetime.now()
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-only-false-negative-debounce",
            device_name="sf800 pro active primary primary only false negative debounce",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
            battery_output=0,
            battery_input=150,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-only-false-negative-debounce",
            device_name="sf800 pro active secondary primary only false negative debounce",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -250, start)

        manager._reset_power_distribution_state()

        await _run_prepared_power_routing(manager, -250, start + timedelta(seconds=SmartMode.TIMEZERO - 1))

        manager._reset_power_distribution_state()

        await _run_prepared_power_routing(manager, -250, start + timedelta(seconds=SmartMode.TIMEZERO))

        intents = [await_args.args[0] for await_args in _execute_mock(manager).await_args_list]
        assert [(intent.route_input, intent.home_output_budget, intent.input_budget) for intent in intents] == [
            (False, 250, 0),
            (False, 250, 0),
            (True, 0, -500),
        ]

    async def test_two_system_follow_on_cycle_keeps_primary_solar_serving_home_when_primary_alone_covers_demand(
        self,
        hass,
    ):
        initial_primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-only-initial",
            device_name="sf800 pro primary primary only initial",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=400,
        )
        initial_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-only-initial",
            device_name="sf800 pro secondary primary only initial",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=100,
        )
        initial_manager = make_manager(
            hass,
            devices=(initial_primary, initial_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=initial_primary.deviceId,
        )
        initial_primary.power_get = AsyncMock(return_value=True)
        initial_secondary.power_get = AsyncMock(return_value=True)
        initial_primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        initial_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(initial_manager, 250, datetime.now())

        assert initial_primary.power_discharge.await_args_list[-1] == call(250)
        assert initial_secondary.power_discharge.await_args_list[-1] == call(0)

        follow_on_primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-only-follow-on",
            device_name="sf800 pro primary primary only follow on",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
            battery_output=0,
            battery_input=150,
        )
        follow_on_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-only-follow-on",
            device_name="sf800 pro secondary primary only follow on",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=100,
        )
        follow_on_manager = make_manager(
            hass,
            devices=(follow_on_primary, follow_on_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=follow_on_primary.deviceId,
        )
        follow_on_primary.power_get = AsyncMock(return_value=True)
        follow_on_secondary.power_get = AsyncMock(return_value=True)
        follow_on_primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        follow_on_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        follow_on_primary.power_charge = AsyncMock(side_effect=lambda power: power)
        follow_on_secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(follow_on_manager, 0, datetime.now())

        follow_on_primary.power_charge.assert_not_awaited()
        follow_on_secondary.power_charge.assert_not_awaited()
        assert follow_on_primary.power_discharge.await_args_list[-1] == call(250)
        assert follow_on_secondary.power_discharge.await_args_list[-1] == call(0)

    async def test_two_system_false_negative_follow_on_cycle_keeps_primary_solar_serving_home_when_primary_alone_covers_demand(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-primary-only-false-negative-cycle",
            device_name="sf800 pro primary primary only false negative cycle",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
            battery_output=0,
            battery_input=150,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-primary-only-false-negative-cycle",
            device_name="sf800 pro secondary primary only false negative cycle",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -250, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        assert primary.power_discharge.await_args_list[-1] == call(250)
        assert secondary.power_discharge.await_args_list[-1] == call(0)

    async def test_two_system_follow_on_cycle_keeps_secondary_surplus_off_primary_when_both_pv_are_needed(self, hass):
        initial_primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-needed-initial",
            device_name="sf800 pro primary both needed initial",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=150,
        )
        initial_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-needed-initial",
            device_name="sf800 pro secondary both needed initial",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=100,
        )
        initial_manager = make_manager(
            hass,
            devices=(initial_primary, initial_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=initial_primary.deviceId,
        )
        initial_primary.power_get = AsyncMock(return_value=True)
        initial_secondary.power_get = AsyncMock(return_value=True)
        initial_primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        initial_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(initial_manager, 200, datetime.now())

        assert initial_primary.power_discharge.await_args_list[-1] == call(150)
        assert initial_secondary.power_discharge.await_args_list[-1] == call(50)

        follow_on_primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-needed-follow-on",
            device_name="sf800 pro primary both needed follow on",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=150,
            battery_output=0,
            battery_input=0,
        )
        follow_on_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-needed-follow-on",
            device_name="sf800 pro secondary both needed follow on",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=50,
            battery_output=0,
            battery_input=50,
        )
        follow_on_manager = make_manager(
            hass,
            devices=(follow_on_primary, follow_on_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=follow_on_primary.deviceId,
        )
        follow_on_primary.power_get = AsyncMock(return_value=True)
        follow_on_secondary.power_get = AsyncMock(return_value=True)
        follow_on_primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        follow_on_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        follow_on_primary.power_charge = AsyncMock(side_effect=lambda power: power)
        follow_on_secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(follow_on_manager, 0, datetime.now())

        follow_on_primary.power_charge.assert_not_awaited()
        follow_on_secondary.power_charge.assert_not_awaited()
        assert follow_on_primary.power_discharge.await_args_list[-1] == call(150)
        assert follow_on_secondary.power_discharge.await_args_list[-1] == call(50)

    async def test_two_system_false_negative_follow_on_cycle_keeps_both_systems_serving_home_when_both_pv_are_needed(
        self,
        hass,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-needed-false-negative-cycle",
            device_name="sf800 pro primary both needed false negative cycle",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=150,
            battery_output=0,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-needed-false-negative-cycle",
            device_name="sf800 pro secondary both needed false negative cycle",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=50,
            battery_output=0,
            battery_input=50,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        assert primary.power_discharge.await_args_list[-1] == call(150)
        assert secondary.power_discharge.await_args_list[-1] == call(50)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_uses_primary_battery_only_when_secondary_battery_is_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-no-solar-primary-battery-only",
            device_name="sf800 pro active primary no solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-no-solar-primary-battery-only",
            device_name="sf800 pro active secondary no solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_rolls_primary_solar_into_primary_battery_when_secondary_battery_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-solar-primary-battery-only",
            device_name="sf800 pro active primary primary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-solar-primary-battery-only",
            device_name="sf800 pro active secondary primary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_two_system_active_demand_uses_secondary_solar_but_not_secondary_battery_when_only_primary_battery_is_available(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-secondary-solar-primary-battery-only",
            device_name="sf800 pro active primary secondary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-secondary-solar-primary-battery-only",
            device_name="sf800 pro active secondary secondary solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert secondary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_keeps_secondary_battery_unavailable_even_when_both_systems_have_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-both-solar-primary-battery-only",
            device_name="sf800 pro active primary both solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-both-solar-primary-battery-only",
            device_name="sf800 pro active secondary both solar primary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_uses_secondary_battery_only_when_primary_battery_is_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-no-solar-secondary-battery-only",
            device_name="sf800 pro active primary no solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-no-solar-secondary-battery-only",
            device_name="sf800 pro active secondary no solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert primary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_two_system_active_demand_uses_primary_solar_before_secondary_battery_when_primary_battery_is_in_reserve(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-solar-secondary-battery-only",
            device_name="sf800 pro active primary primary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-solar-secondary-battery-only",
            device_name="sf800 pro active secondary primary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        assert secondary.power_discharge.await_args_list[-1] == call(0)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_uses_only_active_secondary_solar_when_primary_battery_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-secondary-solar-secondary-battery-only",
            device_name="sf800 pro active primary secondary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-secondary-solar-secondary-battery-only",
            device_name="sf800 pro active secondary secondary solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert primary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_uses_primary_solar_then_secondary_solar_before_secondary_battery_when_primary_is_socempty(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-both-solar-secondary-battery-only",
            device_name="sf800 pro active primary both solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-both-solar-secondary-battery-only",
            device_name="sf800 pro active secondary both solar secondary battery only",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        assert secondary.power_discharge.await_args_list[-1] == call(200)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_two_system_active_demand_has_no_available_source_when_both_batteries_are_socempty_and_no_solar(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-no-solar-no-batteries",
            device_name="sf800 pro active primary no solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-no-solar-no-batteries",
            device_name="sf800 pro active secondary no solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_two_system_active_demand_uses_only_primary_solar_when_both_batteries_are_in_reserve(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-primary-solar-no-batteries",
            device_name="sf800 pro active primary primary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-primary-solar-no-batteries",
            device_name="sf800 pro active secondary primary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(300)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_two_system_active_demand_uses_only_secondary_solar_when_both_batteries_are_in_reserve(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-secondary-solar-no-batteries",
            device_name="sf800 pro active primary secondary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-secondary-solar-no-batteries",
            device_name="sf800 pro active secondary secondary solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        primary.power_discharge.assert_not_awaited()
        assert secondary.power_discharge.await_args_list[-1] == call(300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_two_system_active_demand_uses_both_solar_sources_when_both_batteries_are_in_reserve(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-primary-both-solar-no-batteries",
            device_name="sf800 pro active primary both solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-active-secondary-both-solar-no-batteries",
            device_name="sf800 pro active secondary both solar no batteries",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=0,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is low_soc_state
        assert secondary.state is low_soc_state
        assert primary.power_discharge.await_args_list[-1] == call(200)
        assert secondary.power_discharge.await_args_list[-1] == call(100)

    async def test_keeps_threshold_sized_discharge_remainder_off_the_secondary(self, hass):
        """A remainder at the power-start threshold should not fully promote the secondary into discharge allocation."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-50w-remainder",
            device_name="sf800 pro primary 50w remainder",
            product_model="SolarFlow 800 Pro",
            level=90,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=800,
            battery_output=800,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-50w-remainder",
            device_name="sf800 pro secondary 50w remainder",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        primary.power_discharge.assert_awaited_once_with(800)
        secondary.power_discharge.assert_not_awaited()

    async def test_clamps_false_negative_setpoints_created_by_full_device_solar_bypass(self, hass):
        """
        Solar bypass from a full device must not turn a still-positive demand cycle into a false charge setpoint.

        The concrete example would otherwise produce an intermediate negative net setpoint even
        though grid demand remains positive, so the manager must clamp that back to zero.
        """
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-false-negative-clamp",
            device_name="sf800 pro false negative clamp",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert device.state is DeviceState.SOCFULL
        intent = _manager_power_routing_intent(manager)
        assert intent.home_output_budget == 0
        assert not intent.route_input

    async def test_full_primary_stays_in_bypass_when_secondary_pv_covers_demand(self, hass):
        """A full bypassing primary should not get an output limit while secondary PV can cover demand."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-primary-secondary-covers",
            device_name="sf800 pro full primary secondary covers",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=300,
        )
        primary.solarInput.update_value(300)
        primary.byPass.update_value(1)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-pv-covers",
            device_name="sf800 pro secondary pv covers",
            product_model="SolarFlow 800 Pro",
            level=70,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=400,
        )
        secondary.solarInput.update_value(400)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 250, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        primary.power_discharge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(150)
        secondary.power_charge.assert_not_awaited()

    async def test_full_primary_discharges_after_primary_and_secondary_pv_are_exhausted(self, hass):
        """A full primary may discharge only after primary bypass PV and secondary PV cannot cover demand."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-primary-bypass-demand",
            device_name="sf800 pro full primary bypass demand",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=300,
        )
        primary.solarInput.update_value(300)
        primary.byPass.update_value(1)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-pv-demand",
            device_name="sf800 pro secondary pv demand",
            product_model="SolarFlow 800 Pro",
            level=95,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=35,
            output_limit=0,
            battery_input=35,
        )
        secondary.solarInput.update_value(35)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 150, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        secondary.power_charge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(35)
        primary.power_discharge.assert_awaited_once_with(415)
        primary.power_bypass.assert_not_awaited()

    async def test_full_secondary_stays_in_bypass_when_primary_can_cover_demand(self, hass):
        """A full secondary should contribute bypass PV only while the primary can cover the rest."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-charging-primary-covers-full-secondary",
            device_name="sf800 pro charging primary covers full secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=500,
        )
        primary.solarInput.update_value(500)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-secondary-primary-covers",
            device_name="sf800 pro full secondary primary covers",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        secondary.solarInput.update_value(100)
        secondary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 900, datetime.now())

        assert secondary.state is DeviceState.SOCFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(600)
        secondary.power_discharge.assert_not_awaited()
        secondary.power_bypass.assert_not_awaited()

    async def test_full_secondary_discharges_only_after_primary_capacity_is_exhausted(self, hass):
        """A full secondary should get battery output only for demand the primary cannot cover."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-charging-primary-limited-full-secondary",
            device_name="sf800 pro charging primary limited full secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=500,
        )
        primary.solarInput.update_value(500)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-secondary-primary-limited",
            device_name="sf800 pro full secondary primary limited",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        secondary.solarInput.update_value(100)
        secondary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 1400, datetime.now())

        assert secondary.state is DeviceState.SOCFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(800)
        secondary.power_discharge.assert_awaited_once_with(400)
        secondary.power_bypass.assert_not_awaited()

    async def test_keeps_an_existing_charge_ramp_running_through_a_small_positive_p1_swing(self, hass):
        """
        A slight positive p1 swing from command lag must not stop an already-charging device when a full PV device is in bypass.

        The full device still contributes 300W of PV into the home path, while the charging device has already ramped
        to 280W input. A transient +20W p1 reading should therefore continue charging at the remaining -260W target.
        """
        full_device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-pv-bypass",
            device_name="sf800 pro full pv bypass",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=300,
        )
        charging_device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-charging-lagged",
            device_name="sf800 pro charging lagged",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=280,
            output_limit=0,
            home_input=280,
        )
        full_device.fuseGrp.devices = [full_device, charging_device]
        charging_device.fuseGrp = full_device.fuseGrp
        manager = make_manager(
            hass,
            devices=(full_device, charging_device),
            operation=ManagerMode.MATCHING,
            primary_device_id=charging_device.deviceId,
            charge_time=datetime.min,
        )
        full_device.power_get = AsyncMock(return_value=True)
        charging_device.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 20, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.input_budget == -260
        assert intent.route_input

    async def test_charges_only_the_true_surplus_after_home_pass_through(self, hass):
        """Charging should use only the leftover surplus after current solar has already been passed through to the home."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-50w-surplus",
            device_name="sf800 pro primary 50w surplus",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=60,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-50w-surplus",
            device_name="sf800 pro secondary 50w surplus",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-60)

    async def test_recovering_primary_keeps_solar_pass_through_while_the_secondary_covers_battery_remainder(self, hass):
        """A recovering primary may keep current solar pass-through while the secondary covers the battery-backed remainder."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-solar-primary",
            device_name="sf800 pro recovering solar primary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-solar-secondary",
            device_name="sf800 pro recovering solar secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(100)
        secondary.power_discharge.assert_awaited_once_with(300)

    async def test_recovering_primary_and_secondary_solar_both_feed_home_before_secondary_battery_support(self, hass):
        """Produced PV from both the recovering primary and a healthy secondary should be consumed before battery support."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-produced-primary-706",
            device_name="sf800 pro recovering produced primary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
        )
        secondary_solar = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-produced-secondary-707",
            device_name="sf800 pro recovering produced secondary",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=70,
        )
        discharge_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-battery-secondary-708",
            device_name="sf800 pro recovering battery secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        primary.name = "recovering primary 706"
        secondary_solar.name = "secondary solar 707"
        discharge_secondary.name = "battery secondary 708"
        manager = make_manager(
            hass,
            devices=(primary, secondary_solar, discharge_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary_solar.power_get = AsyncMock(return_value=True)
        discharge_secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary_solar.power_discharge = AsyncMock(side_effect=lambda power: power)
        discharge_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(100)
        secondary_solar.power_discharge.assert_awaited_once_with(70)
        discharge_secondary.power_discharge.assert_awaited_once_with(430)

    async def test_single_recovering_primary_keeps_solar_pass_through_without_a_zero_cap(self, hass):
        """A single recovering primary should hold PV pass-through at home demand instead of briefly dropping to zero."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-single-recovering-solar-primary",
            device_name="sf800 pro single recovering solar primary",
            product_model="SolarFlow 800 Pro",
            level=12,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=400,
        )
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(200)

    async def test_recovering_secondary_keeps_current_pv_when_recovering_primary_can_cover_home(self, hass):
        """A recovering secondary's current PV pass-through should stop when primary PV can cover the full load."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-primary-covers-secondary-pv",
            device_name="sf800 pro recovering primary covers secondary pv",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=30,
            battery_input=670,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-secondary-keeps-pv",
            device_name="sf800 pro recovering secondary keeps pv",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=120,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        assert secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(150)
        secondary.power_discharge.assert_awaited_once_with(0)
        secondary.power_bypass.assert_not_awaited()

    async def test_recovering_devices_cap_output_to_pv_and_route_idle_secondary_pv_to_home(self, hass):
        """Both devices recovering with limited primary PV should cap to PV only and redirect secondary PV to home."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-low-pv-primary",
            device_name="sf800 pro recovering low pv primary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=150,
            battery_output=120,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-idle-pv-secondary",
            device_name="sf800 pro recovering idle pv secondary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=60,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        assert secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(30)
        secondary.power_discharge.assert_awaited_once_with(60)
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()

    async def test_recovering_primary_keeps_solar_pass_through_even_with_a_healthy_secondary(self, hass):
        """A healthy secondary should not replace current PV pass-through from a recovering primary."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-solar-primary-with-secondary",
            device_name="sf800 pro recovering solar primary with secondary",
            product_model="SolarFlow 800 Pro",
            level=12,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=400,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-healthy-secondary-for-recovering-primary",
            device_name="sf800 pro healthy secondary for recovering primary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        primary.power_discharge.assert_awaited_once_with(200)
        secondary.power_discharge.assert_not_awaited()

    async def test_routes_surplus_from_a_full_primary_to_the_secondary_in_bypass_mode(self, hass):
        """
        Surplus solar from a full selected primary should put it into bypass and route the remainder into charging the secondary.

        The encoded telemetry derives local production and home demand that leave a net surplus,
        so the primary should switch into AC input passthrough while the secondary absorbs the PV remainder.
        """
        first = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-first-solar-surplus",
            device_name="sf800 pro first solar surplus",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        second = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-second-solar-surplus",
            device_name="sf800 pro second solar surplus",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(first, second),
            operation=ManagerMode.MATCHING,
            primary_device_id=first.deviceId,
            charge_time=datetime.min,
        )
        first.power_get = AsyncMock(return_value=True)
        second.power_get = AsyncMock(return_value=True)
        first.power_bypass = AsyncMock(return_value=0)
        first.power_charge = AsyncMock(side_effect=lambda power: power)
        second.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert first.state is DeviceState.SOCFULL
        assert second.state is DeviceState.INACTIVE
        first.power_bypass.assert_awaited_once()
        first.power_charge.assert_not_awaited()
        second.power_charge.assert_awaited_once_with(-300)

    async def test_routes_surplus_from_a_full_primary_to_the_secondary_during_charge_holdoff(self, hass):
        """A full selected primary should still hand surplus to a secondary in the same cycle while charge holdoff is active."""
        first = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-first-solar-surplus-holdoff",
            device_name="sf800 pro first solar surplus holdoff",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        second = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-second-solar-surplus-holdoff",
            device_name="sf800 pro second solar surplus holdoff",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(first, second),
            operation=ManagerMode.MATCHING,
            primary_device_id=first.deviceId,
        )
        first.power_get = AsyncMock(return_value=True)
        second.power_get = AsyncMock(return_value=True)
        first.power_bypass = AsyncMock(return_value=0)
        first.power_charge = AsyncMock(side_effect=lambda power: power)
        second.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert first.state is DeviceState.SOCFULL
        first.power_bypass.assert_awaited_once()
        first.power_charge.assert_not_awaited()
        second.power_charge.assert_awaited_once_with(-300)

    async def test_charges_the_secondary_only_with_true_net_surplus_when_both_devices_have_solar(self, hass):
        """
        When both devices have solar, charging should use only the true net surplus after local demand is covered.

        The encoded example includes production on both devices and local demand on one of them,
        so the secondary should receive only the surplus left after pass-through is accounted for.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar",
            device_name="sf800 pro primary both solar",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar",
            device_name="sf800 pro secondary both solar",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-400)

    async def test_charges_the_secondary_only_with_true_net_surplus_during_charge_holdoff(self, hass):
        """A full selected primary should preserve true net surplus for the secondary even before charge holdoff expires."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-both-solar-holdoff",
            device_name="sf800 pro primary both solar holdoff",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-both-solar-holdoff",
            device_name="sf800 pro secondary both solar holdoff",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_bypass = AsyncMock(return_value=0)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_bypass.assert_awaited_once()
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-400)

    async def test_keeps_secondary_local_surplus_out_of_primary_charge_priority(self, hass):
        """
        When both devices have PV surplus, the selected primary must not absorb the secondary's own local surplus.

        With 450W on the primary and 100W on the secondary, 200W should be served from the primary,
        leaving 250W to charge there and 100W to charge on the secondary.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-split-surplus",
            device_name="sf800 pro primary split surplus",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_output=200,
            battery_input=250,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-split-surplus",
            device_name="sf800 pro secondary split surplus",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(-250)
        secondary.power_charge.assert_awaited_once_with(-100)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_keeps_small_secondary_local_surplus_out_of_primary_charge_priority(self, hass):
        """
        When the primary fully consumes its own PV for the home, only the secondary's leftover PV may charge.

        With 150W served from the primary and 50W served from the secondary, only the secondary's remaining
        50W surplus should be charged. The selected primary must not absorb that secondary-local surplus.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-small-split-surplus",
            device_name="sf800 pro primary small split surplus",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=150,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-small-split-surplus",
            device_name="sf800 pro secondary small split surplus",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=50,
            battery_input=50,
            ac_mode=AcMode.INPUT,
            input_limit=50,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-50)
        primary.power_discharge.assert_awaited_once_with(150)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(
        ("primary_level", "expected_primary_state"),
        [
            (50, DeviceState.INACTIVE),
            (10, DeviceState.SOCRESERVE),
        ],
    )
    async def test_near_zero_surplus_keeps_primary_pv_on_home_while_secondary_charges_locally(
        self,
        hass,
        primary_level,
        expected_primary_state,
    ):
        """A small export trims primary output without moving home-serving primary PV into primary charging."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-primary-near-zero-home-floor-{expected_primary_state.name.lower()}",
            device_name=f"sf800 pro primary near zero home floor {expected_primary_state.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=primary_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-near-zero-local-charge",
            device_name="sf800 pro secondary near zero local charge",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=20,
            battery_input=20,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -20, datetime.now())
        manager._reset_power_distribution_state()
        await _run_prepared_power_routing(manager, -20, datetime.now())

        assert primary.state is expected_primary_state
        primary.power_charge.assert_not_awaited()
        assert secondary.power_charge.await_args_list == [call(-20), call(-20)]
        assert primary.power_discharge.await_args_list == [call(230), call(230)]
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("p1", "expected_primary", "expected_secondary"), [(0, 100, 50), (-30, 100, 20)])
    async def test_zero_or_export_does_not_grow_selected_primary_output(
        self,
        hass,
        p1,
        expected_primary,
        expected_secondary,
    ):
        """At zero/export, selected-primary charging PV should not grow output to replace battery output."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-primary-no-export-growth-{p1}",
            device_name=f"sf800 pro primary no export growth {p1}",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_input=200,
        )
        primary.solarInput.update_value(300)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-secondary-no-export-growth-{p1}",
            device_name=f"sf800 pro secondary no export growth {p1}",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=50,
            battery_output=50,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, p1, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(expected_primary)
        secondary.power_discharge.assert_awaited_once_with(expected_secondary)

    async def test_positive_import_may_grow_selected_primary_output(self, hass):
        """Positive import may still increase selected-primary PV output to cover real demand."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-positive-import-growth",
            device_name="sf800 pro primary positive import growth",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_input=200,
        )
        primary.solarInput.update_value(300)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-positive-import-growth",
            device_name="sf800 pro secondary positive import growth",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=50,
            battery_output=50,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 40, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(190)
        secondary.power_discharge.assert_awaited_once_with(0)

    async def test_charge_hysteresis_keeps_secondary_local_pv_when_primary_pv_serves_home(self, hass):
        """Charge hysteresis must not block secondary local PV while small export trims primary output."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-hysteresis-home-floor",
            device_name="sf800 pro primary hysteresis home floor",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-hysteresis-local-charge",
            device_name="sf800 pro secondary hysteresis local charge",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=20,
            battery_input=20,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -20, datetime.now())

        assert primary.state is DeviceState.INACTIVE
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-20)
        primary.power_discharge.assert_awaited_once_with(230)
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), PV_HOME_PRIORITY_DEVICE_CASES)
    async def test_reserve_primary_keeps_solar_pass_through_while_the_secondary_covers_battery_remainder(
        self,
        hass,
        low_soc_level,
        low_soc_state,
    ):
        """A reserve primary may still pass through current solar while the secondary covers the battery-backed remainder."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-empty-solar-primary",
            device_name="sf800 pro empty solar primary",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-empty-solar-secondary",
            device_name="sf800 pro empty solar secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is low_soc_state
        primary.power_discharge.assert_awaited_once_with(100)
        secondary.power_discharge.assert_awaited_once_with(300)

    async def test_socempty_primary_redirects_home_pv_to_charging_before_secondary_remainder(self, hass):
        """A SOCEMPTY primary should charge from its own PV before preserving that PV for household load."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-socempty-solar-primary",
            device_name="sf800 pro socempty solar primary",
            product_model="SolarFlow 800 Pro",
            level=5,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-socempty-solar-secondary",
            device_name="sf800 pro socempty solar secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_output=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert primary.state is DeviceState.SOCEMPTY
        primary.power_discharge.assert_awaited_once_with(0)
        primary.power_charge.assert_awaited_once_with(-100)
        secondary.power_charge.assert_not_awaited()

    async def test_socempty_primary_solar_does_not_charge_secondary_during_grid_import(self, hass):
        """
        pv_charge_first must not fire while the house is still importing from the grid.

        When the primary hits SOCEMPTY its solar passthrough is small and the
        house is still drawing from the grid (p1 > 0).  The pv_charge_first
        clamp must not convert the positive demand setpoint into a negative
        charge setpoint, which would flip the secondary (which has its own solar
        surplus) from output into charging mode and worsen the import.
        """
        # Primary: SOCEMPTY, 52 W solar passing straight through to home.
        # ac_mode is OUTPUT (device is in pass-through, not accepting AC input)
        # — this matches the real-world state where the device cannot be switched
        # to input because p1 is positive (house is importing).
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-import-pvcf-primary",
            device_name="sf800 pro import pvcf primary",
            product_model="SolarFlow 800 Pro",
            level=5,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=52,
            battery_input=0,
            battery_output=0,
        )
        # Secondary: healthy level, 317 W solar - 106 W stored as surplus, 211 W
        # serving home.  Before the fix the pv_charge_first clamp would redirect
        # secondary into input mode and consume 52 W of AC to charge primary.
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-import-pvcf-secondary",
            device_name="sf800 pro import pvcf secondary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=211,
            battery_input=106,
            battery_output=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        # House is still importing 300 W from the grid - pv_charge_first must
        # not convert this into a charge setpoint.
        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert primary.state is DeviceState.SOCEMPTY
        # Secondary must never receive a charge command.
        secondary.power_charge.assert_not_awaited()
        # Secondary must keep contributing its home output.
        secondary.power_discharge.assert_awaited()
        assert secondary.power_discharge.call_args_list[-1].args[0] > 0

    @pytest.mark.parametrize(
        ("secondary_level", "expected_state"),
        [
            (13, DeviceState.RESERVE_RECOVERY),
            (5, DeviceState.SOCEMPTY),
            (10, DeviceState.SOCRESERVE),
        ],
    )
    async def test_below_threshold_export_does_not_target_a_blocked_secondary_without_source(
        self,
        hass,
        secondary_level,
        expected_state,
    ):
        """Without source evidence or enough unexplained export, a blocked secondary should not switch to grid input."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-grid-charge-primary-{secondary_level}",
            device_name=f"sf800 pro grid charge primary {secondary_level}",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-grid-charge-secondary-{secondary_level}",
            device_name=f"sf800 pro grid charge secondary {secondary_level}",
            product_model="SolarFlow 800 Pro",
            level=secondary_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -15, datetime.now())

        assert secondary.state is expected_state
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()

    async def test_routes_surplus_charge_to_a_recovering_secondary(self, hass):
        """Surplus charge should be routed to a recovering secondary when the selected primary is already full."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary",
            device_name="sf800 pro primary",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary",
            device_name="sf800 pro secondary",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        assert secondary.state is DeviceState.RESERVE_RECOVERY
        assert secondary.acMode.value == AcMode.OUTPUT
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-300)

    @pytest.mark.parametrize(("low_soc_level", "low_soc_state"), LOW_SOC_DEVICE_CASES)
    async def test_routes_surplus_charge_to_an_empty_secondary(self, hass, low_soc_level, low_soc_state):
        """Surplus charge should be routed to an empty secondary when the selected primary is already full."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-empty",
            device_name="sf800 pro primary empty",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-secondary-empty-{low_soc_state.name.lower()}",
            device_name=f"sf800 pro secondary empty {low_soc_state.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=low_soc_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        assert secondary.state is low_soc_state
        assert secondary.acMode.value == AcMode.OUTPUT
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-300)

    async def test_charges_the_non_full_primary_when_the_secondary_is_already_full(self, hass):
        """A negative setpoint should stay on the selected primary when the full secondary has enough PV source."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charge-target",
            device_name="sf800 pro primary charge target",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-already-full",
            device_name="sf800 pro secondary already full",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        assert primary.state is DeviceState.INACTIVE
        assert secondary.state is DeviceState.SOCFULL
        primary.power_charge.assert_awaited_once_with(-300)
        secondary.power_bypass.assert_awaited_once()
        secondary.power_charge.assert_not_awaited()

    async def test_does_not_start_charging_a_secondary_when_the_primary_is_already_loading(self, hass):
        """An already-loading selected primary should not create phantom leftover surplus for a secondary in the same fuse group."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-already-loading",
            device_name="sf800 pro primary already loading",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-added-to-fuse-group",
            device_name="sf800 pro secondary added to fuse group",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary_power_charge = primary.power_charge
        primary.power_charge = AsyncMock(side_effect=primary_power_charge)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()

    async def test_keeps_secondary_local_pv_on_the_secondary_when_both_devices_are_already_charging(self, hass):
        """Secondary local PV should stay on the secondary when both devices are already on the charge path."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-already-charging",
            device_name="sf800 pro primary already charging",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-already-charging-local-pv",
            device_name="sf800 pro secondary already charging local pv",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-300)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_keeps_secondary_local_pv_on_the_secondary_while_charge_hysteresis_is_active(self, hass):
        """Charge hysteresis must not stop system 2 from keeping its own PV on the charge path."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-hysteresis-charging",
            device_name="sf800 pro primary hysteresis charging",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-hysteresis-local-pv",
            device_name="sf800 pro secondary hysteresis local pv",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-300)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_keeps_output_secondary_home_pv_when_primary_charge_can_absorb_it(self, hass):
        """Output-mode secondary home-serving PV should not switch to input when primary charge can absorb the surplus."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-replaces-secondary-home-pv",
            device_name="sf800 pro primary replaces secondary home pv",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=405,
            output_limit=0,
            home_input=405,
            battery_input=405,
        )
        primary.solarInput.update_value(550)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-home-pv-replaced-by-primary",
            device_name="sf800 pro secondary home pv replaced by primary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=50,
            home_output=50,
        )
        secondary.solarInput.update_value(50)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(-405)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(50)

    async def test_keeps_secondary_home_pv_on_home_when_primary_charge_has_no_pv(self, hass):
        """Home-serving secondary PV should remain protected without selected-primary PV evidence."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-grid-charge-cannot-replace-home-pv",
            device_name="sf800 pro primary grid charge cannot replace home pv",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=405,
            output_limit=0,
            home_input=405,
            battery_input=405,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-home-pv-stays-on-home",
            device_name="sf800 pro secondary home pv stays on home",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=50,
            home_output=50,
        )
        secondary.solarInput.update_value(50)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(50)

    @pytest.mark.parametrize("full_bypass_device_is_primary", [True, False])
    async def test_negative_p1_with_full_bypass_pv_increases_the_charging_device(
        self,
        hass,
        full_bypass_device_is_primary,
    ):
        """A full bypassing peer should keep its PV on bypass while export is absorbed by the charging device."""
        full_bypass = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-full-450w-pv-{full_bypass_device_is_primary}",
            device_name=f"sf800 pro full 450w pv {full_bypass_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=450,
        )
        full_bypass.solarInput.update_value(450)
        full_bypass.byPass.update_value(1)
        charging = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-charging-100w-pv-{full_bypass_device_is_primary}",
            device_name=f"sf800 pro charging 100w pv {full_bypass_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=100,
        )
        charging.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(full_bypass, charging),
            operation=ManagerMode.MATCHING,
            primary_device_id=full_bypass.deviceId if full_bypass_device_is_primary else charging.deviceId,
        )
        full_bypass.power_get = AsyncMock(return_value=True)
        charging.power_get = AsyncMock(return_value=True)
        full_bypass.power_charge = AsyncMock(side_effect=lambda power: power)
        charging.power_charge = AsyncMock(side_effect=lambda power: power)
        full_bypass.power_discharge = AsyncMock(side_effect=lambda power: power)
        charging.power_discharge = AsyncMock(side_effect=lambda power: power)
        full_bypass.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        assert full_bypass.state is DeviceState.SOCFULL
        charging.power_charge.assert_awaited_once_with(-300)
        full_bypass.power_charge.assert_not_awaited()
        charging.power_discharge.assert_not_awaited()

    async def test_negative_p1_with_same_group_full_primary_bypass_charges_secondary_during_hysteresis(self, hass):
        """A full bypassing primary should hand export to a same-group secondary even while charge hysteresis is active."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-primary-bypass-export",
            device_name="sf800 pro full primary bypass export",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=750,
        )
        primary.solarInput.update_value(750)
        primary.byPass.update_value(1)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-same-group-pv-charge",
            device_name="sf800 pro secondary same group pv charge",
            product_model="SolarFlow 800 Pro",
            level=95,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=40,
            output_limit=0,
            battery_input=40,
        )
        secondary.solarInput.update_value(150)
        FuseGroup("group3600-full-primary-export", 3600, primary.charge_limit, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -460, datetime.now())

        assert primary.state is DeviceState.SOCFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-500)
        secondary.power_discharge.assert_not_awaited()

    async def test_keeps_idle_secondary_local_pv_out_of_the_primary_on_a_small_negative_charge_cycle(self, hass):
        """A small negative charge target must still let an idle secondary keep its own PV locally."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-small-negative-charge",
            device_name="sf800 pro primary small negative charge",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-idle-local-pv",
            device_name="sf800 pro secondary idle local pv",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -20, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-100)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_with_bypassing_full_secondary_still_reduces_primary_charge(self, hass):
        """A bypassing SOCFULL secondary should not let charge holdoff keep a stale primary charge target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charging-with-full-secondary-bypass",
            device_name="sf800 pro primary charging with full secondary bypass",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-secondary-bypass-for-grid-import",
            device_name="sf800 pro full secondary bypass for grid import",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        secondary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        assert secondary.state is DeviceState.SOCFULL
        primary.power_charge.assert_awaited_once_with(-150)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()
        secondary.power_bypass.assert_not_awaited()

    @pytest.mark.parametrize("charging_device_is_primary", [True, False])
    async def test_positive_p1_with_full_bypass_pv_reduces_the_charging_device(self, hass, charging_device_is_primary):
        """A full bypassing peer should cover its PV share while the charging device is reduced for grid import."""
        charging = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-charging-350w-pv-{charging_device_is_primary}",
            device_name=f"sf800 pro charging 350w pv {charging_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=200,
        )
        charging.solarInput.update_value(350)
        full_bypass = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-full-100w-pv-{charging_device_is_primary}",
            device_name=f"sf800 pro full 100w pv {charging_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        full_bypass.solarInput.update_value(100)
        full_bypass.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(charging, full_bypass),
            operation=ManagerMode.MATCHING,
            primary_device_id=charging.deviceId if charging_device_is_primary else full_bypass.deviceId,
        )
        charging.power_get = AsyncMock(return_value=True)
        full_bypass.power_get = AsyncMock(return_value=True)
        charging.power_charge = AsyncMock(side_effect=lambda power: power)
        full_bypass.power_charge = AsyncMock(side_effect=lambda power: power)
        charging.power_discharge = AsyncMock(side_effect=lambda power: power)
        full_bypass.power_discharge = AsyncMock(side_effect=lambda power: power)
        full_bypass.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 70, datetime.now())

        assert full_bypass.state is DeviceState.SOCFULL
        charging.power_charge.assert_awaited_once_with(-130)
        full_bypass.power_charge.assert_not_awaited()
        charging.power_discharge.assert_not_awaited()
        full_bypass.power_discharge.assert_not_awaited()
        full_bypass.power_bypass.assert_not_awaited()

    async def test_selected_primary_bypass_loss_retires_peer_charge_immediately(self, hass):
        """A 12:01-style bypass loss should retire peer input before replacement output starts."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-bypass-loss-primary",
            device_name="wz balkon bypass loss primary",
            product_model="SolarFlow 800 Pro",
            level=100,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_output=711,
        )
        primary.solarInput.update_value(765)
        primary.byPass.update_value(1)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-bypass-loss-secondary",
            device_name="k balkon bypass loss secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=533,
            home_input=533,
            battery_input=533,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
            transition_gates=True,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 23, 12, 1, 54, tzinfo=UTC)

        await _run_prepared_power_routing(manager, -20, started)
        primary.power_charge.reset_mock()
        primary.power_discharge.reset_mock()
        primary.power_bypass.reset_mock()
        secondary.power_charge.reset_mock()
        secondary.power_discharge.reset_mock()

        primary.electricLevel.update_value(80)
        primary.byPass.update_value(0)
        primary.homeOutput.update_value(0)
        primary.batteryInput.update_value(713)
        primary.solarInput.update_value(713)
        primary.update_device_state()
        primary.refresh_discharge_state()

        await _run_prepared_power_routing(manager, 692, started + timedelta(seconds=1))

        secondary.power_charge.assert_awaited_once_with(0)

    async def test_positive_p1_with_healthy_secondary_pv_still_reduces_primary_charge(self, hass):
        """A healthy secondary passing PV to the home should not make charge holdoff keep a stale primary target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charging-with-healthy-secondary-pv",
            device_name="sf800 pro primary charging with healthy secondary pv",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-healthy-secondary-pv-for-grid-import",
            device_name="sf800 pro healthy secondary pv for grid import",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        assert secondary.state is DeviceState.INACTIVE
        primary.power_charge.assert_awaited_once_with(-150)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(100)
        secondary.power_bypass.assert_not_awaited()

    async def test_positive_p1_with_battery_backed_secondary_discharge_stops_secondary_and_reduces_primary_charge(
        self,
        hass,
    ):
        """A battery-backed secondary discharge should stop before the stale primary charge target is reduced."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charging-with-secondary-battery-output",
            device_name="sf800 pro primary charging with secondary battery output",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-battery-output-for-grid-import",
            device_name="sf800 pro secondary battery output for grid import",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
            battery_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        primary.power_charge.assert_awaited_once_with(-50)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(0)

    @pytest.mark.parametrize("selected_device", ["charging", "mixed"])
    async def test_positive_p1_with_mixed_secondary_output_preserves_pv_floor_when_charge_reaches_zero(
        self,
        hass,
        selected_device,
    ):
        """A mixed PV and battery output should keep its PV floor when stale charging reaches zero."""
        charging = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-charging-with-mixed-output-{selected_device}",
            device_name=f"sf800 pro charging with mixed output {selected_device}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        mixed = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-mixed-pv-battery-output-{selected_device}",
            device_name=f"sf800 pro mixed pv battery output {selected_device}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=150,
            battery_output=50,
        )
        manager = make_manager(
            hass,
            devices=(charging, mixed),
            operation=ManagerMode.MATCHING,
            primary_device_id=charging.deviceId if selected_device == "charging" else mixed.deviceId,
        )
        charging.power_get = AsyncMock(return_value=True)
        mixed.power_get = AsyncMock(return_value=True)
        charging.power_charge = AsyncMock(side_effect=lambda power: power)
        mixed.power_charge = AsyncMock(side_effect=lambda power: power)
        charging.power_discharge = AsyncMock(side_effect=lambda power: power)
        mixed.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 150, datetime.now())

        if selected_device == "charging":
            charging.power_charge.assert_awaited_once_with(0)
            charging.power_discharge.assert_not_awaited()
        else:
            charging.power_charge.assert_not_awaited()
            charging.power_discharge.assert_awaited_once_with(0)

        mixed.power_charge.assert_not_awaited()
        mixed.power_discharge.assert_awaited_once_with(100)

    async def test_positive_p1_with_mixed_secondary_output_uses_primary_pv_after_charge_reaches_zero(self, hass):
        """After stale charging is exhausted, additional positive demand should use primary PV after the mixed PV floor."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-pv-after-mixed-output-floor",
            device_name="sf800 pro primary pv after mixed output floor",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        mixed = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-mixed-output-before-primary-pv",
            device_name="sf800 pro mixed output before primary pv",
            product_model="SolarFlow 800 Pro",
            level=70,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=150,
            battery_output=50,
        )
        manager = make_manager(
            hass,
            devices=(primary, mixed),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        mixed.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        mixed.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        mixed.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 250, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        mixed.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(100)
        mixed.power_discharge.assert_awaited_once_with(100)

    @pytest.mark.parametrize(
        ("secondary_level", "recovery_margin", "expected_state"),
        [
            (13, 5, DeviceState.RESERVE_RECOVERY),
            (10, 0, DeviceState.SOCRESERVE),
        ],
    )
    async def test_positive_p1_with_discharge_blocked_secondary_pv_still_reduces_primary_charge(
        self,
        hass,
        secondary_level,
        recovery_margin,
        expected_state,
    ):
        """A blocked secondary passing PV to the home should not make charge holdoff keep a stale primary target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-primary-charging-with-blocked-secondary-{expected_state.name.lower()}",
            device_name=f"sf800 pro primary charging with blocked secondary {expected_state.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-blocked-secondary-pv-{expected_state.name.lower()}",
            device_name=f"sf800 pro blocked secondary pv {expected_state.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=secondary_level,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=recovery_margin,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        assert secondary.state is expected_state
        primary.power_charge.assert_awaited_once_with(-150)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(100)
        secondary.power_bypass.assert_not_awaited()

    async def test_positive_p1_with_socempty_secondary_pv_stops_home_output_before_reducing_primary_charge(self, hass):
        """A SOCEMPTY secondary should stop passing PV to the home before normal charge-lag reduction continues."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charging-with-socempty-secondary",
            device_name="sf800 pro primary charging with socempty secondary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-socempty-secondary-pv",
            device_name="sf800 pro socempty secondary pv",
            product_model="SolarFlow 800 Pro",
            level=5,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        assert secondary.state is DeviceState.SOCEMPTY
        primary.power_charge.assert_awaited_once_with(-100)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_awaited_once_with(0)

    async def test_positive_p1_with_selected_primary_pv_still_reduces_secondary_charge(self, hass):
        """A selected primary passing PV to the home should not make charge holdoff stop a charging secondary."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-pv-while-secondary-charges",
            device_name="sf800 pro primary pv while secondary charges",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-charging-with-primary-pv",
            device_name="sf800 pro secondary charging with primary pv",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-150)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_with_selected_primary_pv_reduces_secondary_charge_floor_without_touching_primary(
        self,
        hass,
    ):
        """A secondary's active charge floor should cover positive demand before the selected primary is touched."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-pv-covering-home-while-secondary-charges",
            device_name="sf800 pro primary pv covering home while secondary charges",
            product_model="SolarFlow 800 Pro",
            level=35,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=250,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-active-charge-floor",
            device_name="sf800 pro secondary active charge floor",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=250,
            output_limit=0,
            home_input=250,
            battery_input=250,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-200)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_with_recovering_devices_reduces_primary_charge_before_secondary_charge(self, hass):
        """Positive demand should reduce recovering primary charge and keep secondary PV charging locally."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-primary-charge-lag",
            device_name="sf800 pro recovering primary charge lag",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=700,
            output_limit=0,
            home_input=700,
            battery_input=700,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-recovering-secondary-charge-lag",
            device_name="sf800 pro recovering secondary charge lag",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=120,
            output_limit=0,
            home_input=120,
            battery_input=120,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 150, datetime.now())

        assert primary.state is DeviceState.RESERVE_RECOVERY
        assert secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_charge.assert_awaited_once_with(-550)
        secondary.power_charge.assert_awaited_once_with(-120)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_with_mixed_full_and_blocked_secondary_pv_still_reduces_primary_charge(self, hass):
        """Mixed full and blocked PV pass-through devices should not make charge holdoff keep a stale primary target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-charging-with-mixed-pv-secondaries",
            device_name="sf800 pro primary charging with mixed pv secondaries",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            output_limit=0,
            home_input=200,
            battery_input=550,
        )
        full_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-secondary-mixed-pv-pass-through",
            device_name="sf800 pro full secondary mixed pv pass through",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=50,
        )
        blocked_secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-blocked-secondary-mixed-pv-pass-through",
            device_name="sf800 pro blocked secondary mixed pv pass through",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=50,
        )
        full_secondary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary, full_secondary, blocked_secondary),
            operation=ManagerMode.MATCHING,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        full_secondary.power_get = AsyncMock(return_value=True)
        blocked_secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        full_secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        blocked_secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        full_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        blocked_secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        full_secondary.power_bypass = AsyncMock(return_value=0)
        blocked_secondary.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        assert full_secondary.state is DeviceState.SOCFULL
        assert blocked_secondary.state is DeviceState.RESERVE_RECOVERY
        primary.power_charge.assert_awaited_once_with(-150)
        full_secondary.power_charge.assert_not_awaited()
        blocked_secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        full_secondary.power_discharge.assert_not_awaited()
        blocked_secondary.power_discharge.assert_awaited_once_with(50)
        full_secondary.power_bypass.assert_not_awaited()
        blocked_secondary.power_bypass.assert_not_awaited()

    async def test_keeps_mixed_secondary_home_and_charge_pv_on_the_secondary_when_primary_pv_can_cover_demand(
        self,
        hass,
    ):
        """A secondary that is both serving the home and charging must keep that PV locally when primary PV can cover demand."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-covering-demand-while-charging",
            device_name="sf800 pro primary covering demand while charging",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-mixed-home-and-charge",
            device_name="sf800 pro secondary mixed home and charge",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            home_input=50,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-50)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_moves_secondary_home_pv_to_secondary_charge_when_primary_charge_can_cover_demand(self, hass):
        """A secondary PV floor serving the whole home should charge locally while primary charge is reduced."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-reduces-charge-for-secondary-pv",
            device_name="sf800 pro primary reduces charge for secondary pv",
            product_model="SolarFlow 800 Pro",
            level=30,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=500,
            output_limit=0,
            home_input=500,
            battery_input=500,
        )
        primary.solarInput.update_value(600)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-home-pv-becomes-charge",
            device_name="sf800 pro secondary home pv becomes charge",
            product_model="SolarFlow 800 Pro",
            level=90,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            home_output=60,
        )
        secondary.solarInput.update_value(60)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        secondary.power_charge.assert_awaited_once_with(-60)
        primary.power_charge.assert_awaited_once_with(-440)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_moves_secondary_home_pv_to_charge_when_primary_output_can_cover_demand(self, hass):
        """A secondary PV floor should charge locally when the primary can increase PV-backed home output."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-output-replaces-secondary-home-pv",
            device_name="sf800 pro primary output replaces secondary home pv",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=200,
        )
        primary.solarInput.update_value(300)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-home-pv-replaced-by-primary-output",
            device_name="sf800 pro secondary home pv replaced by primary output",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=50,
            home_output=50,
            battery_input=50,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-100)
        primary.power_discharge.assert_awaited_once_with(250)
        secondary.power_discharge.assert_not_awaited()

    async def test_small_export_moves_secondary_output_pv_to_local_charge_when_primary_output_can_cover_it(self, hass):
        """CSV-style near-zero export should let the secondary store all local PV in output mode."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-replaces-secondary-floor-export",
            device_name="sf800 pro primary replaces secondary floor export",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=270,
            battery_input=341,
            input_limit=0,
            output_limit=271,
        )
        primary.solarInput.update_value(611)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-full-local-pv-export",
            device_name="sf800 pro secondary full local pv export",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=23,
            battery_input=313,
            input_limit=0,
            output_limit=24,
        )
        secondary.solarInput.update_value(336)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -5, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(293)
        secondary.power_discharge.assert_awaited_once_with(0)

    async def test_small_import_moves_secondary_output_pv_to_local_charge_when_primary_output_can_cover_it(self, hass):
        """Near-zero import should also replace the secondary PV floor from selected-primary PV."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-replaces-secondary-floor-import",
            device_name="sf800 pro primary replaces secondary floor import",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=270,
            battery_input=341,
            input_limit=0,
            output_limit=271,
        )
        primary.solarInput.update_value(611)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-full-local-pv-import",
            device_name="sf800 pro secondary full local pv import",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=23,
            battery_input=313,
            input_limit=0,
            output_limit=24,
        )
        secondary.solarInput.update_value(336)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 5, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(298)
        secondary.power_discharge.assert_awaited_once_with(0)

    @pytest.mark.parametrize(
        ("p1", "primary_charge_allowed"),
        [
            pytest.param(-35, False, id="at-unexplained-export-threshold"),
            pytest.param(-36, True, id="above-unexplained-export-threshold"),
        ],
    )
    async def test_primary_input_switch_requires_unexplained_export_threshold(self, hass, p1, primary_charge_allowed):
        """Controlled selected-primary output should not become input without source evidence."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-primary-input-threshold-{p1}",
            device_name=f"sf800 pro primary input threshold {p1}",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=20,
            battery_input=120,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=20,
        )
        primary.solarInput.update_value(140)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, p1, datetime.now())

        if primary_charge_allowed:
            primary.power_charge.assert_awaited_once()
            primary.power_discharge.assert_not_awaited()
        else:
            primary.power_charge.assert_not_awaited()
            primary.power_discharge.assert_awaited_once_with(0)

    async def test_primary_output_explains_meter_export_without_input_switch(self, hass):
        """Selected-primary PV-backed output should block an AC-input switch when it explains the export."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-output-explains-export",
            device_name="sf800 pro primary output explains export",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=80,
            battery_input=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=80,
        )
        primary.solarInput.update_value(180)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -60, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert not intent.route_input
        assert intent.home_output_budget == 80
        assert not intent.selected_primary_input_allowed

    async def test_battery_backed_output_explains_meter_export_without_input_switch(self, hass):
        """Manager-trimmable battery-backed output should block a selected-primary AC-input switch."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-battery-output-explains-export",
            device_name="sf800 pro primary battery output explains export",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            battery_output=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=100,
        )
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -80, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert not intent.route_input
        assert intent.home_output_budget == 20
        assert not intent.selected_primary_input_allowed

    async def test_secondary_pv_cover_does_not_allow_primary_input_without_source_evidence(self, hass):
        """Secondary PV serving the home is not enough to switch the selected primary into input."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-input-secondary-cover",
            device_name="sf800 pro primary input secondary cover",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=10,
            battery_input=120,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=10,
        )
        primary.solarInput.update_value(130)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-pv-cover-input-gate",
            device_name="sf800 pro secondary pv cover input gate",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=30,
        )
        secondary.solarInput.update_value(30)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -15, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(0)

    async def test_selected_primary_already_in_input_mode_remains_input_allowed(self, hass):
        """A selected primary already in input mode should remain input-allowed during routing."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-already-input",
            level=50,
            ac_mode=AcMode.INPUT,
            home_input=200,
            battery_input=200,
            input_limit=800,
        )
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 0, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.selected_primary_input_allowed is True

    async def test_selected_primary_in_soc_safety_margin_allows_input_mode_for_local_pv(self, hass):
        """A selected primary in SOCSAFETYMARGIN with local PV is allowed input mode to charge battery."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-safety-input",
            level=12,
            min_soc=10,
            reserve=20,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=200,
            output_limit=800,
        )
        primary.solarInput.update_value(200)
        primary.pwr_produced = -200
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            min_soc_safety_margin=5,
            charge_time=datetime.min,
        )
        assert primary.state is DeviceState.SOCSAFETYMARGIN

        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 0, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.selected_primary_input_allowed is True

    async def test_selected_primary_without_absorption_headroom_blocks_input_allowed(self, hass):
        """A selected primary with zero absorption headroom should not be allowed to switch to input mode."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-full-headroom",
            level=100,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_output=0,
            battery_input=0,
        )
        primary.charge_limit = 0
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -100, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.selected_primary_input_allowed is False

    async def test_selected_primary_with_available_source_allows_input_mode(self, hass):
        """A selected primary in output mode should switch to input when unexplained export is present."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-input-allowed",
            level=50,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_output=0,
            input_limit=800,
        )
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, -100, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.selected_primary_input_allowed is True

    async def test_positive_p1_charge_lag_stays_on_the_primary_aware_charge_path(self, hass):
        """A positive-demand lag cycle should stay on the charge path when both systems are still reporting charging telemetry."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-charge-lag-primary-dispatch",
            device_name="sf800 pro positive p1 charge lag primary dispatch",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=150,
            output_limit=0,
            home_input=150,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-charge-lag-secondary-dispatch",
            device_name="sf800 pro positive p1 charge lag secondary dispatch",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=140,
            output_limit=0,
            home_input=140,
            battery_input=280,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        manager._execute_power_routing = AsyncMock()

        await _run_prepared_power_routing(manager, 120, datetime.now())

        intent = _manager_power_routing_intent(manager)
        assert intent.input_budget == -170
        assert intent.route_input

    async def test_reduces_primary_charge_before_secondary_when_positive_p1_appears_during_charge_lag(self, hass):
        """Positive demand should be satisfied by reducing primary charge first while leaving the secondary's remaining PV local."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-charge-lag-primary",
            device_name="sf800 pro positive p1 charge lag primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=150,
            output_limit=0,
            home_input=150,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-charge-lag-secondary",
            device_name="sf800 pro positive p1 charge lag secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=140,
            output_limit=0,
            home_input=140,
            battery_input=280,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 120, datetime.now())

        primary.power_charge.assert_awaited_once_with(-30)
        secondary.power_charge.assert_awaited_once_with(-140)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_reduces_secondary_charge_only_after_the_primary_reaches_zero_when_positive_p1_exceeds_primary_pv(
        self,
        hass,
    ):
        """If positive demand exceeds primary PV, the primary should be reduced to zero before the secondary is reduced."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-primary-zero-first",
            device_name="sf800 pro positive p1 primary zero first",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=150,
            output_limit=0,
            home_input=150,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-secondary-after-primary-zero",
            device_name="sf800 pro positive p1 secondary after primary zero",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=140,
            output_limit=0,
            home_input=140,
            battery_input=280,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 220, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-70)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_charge_lag_ignores_charge_hysteresis_for_local_pv(self, hass):
        """The charge holdoff window must not prevent local PV from being rerouted to home demand in the same cycle."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-hysteresis-primary",
            device_name="sf800 pro positive p1 hysteresis primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=150,
            output_limit=0,
            home_input=150,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-hysteresis-secondary",
            device_name="sf800 pro positive p1 hysteresis secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=140,
            output_limit=0,
            home_input=140,
            battery_input=280,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 120, datetime.now())

        primary.power_charge.assert_awaited_once_with(-30)
        secondary.power_charge.assert_awaited_once_with(-140)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_charge_lag_keeps_secondary_charging_after_primary_pv_is_exhausted(self, hass):
        """When demand exceeds primary PV during a charge-lag cycle, only the secondary remainder should be reduced."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-primary-exhausted",
            device_name="sf800 pro positive p1 primary exhausted",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=200,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-secondary-remainder",
            device_name="sf800 pro positive p1 secondary remainder",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=80,
            output_limit=0,
            home_input=80,
            battery_input=160,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 120, datetime.now())

        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once_with(-60)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_positive_p1_charge_lag_keeps_mixed_secondary_home_and_charge_pv_primary_first(self, hass):
        """Positive demand should still reduce charging primary-first when system 2 reports mixed home and charge telemetry."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-mixed-primary",
            device_name="sf800 pro positive p1 mixed primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=150,
            output_limit=0,
            home_input=150,
            battery_input=300,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-positive-p1-mixed-secondary",
            device_name="sf800 pro positive p1 mixed secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=100,
            home_input=50,
            battery_input=100,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 120, datetime.now())

        primary.power_charge.assert_awaited_once_with(-30)
        secondary.power_charge.assert_awaited_once_with(-50)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_primary_device_change_recomputes_charge_lag_routing_immediately(self, hass):
        """Changing the selected primary should immediately affect the next routing command, even if telemetry still reflects the prior charge cycle."""
        first = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-change-first",
            device_name="sf800 pro primary change first",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            output_limit=0,
            home_input=100,
            battery_input=200,
        )
        second = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-change-second",
            device_name="sf800 pro primary change second",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=80,
            output_limit=0,
            home_input=80,
            battery_input=160,
        )
        manager = make_manager(
            hass,
            devices=(first, second),
            operation=ManagerMode.MATCHING,
            primary_device_id=first.deviceId,
        )
        first.power_get = AsyncMock(return_value=True)
        second.power_get = AsyncMock(return_value=True)
        first.power_charge = AsyncMock(side_effect=lambda power: power)
        second.power_charge = AsyncMock(side_effect=lambda power: power)
        first.power_discharge = AsyncMock(side_effect=lambda power: power)
        second.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 120, datetime.now())

        first.power_charge.reset_mock()
        second.power_charge.reset_mock()
        first.power_discharge.reset_mock()
        second.power_discharge.reset_mock()

        hass.states.async_set("sensor.power_actual", "120", {"unit_of_measurement": "W"})
        await manager.update_primary_device(manager.primarydevice, second.deviceId)

        assert manager._selected_primary_device() is second
        first.power_charge.assert_awaited_once_with(-60)
        second.power_charge.assert_awaited_once_with(0)
        first.power_discharge.assert_not_awaited()
        second.power_discharge.assert_not_awaited()

    async def test_charges_a_voltage_tapered_primary_in_output_mode_before_the_secondary(self, hass):
        """
        A selected primary should absorb local PV up to its voltage taper before the secondary.

        At 3.54V maximum cell voltage the taper cap is 150W. With 300W local PV and no household
        demand, the primary must keep a 150W output limit while the secondary absorbs that 150W.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-99-output-mode",
            device_name="sf800 pro primary 99 output mode",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
            home_output=300,
            max_cell_voltage=3.54,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-same-fuse-group",
            device_name="sf800 pro secondary same fuse group",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(150)
        secondary.power_charge.assert_awaited_once_with(-150)

    async def test_primary_absorbs_unexplained_surplus_before_secondary_switches_to_input(self, hass):
        """An output-mode secondary should not switch to input when the selected primary can absorb all surplus."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-absorbs-export",
            device_name="sf800 pro primary absorbs export",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.charge_limit = -600
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-stays-output-on-export",
            device_name="sf800 pro secondary stays output on export",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        secondary.charge_limit = -600
        FuseGroup("group-primary-absorbs-export", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -400, datetime.now())

        primary.power_charge.assert_awaited_once_with(-400)
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_secondary_switches_to_input_only_for_surplus_remaining_after_primary_capacity(self, hass):
        """Secondary input is allowed only for the residual surplus the selected primary cannot absorb."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-partial-export",
            device_name="sf800 pro primary partial export",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.charge_limit = -100
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-residual-export",
            device_name="sf800 pro secondary residual export",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        secondary.charge_limit = -600
        FuseGroup("group-secondary-residual-export", 800, -700, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -250, datetime.now())

        primary.power_charge.assert_awaited_once_with(-100)
        secondary.power_charge.assert_awaited_once_with(-150)
        primary.power_discharge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_routes_near_full_primary_pv_overflow_to_the_secondary(self, hass):
        """
        A near-full selected primary should keep only its tapered PV charge and hand excess PV to the secondary.

        The primary has 500W PV: 200W already serves the home and 300W is currently flowing into the battery.
        At 3.54V maximum cell voltage it may keep only 150W for charging, so the remaining 150W must
        be routed to the secondary instead of being dropped when the primary charge target is reduced.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-near-full-pv-overflow",
            device_name="sf800 pro primary near full pv overflow",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_output=200,
            battery_input=300,
            max_cell_voltage=3.54,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-near-full-pv-overflow",
            device_name="sf800 pro secondary near full pv overflow",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(350)
        secondary.power_charge.assert_awaited_once_with(-150)
        secondary.power_discharge.assert_not_awaited()

    async def test_1232_near_full_primary_routes_export_overflow_to_secondary(self, hass):
        """
        A 12:32-style near-full primary must not export while an eligible secondary can absorb surplus.

        Synthetic fixture derived from export-2026-06-18_1232.csv at 12:32:32 Europe/Berlin:
        - wz_balkon selected primary: 636 W PV, 434 W home output, 202 W battery input, near-full.
        - k_balkon secondary: 68 W PV, 72 W home output, 4 W battery output, normal and charge-capable.
        - P1 is -302 W; household demand is derived from the normalized entity outputs.
        """
        sample_time = datetime(2026, 6, 18, 12, 32, 32, tzinfo=timezone(timedelta(hours=2)))
        p1 = -302
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-1232-primary",
            device_name="wz balkon 1232 primary",
            product_model="SolarFlow 800 Pro",
            level=98,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=434,
            home_output=434,
            battery_input=202,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(636)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-1232-secondary",
            device_name="k balkon 1232 secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=72,
            home_output=72,
            battery_output=4,
        )
        secondary.solarInput.update_value(68)
        FuseGroup("group-1232-export-overflow", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        taper_limit = primary.taper_charge_limit
        assert taper_limit is not None
        household_demand = primary.homeOutput.asInt + secondary.homeOutput.asInt + p1
        expected_primary_floor = primary.solarInput.asInt - taper_limit
        expected_secondary_charge = expected_primary_floor - household_demand
        assert expected_secondary_charge > SmartMode.POWER_START
        assert expected_secondary_charge < -secondary.effective_charge_limit

        await _run_prepared_power_routing(manager, p1, sample_time)

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(expected_primary_floor)
        secondary.power_charge.assert_awaited_once_with(-expected_secondary_charge)
        secondary.power_bypass.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

        primary_discharge_args = primary.power_discharge.await_args
        secondary_charge_args = secondary.power_charge.await_args
        assert primary_discharge_args is not None
        assert secondary_charge_args is not None
        actual_primary_output = primary_discharge_args.args[0]
        actual_secondary_charge = -secondary_charge_args.args[0]
        residual_export = actual_primary_output - actual_secondary_charge - household_demand
        assert residual_export == pytest.approx(0, abs=SmartMode.POWER_TOLERANCE)

    async def test_near_full_primary_adds_taper_overflow_to_active_secondary_input(self, hass):
        """A 13:03-style taper overflow should extend an active secondary charge floor."""
        sample_time = datetime(2026, 9, 23, 13, 3, tzinfo=timezone(timedelta(hours=2)))
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-1303-primary",
            device_name="wz balkon 1303 primary",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            output_limit=327,
            home_output=327,
            battery_input=83,
            max_cell_voltage=3.55,
        )
        primary.solarInput.update_value(410)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-1303-secondary",
            device_name="k balkon 1303 secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=100,
        )
        FuseGroup("group-1303-active-input-overflow", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -80, sample_time)

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_discharge.assert_awaited_once_with(330)
        secondary.power_charge.assert_awaited_once_with(-180)

    async def test_primary_overflow_exports_only_after_secondary_charge_limit(self, hass):
        """Primary taper overflow may export only after the eligible secondary reaches its charge cap."""
        sample_time = datetime(2026, 6, 18, 12, 32, 32, tzinfo=timezone(timedelta(hours=2)))
        p1 = -302
        secondary_charge_cap = 120
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-capped-primary",
            device_name="wz balkon capped primary",
            product_model="SolarFlow 800 Pro",
            level=98,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=434,
            home_output=434,
            battery_input=252,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(686)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-capped-secondary",
            device_name="k balkon capped secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=72,
            home_output=72,
            battery_output=4,
        )
        secondary.solarInput.update_value(68)
        secondary.charge_limit = -secondary_charge_cap
        FuseGroup("group-capped-export-overflow", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        taper_limit = primary.taper_charge_limit
        assert taper_limit is not None
        household_demand = primary.homeOutput.asInt + secondary.homeOutput.asInt + p1
        expected_primary_floor = primary.solarInput.asInt - taper_limit
        overflow_before_secondary = expected_primary_floor - household_demand
        assert overflow_before_secondary > secondary_charge_cap

        await _run_prepared_power_routing(manager, p1, sample_time)

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(expected_primary_floor)
        secondary.power_charge.assert_awaited_once_with(-secondary_charge_cap)
        secondary.power_bypass.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

        primary_discharge_args = primary.power_discharge.await_args
        secondary_charge_args = secondary.power_charge.await_args
        assert primary_discharge_args is not None
        assert secondary_charge_args is not None
        actual_primary_output = primary_discharge_args.args[0]
        actual_secondary_charge = -secondary_charge_args.args[0]
        residual_export = actual_primary_output - actual_secondary_charge - household_demand
        assert residual_export == pytest.approx(
            overflow_before_secondary - secondary_charge_cap,
            abs=SmartMode.POWER_TOLERANCE,
        )

    @pytest.mark.parametrize(
        "secondary_mode",
        [
            pytest.param("output", id="secondary-output"),
            pytest.param("input", id="secondary-input"),
        ],
    )
    async def test_primary_overflow_reaches_already_active_secondary(self, hass, secondary_mode):
        """Primary overflow must reach an already active secondary before export or output drop."""
        sample_time = datetime(2026, 6, 18, 12, 32, 32, tzinfo=timezone(timedelta(hours=2)))
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"wz-balkon-active-secondary-{secondary_mode}-primary",
            device_name=f"wz balkon active secondary {secondary_mode} primary",
            product_model="SolarFlow 800 Pro",
            level=98 if secondary_mode == "output" else 99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=434 if secondary_mode == "output" else 497,
            home_output=434 if secondary_mode == "output" else 497,
            battery_input=202 if secondary_mode == "output" else 100,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(636 if secondary_mode == "output" else 597)
        if secondary_mode == "output":
            p1 = -302
            expected_secondary_charge = 282
            secondary = make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="k-balkon-active-output-secondary",
                device_name="k balkon active output secondary",
                product_model="SolarFlow 800 Pro",
                level=60,
                min_soc=5,
                reserve=10,
                soc_set=100,
                ac_mode=AcMode.OUTPUT,
                input_limit=0,
                output_limit=72,
                home_output=72,
                battery_output=4,
            )
            secondary.solarInput.update_value(68)
        else:
            p1 = 521
            expected_secondary_charge = 479
            secondary = make_device(
                hass,
                device_cls=SolarFlow800Pro,
                device_id="k-balkon-active-input-secondary",
                device_name="k balkon active input secondary",
                product_model="SolarFlow 800 Pro",
                level=60,
                min_soc=5,
                reserve=10,
                soc_set=100,
                ac_mode=AcMode.INPUT,
                input_limit=1000,
                output_limit=0,
                home_input=1000,
                battery_input=1177,
            )
            secondary.solarInput.update_value(177)
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, p1, sample_time)

        assert primary.state is DeviceState.SOCNEARLYFULL
        assert secondary.state is DeviceState.INACTIVE
        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        if secondary_mode == "output":
            taper_limit = primary.taper_charge_limit
            assert taper_limit is not None
            expected_primary_floor = primary.solarInput.asInt - taper_limit
            household_demand = primary.homeOutput.asInt + secondary.homeOutput.asInt + p1
            primary.power_discharge.assert_awaited_once_with(expected_primary_floor)
            residual_export = expected_primary_floor - expected_secondary_charge - household_demand
            assert residual_export == pytest.approx(0, abs=SmartMode.POWER_TOLERANCE)
        else:
            primary.power_discharge.assert_awaited_once_with(primary.homeOutput.asInt)
        secondary.power_charge.assert_awaited_once_with(-expected_secondary_charge)
        secondary.power_discharge.assert_not_awaited()

    async def test_1517_bypass_peer_lets_primary_keep_surplus_solar_local(self, hass):
        """
        A 15:17-style full bypass peer should not make the selected primary export its own PV surplus.

        Synthetic fixture derived from export-2026-06-18_1517.csv around 15:17:05 Europe/Berlin:
        - k_balkon selected primary: normal, 454 W PV, 456 W current home output, charge-capable.
        - wz_balkon peer: full, bypass on, 54 W pass-through from current PV.
        - P1 export persists around 335 W while k_balkon keeps outputting nearly all PV.
        """
        sample_time = datetime(2026, 6, 18, 15, 17, 5, tzinfo=timezone(timedelta(hours=2)))
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-1517-primary",
            device_name="k balkon 1517 primary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=457,
            home_output=456,
            battery_output=2,
        )
        primary.solarInput.update_value(454)
        bypass_peer = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-1517-bypass-peer",
            device_name="wz balkon 1517 bypass peer",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=85,
            home_output=54,
        )
        bypass_peer.solarInput.update_value(87)
        bypass_peer.byPass.update_value(1)
        FuseGroup("group-1517-bypass-peer", 800, -1000, [primary, bypass_peer])
        manager = make_manager(
            hass,
            devices=(primary, bypass_peer),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        bypass_peer.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        bypass_peer.power_charge = AsyncMock(side_effect=lambda power: power)
        bypass_peer.power_discharge = AsyncMock(side_effect=lambda power: power)
        bypass_peer.power_bypass = AsyncMock(return_value=0)

        cycles = [(-335, 0), (-336, 1), (-338, 2)]
        primary_targets = []

        for p1, seconds_after_sample in cycles:
            primary.power_charge.reset_mock()
            primary.power_discharge.reset_mock()
            primary.power_bypass.reset_mock()
            bypass_peer.power_charge.reset_mock()
            bypass_peer.power_discharge.reset_mock()
            bypass_peer.power_bypass.reset_mock()

            manager.charge_time = datetime.min.replace(tzinfo=UTC)
            await _run_prepared_power_routing(manager, p1, sample_time + timedelta(seconds=seconds_after_sample))

            household_demand = primary.homeOutput.asInt + bypass_peer.homeOutput.asInt + p1
            expected_primary_output = household_demand - bypass_peer.homeOutput.asInt
            assert expected_primary_output > SmartMode.POWER_START
            assert primary.solarInput.asInt - expected_primary_output > SmartMode.POWER_START

            assert bypass_peer.state is DeviceState.SOCFULL
            primary.power_charge.assert_not_awaited()
            primary.power_bypass.assert_not_awaited()
            primary.power_discharge.assert_awaited_once_with(expected_primary_output)
            bypass_peer.power_charge.assert_not_awaited()
            bypass_peer.power_discharge.assert_not_awaited()
            bypass_peer.power_bypass.assert_not_awaited()

            primary_discharge_args = primary.power_discharge.await_args
            assert primary_discharge_args is not None
            primary_output = primary_discharge_args.args[0]
            residual_export = primary_output + bypass_peer.homeOutput.asInt - household_demand
            assert residual_export == pytest.approx(0, abs=SmartMode.POWER_TOLERANCE)
            primary_targets.append(primary_output)

        assert all(target > 0 for target in primary_targets)

    @pytest.mark.parametrize("holdoff_active", [False, True])
    async def test_output_mode_near_full_primary_export_overflow_charges_secondary(self, hass, holdoff_active):
        """
        An output-mode near-full primary should keep serving PV and route export overflow to the secondary.

        This mirrors the June 5 export window: the selected primary is near-full,
        already serving most local PV to the home, and charging at its taper cap.
        The remaining export is explained by the active primary PV floor, so the
        primary input gate stays closed. The secondary must still absorb the
        primary overflow plus its own local PV, even during charge holdoff.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-near-full-output-export",
            device_name="sf800 pro primary near full output export",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=498,
            home_output=497,
            battery_input=100,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(597)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-near-full-output-export",
            device_name="sf800 pro secondary near full output export",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=0,
            output_limit=0,
            battery_input=43,
        )
        secondary.solarInput.update_value(43)
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.now() + timedelta(seconds=30) if holdoff_active else datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -413, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_bypass.assert_not_awaited()
        if not holdoff_active:
            secondary.power_discharge.assert_not_awaited()
            primary.power_charge.assert_not_awaited()
            primary.power_discharge.assert_awaited_once_with(447)
            secondary.power_charge.assert_awaited_once_with(-93)
        else:
            secondary.power_discharge.assert_awaited_once_with(0)
            primary.power_charge.assert_not_awaited()
            primary.power_discharge.assert_awaited_once_with(497)
            secondary.power_charge.assert_not_awaited()

    async def test_1638_near_full_primary_keeps_output_while_trimming_secondary_input_lag(self, hass):
        """The 16:38-style input lag should trim the secondary without dropping near-full primary output."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-primary-1638-input-lag",
            device_name="sf800 pro primary 1638 input lag",
            product_model="SolarFlow 800 Pro",
            level=99,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=497,
            home_output=497,
            battery_input=100,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(597)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-1638-input-lag",
            device_name="sf800 pro secondary 1638 input lag",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=1000,
            output_limit=0,
            home_input=1000,
            battery_input=1177,
        )
        secondary.solarInput.update_value(177)
        primary.fuseGrp.devices = [primary, secondary]
        secondary.fuseGrp = primary.fuseGrp
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 521, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(497)
        primary.power_bypass.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-479)
        secondary.power_discharge.assert_not_awaited()

    async def test_falls_back_to_the_secondary_for_discharge_when_the_primary_is_offline(self, hass):
        """If the selected primary is offline, the secondary should take over the discharge target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-offline-primary-discharge",
            device_name="sf800 pro offline primary discharge",
            product_model="SolarFlow 800 Pro",
            level=90,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-offline-secondary-discharge",
            device_name="sf800 pro offline secondary discharge",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=255,
            battery_output=255,
        )
        primary.connectionStatus.update_value(0)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=False)
        secondary.power_get = AsyncMock(return_value=True)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 81, datetime.now())

        secondary.power_discharge.assert_awaited_once_with(336)

    async def test_falls_back_to_the_secondary_for_charge_when_the_primary_is_offline(self, hass):
        """If the selected primary is offline, the secondary should take over the charge target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-offline-primary-charge",
            device_name="sf800 pro offline primary charge",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-offline-secondary-charge",
            device_name="sf800 pro offline secondary charge",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        primary.connectionStatus.update_value(0)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=False)
        secondary.power_get = AsyncMock(return_value=True)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        secondary.power_charge.assert_awaited_once_with(-300)

    async def test_empty_primary_output_self_trimming_under_export(self, hass):
        """
        EMPTY_SOC_STATES primary trims its solar home output before charging at the residual setpoint.

        When the primary is outputting solar to the home (100 W) and the house is
        exporting (setpoint = -180 W), the staged code should trim the primary's
        discharge target by 100 W (absorbing that portion of the export), leaving a
        -80 W residual that goes to primary battery input.

        Without the fix the primary would receive both power_charge(-180) AND
        power_discharge(100) in the same cycle — a contradictory pair.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-empty-primary-trim",
            device_name="sf800 pro empty primary trim",
            product_model="SolarFlow 800 Pro",
            level=10,  # SOCRESERVE, which is in EMPTY_SOC_STATES
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_output=100,
            battery_input=0,
            battery_output=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-secondary-ac-charging",
            device_name="sf800 pro secondary ac charging",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_input=30,
            battery_input=30,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
            discharge_devices=(primary,),
            charge_devices=(secondary,),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.pwr_produced = -100  # 100 W solar passing through to home
        secondary.pwr_produced = 0
        routing = manager._power_routing_snapshot(primary, primary_aware=True)

        # setpoint = -180: house is exporting 180 W net.  Primary's 100 W solar
        # output should absorb 100 W of that export (trim), leaving -80 W as
        # the residual charge command sent to primary battery input.
        await manager._apply_primary_input(-180, datetime.now(), routing)

        assert primary.state is DeviceState.SOCRESERVE
        # Home output must be stopped because the discharge target was zeroed by the trim.
        primary.power_discharge.assert_awaited_once_with(0)
        # Primary is charged at the residual setpoint: 180 - 100 (trim) = 80 W.
        primary.power_charge.assert_awaited_once_with(-80)
        # Secondary must not receive any additional AC charge.
        secondary.power_charge.assert_not_awaited()


class TestP1RoutingPipeline:
    """Verify the high-level P1 routing pipeline."""

    async def test_p1_changed_returns_true_when_update_routes(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.zero_fast = datetime.min
        manager.zero_next = datetime.min
        _mock_prepared_power_routing(manager)

        routed = await manager._p1_changed(make_p1_event(100))

        assert routed is True
        _prepare_mock(manager).assert_called_once()
        _execute_mock(manager).assert_awaited_once()

    async def test_p1_changed_returns_false_when_fast_delay_suppresses_update(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.zero_fast = datetime.now() + timedelta(seconds=SmartMode.TIMEFAST)
        manager.zero_next = datetime.now() + timedelta(seconds=SmartMode.TIMEZERO)
        _mock_prepared_power_routing(manager)

        routed = await manager._p1_changed(make_p1_event(10))

        assert routed is False
        _prepare_mock(manager).assert_not_called()

    async def test_secondary_surplus_pickup_routes_after_debounce_window(self, hass):
        """Persistent surplus should reach an eligible secondary after the normal debounce window."""
        sample_time = datetime(2026, 6, 18, 15, 17, 0, tzinfo=timezone(timedelta(hours=2)))
        p1 = -200
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-debounce-primary",
            device_name="wz balkon debounce primary",
            product_model="SolarFlow 800 Pro",
            level=100,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-debounce-secondary",
            device_name="k balkon debounce secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        FuseGroup("group-debounce-secondary-pickup", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_bypass = AsyncMock(return_value=0)

        manager.zero_fast = sample_time + timedelta(seconds=SmartMode.TIMEFAST)
        manager.zero_next = sample_time + timedelta(seconds=SmartMode.TIMEZERO)
        manager.p1_charge_lag_last_update = sample_time - SmartMode.P1_MIN_UPDATE
        manager.p1_export_trim_last_update = sample_time - SmartMode.P1_MIN_UPDATE
        manager.p1_history.clear()
        manager.p1_history.extend([p1, p1])

        assert await manager._route_p1_update(p1, sample_time) is False
        assert await manager._route_p1_update(p1, sample_time + timedelta(seconds=1.2)) is False
        primary.power_discharge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()

        routed = await manager._route_p1_update(p1, sample_time + timedelta(seconds=2.1))

        assert routed is True
        assert primary.state is DeviceState.SOCFULL
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(p1)
        secondary.power_discharge.assert_not_awaited()
        secondary_charge_args = secondary.power_charge.await_args
        assert secondary_charge_args is not None
        residual_export = abs(p1) + secondary_charge_args.args[0]
        assert residual_export == pytest.approx(0, abs=SmartMode.POWER_TOLERANCE)

    async def test_route_p1_update_writes_simulation_before_forced_route(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        intent, routing, setpoint = _mock_prepared_power_routing(manager, setpoint=200)
        time = datetime.now()

        with (
            patch.object(ZendureManager, "simulation", True),
            patch.object(manager, "writeSimulation") as write_simulation,
        ):
            routed = await manager._route_p1_update(200, time, force=True)

        assert routed is True
        write_simulation.assert_called_once_with(time, 200)
        _prepare_mock(manager).assert_called_once_with(200, time, setpoint)
        _execute_mock(manager).assert_awaited_once_with(intent, time, routing)

    def test_fast_p1_change_check_ignores_short_history_without_mutating(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.p1_history.clear()
        manager.p1_history.append(0)

        fast_change = manager._is_fast_p1_change(1000)

        assert fast_change is False
        assert list(manager.p1_history) == [0]

    def test_fast_p1_change_check_detects_large_jump_without_mutating(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.p1_history.clear()
        manager.p1_history.extend([0, 0])

        fast_change = manager._is_fast_p1_change(1000)

        assert fast_change is True
        assert list(manager.p1_history) == [0, 0]

    def test_record_p1_history_appends_without_reset(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.p1_history.clear()
        manager.p1_history.extend([10, 20])

        manager._record_p1_history(30)

        assert list(manager.p1_history) == [10, 20, 30]

    def test_record_p1_history_resets_existing_window(self, hass):
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.p1_history.clear()
        manager.p1_history.extend([10, 20])

        manager._record_p1_history(100, reset=True)

        assert list(manager.p1_history) == [100]

    async def test_p1_unit_factor_resolved_from_late_loading_kw_state(self, hass):
        """A kW P1 sensor that had no state at update_p1meter time still scales by 1000 when its state arrives."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.zero_fast = datetime.min
        manager.zero_next = datetime.min
        _mock_prepared_power_routing(manager)

        # At setup time sensor.power_actual is not in hass.states yet, so p1_factor starts at 1
        manager.update_p1meter("sensor.power_actual")
        assert manager.p1_factor == 1

        # Later, the P1 integration loads and reports 2.5 kW
        hass.states.async_set("sensor.power_actual", "2.5", {"unit_of_measurement": "kW"})
        kw_state = hass.states.get("sensor.power_actual")
        event = Mock()
        event.data = {"new_state": kw_state, "old_state": None, "entity_id": "sensor.power_actual"}

        assert manager._p1_value_from_event(event) == 2500
        assert manager.p1_factor == 1000

        with patch.object(manager, "_route_p1_update", new_callable=AsyncMock) as mock_route:
            await manager._force_routing_update()
            mock_route.assert_awaited_once()
            assert mock_route.await_args is not None
            assert mock_route.await_args.args[0] == 2500

    async def test_p1_and_total_solar_entities_follow_entity_registry_rename(self, hass):
        """Renaming the configured P1 or total solar entity updates config_entry.data and rebinds P1 tracking."""
        manager = make_manager(
            hass,
            config_data={
                **config_entry_data(),
                "p1meter": "sensor.old_p1",
                "total_solar": "sensor.old_solar",
            },
            operation=ManagerMode.MATCHING,
        )
        entry = manager.config_entry
        assert entry is not None
        cast("Any", entry).add_to_hass(hass)
        manager.update_p1meter("sensor.old_p1")

        rename_p1_event = Mock()
        rename_p1_event.data = {
            "action": "update",
            "entity_id": "sensor.new_p1",
            "old_entity_id": "sensor.old_p1",
            "changes": {"entity_id": "sensor.old_p1"},
        }
        with patch.object(manager, "update_p1meter", wraps=manager.update_p1meter) as spy_update:
            await manager._p1_entity_renamed(rename_p1_event)
            spy_update.assert_called_once_with("sensor.new_p1")

        assert entry.data["p1meter"] == "sensor.new_p1"
        assert entry.data["total_solar"] == "sensor.old_solar"

        rename_solar_event = Mock()
        rename_solar_event.data = {
            "action": "update",
            "entity_id": "sensor.new_solar",
            "old_entity_id": "sensor.old_solar",
            "changes": {"entity_id": "sensor.old_solar"},
        }
        await manager._p1_entity_renamed(rename_solar_event)
        assert entry.data["total_solar"] == "sensor.new_solar"

        manager.update_p1meter(None)
        assert manager.p1meterEvent is None
        assert manager._p1_registry_unsub is None


class TestP1RoutingSerialization:
    """Verify that P1 routing uses one current device-and-meter snapshot."""

    async def test_managed_device_polls_run_concurrently(self, hass):
        """Independent managed-device reports should be fetched at the same time."""
        first = make_device(hass, device_id="concurrent-poll-first")
        second = make_device(hass, device_id="concurrent-poll-second")
        manager = make_manager(hass, devices=(first, second), operation=ManagerMode.MATCHING)
        second_started = asyncio.Event()
        first_observed_second = asyncio.Event()

        async def first_poll() -> bool:
            await asyncio.sleep(0)
            if second_started.is_set():
                first_observed_second.set()
            return True

        async def second_poll() -> bool:
            second_started.set()
            return True

        first.power_get = AsyncMock(side_effect=first_poll)
        second.power_get = AsyncMock(side_effect=second_poll)

        setpoint = await manager._poll_devices_and_prepare_routing_state(100)

        assert setpoint == 100
        assert first_observed_second.is_set()
        first.power_get.assert_awaited_once()
        second.power_get.assert_awaited_once()

    async def test_poll_exception_waits_for_sibling_poll_before_propagating(self, hass):
        """An unexpected poll failure must not leave another device poll running."""
        first = make_device(hass, device_id="failing-concurrent-poll")
        second = make_device(hass, device_id="settling-concurrent-poll")
        manager = make_manager(hass, devices=(first, second), operation=ManagerMode.MATCHING)
        second_started = asyncio.Event()
        release_second = asyncio.Event()
        second_finished = asyncio.Event()
        error_message = "poll failed"

        async def failing_poll() -> bool:
            await asyncio.sleep(0)
            raise RuntimeError(error_message)

        async def settling_poll() -> bool:
            second_started.set()
            await release_second.wait()
            second_finished.set()
            return True

        first.power_get = AsyncMock(side_effect=failing_poll)
        second.power_get = AsyncMock(side_effect=settling_poll)

        poll_task = asyncio.create_task(manager._poll_devices_and_prepare_routing_state(100))
        for _ in range(3):
            await asyncio.sleep(0)

        completed_before_sibling = poll_task.done()
        release_second.set()
        with pytest.raises(RuntimeError, match=error_message):
            await poll_task

        assert second_started.is_set()
        assert completed_before_sibling is False
        assert second_finished.is_set()

    async def test_concurrent_fast_update_is_coalesced_into_active_poll(self, hass):
        """A newer P1 value must replace, rather than overlap, an active route."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="serialized-primary",
            device_name="serialized primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=80,
            ac_mode=AcMode.INPUT,
            home_input=0,
            battery_input=95,
        )
        primary.solarInput.update_value(95)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        poll_started = asyncio.Event()
        release_poll = asyncio.Event()
        poll_count = 0

        async def delayed_power_get() -> bool:
            nonlocal poll_count
            poll_count += 1
            poll_started.set()
            await release_poll.wait()
            primary.homeInput.update_value(363)
            primary.batteryInput.update_value(458)
            return True

        primary.power_get = AsyncMock(side_effect=delayed_power_get)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        first_time = datetime.now()

        first_route = asyncio.create_task(
            manager._route_p1_update(-196, first_time, force=True),
        )
        await poll_started.wait()
        middle_route = asyncio.create_task(
            manager._route_p1_update(100, first_time + timedelta(milliseconds=500)),
        )
        latest_route = asyncio.create_task(
            manager._route_p1_update(221, first_time + timedelta(seconds=1)),
        )
        await asyncio.sleep(0)
        release_poll.set()
        first_routed, middle_routed, latest_routed = await asyncio.gather(
            first_route,
            middle_route,
            latest_route,
        )

        assert first_routed is True
        assert middle_routed is False
        assert latest_routed is False
        assert poll_count == 1
        primary.power_charge.assert_awaited_once_with(-142)

    async def test_concurrent_updates_during_execution_route_latest_after_send(self, hass):
        """The latest P1 update during execution must receive a trailing route."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        manager.zero_fast = datetime.min
        manager.zero_next = datetime.min
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()
        trailing_execute_finished = asyncio.Event()
        execute_count = 0

        async def delayed_execute(*_args: Any) -> None:
            nonlocal execute_count
            execute_count += 1
            if execute_count == 1:
                first_execute_started.set()
                await release_first_execute.wait()
            else:
                trailing_execute_finished.set()

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        first_time = datetime.now()

        with (
            patch.object(SmartMode, "TIMEFAST", 0),
            patch.object(SmartMode, "TIMEZERO", 0),
            patch.object(SmartMode, "P1_MIN_UPDATE", timedelta(0)),
        ):
            first_route = asyncio.create_task(
                manager._route_p1_update(100, first_time, force=True),
            )
            await first_execute_started.wait()

            assert await manager._route_p1_update(160, first_time + timedelta(milliseconds=100)) is False
            assert await manager._route_p1_update(220, first_time + timedelta(milliseconds=200)) is False
            assert execute_count == 1
            assert manager._latest_p1 is not None
            assert manager._latest_p1.fast_change is True

            release_first_execute.set()
            assert await first_route is True
            await asyncio.wait_for(trailing_execute_finished.wait(), timeout=1)

        assert execute_count == 2
        assert _prepare_mock(manager).call_count == 2
        assert _prepare_mock(manager).call_args_list[-1].args[0] == 220

    async def test_execution_update_within_tolerance_needs_no_trailing_route(self, hass):
        """A late reading within device tolerance must not trigger another poll."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()

        async def delayed_execute(*_args: Any) -> None:
            first_execute_started.set()
            await release_first_execute.wait()

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        first_time = datetime.now()
        first_route = asyncio.create_task(
            manager._route_p1_update(100, first_time, force=True),
        )
        await first_execute_started.wait()

        assert await manager._route_p1_update(105, first_time + timedelta(milliseconds=100)) is False
        followup_task = manager._p1_followup_task
        assert followup_task is not None

        release_first_execute.set()
        assert await first_route is True
        await followup_task

        assert _prepare_mock(manager).call_count == 1
        assert manager._p1_consumed_generation == manager._p1_generation

    async def test_trailing_route_waits_for_existing_timing_boundary(self, hass):
        """Frequent readings must not start another poll before the routing deadline."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()
        followup_waiting = asyncio.Event()
        release_followup = asyncio.Event()
        trailing_execute_finished = asyncio.Event()
        execute_count = 0

        async def delayed_execute(*_args: Any) -> None:
            nonlocal execute_count
            execute_count += 1
            if execute_count == 1:
                first_execute_started.set()
                await release_first_execute.wait()
            else:
                trailing_execute_finished.set()

        async def controlled_followup_wait(delay: float) -> None:
            assert delay > 0
            followup_waiting.set()
            await release_followup.wait()
            manager._p1_last_route_finished = datetime.min
            manager.zero_fast = datetime.min
            manager.zero_next = datetime.min

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        manager._wait_for_p1_followup = AsyncMock(side_effect=controlled_followup_wait)
        first_time = datetime.now()

        first_route = asyncio.create_task(
            manager._route_p1_update(100, first_time, force=True),
        )
        await first_execute_started.wait()
        for offset, p1 in enumerate((120, 140, 180), start=1):
            assert (
                await manager._route_p1_update(
                    p1,
                    first_time + timedelta(milliseconds=offset * 10),
                )
                is False
            )

        release_first_execute.set()
        assert await first_route is True
        await followup_waiting.wait()
        assert execute_count == 1
        release_followup.set()
        await asyncio.wait_for(trailing_execute_finished.wait(), timeout=1)

        assert execute_count == 2
        assert _prepare_mock(manager).call_args_list[-1].args[0] == 180

    async def test_update_during_trailing_execution_gets_next_rate_limited_pass(self, hass):
        """A worker must send each pass before considering another pending value."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        second_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()
        release_second_execute = asyncio.Event()
        third_execute_finished = asyncio.Event()
        execute_count = 0

        async def delayed_execute(*_args: Any) -> None:
            nonlocal execute_count
            execute_count += 1
            if execute_count == 1:
                first_execute_started.set()
                await release_first_execute.wait()
            elif execute_count == 2:
                second_execute_started.set()
                await release_second_execute.wait()
            else:
                third_execute_finished.set()

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        first_time = datetime.now()

        with (
            patch.object(SmartMode, "TIMEFAST", 0),
            patch.object(SmartMode, "TIMEZERO", 0),
            patch.object(SmartMode, "P1_MIN_UPDATE", timedelta(0)),
        ):
            first_route = asyncio.create_task(
                manager._route_p1_update(100, first_time, force=True),
            )
            await first_execute_started.wait()
            assert await manager._route_p1_update(200, first_time + timedelta(milliseconds=100)) is False
            followup_task = manager._p1_followup_task
            assert followup_task is not None

            release_first_execute.set()
            assert await first_route is True
            await second_execute_started.wait()
            assert execute_count == 2

            assert await manager._route_p1_update(300, first_time + timedelta(milliseconds=200)) is False
            assert execute_count == 2
            release_second_execute.set()
            await asyncio.wait_for(third_execute_finished.wait(), timeout=1)
            await followup_task

        assert execute_count == 3
        assert [args.args[0] for args in _prepare_mock(manager).call_args_list] == [100, 200, 300]

    async def test_forced_route_consumes_sleeping_trailing_update(self, hass):
        """A forced route must make a scheduled trailing route redundant."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()
        execute_count = 0

        async def delayed_execute(*_args: Any) -> None:
            nonlocal execute_count
            execute_count += 1
            if execute_count == 1:
                first_execute_started.set()
                await release_first_execute.wait()

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        first_time = datetime.now()
        first_route = asyncio.create_task(
            manager._route_p1_update(100, first_time, force=True),
        )
        await first_execute_started.wait()
        assert await manager._route_p1_update(200, first_time + timedelta(milliseconds=100)) is False
        followup_task = manager._p1_followup_task
        assert followup_task is not None

        release_first_execute.set()
        assert await first_route is True
        assert await manager._route_p1_update(250, first_time + timedelta(milliseconds=200), force=True) is True
        await followup_task

        assert execute_count == 2
        assert [args.args[0] for args in _prepare_mock(manager).call_args_list] == [100, 250]

    async def test_removing_p1_meter_cancels_pending_trailing_route(self, hass):
        """Removing the meter must discard a trailing reading and stop its worker."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        _mock_prepared_power_routing(manager, setpoint=100)
        first_execute_started = asyncio.Event()
        release_first_execute = asyncio.Event()

        async def delayed_execute(*_args: Any) -> None:
            first_execute_started.set()
            await release_first_execute.wait()

        manager._execute_power_routing = AsyncMock(side_effect=delayed_execute)
        first_time = datetime.now()
        first_route = asyncio.create_task(
            manager._route_p1_update(100, first_time, force=True),
        )
        await first_execute_started.wait()
        assert await manager._route_p1_update(200, first_time + timedelta(milliseconds=100)) is False
        followup_task = manager._p1_followup_task
        assert followup_task is not None

        manager.update_p1meter(None)
        with pytest.raises(asyncio.CancelledError):
            await followup_task

        release_first_execute.set()
        assert await first_route is True
        assert manager._p1_followup_task is None
        assert manager._latest_p1 is None
        assert _prepare_mock(manager).call_count == 1

    async def test_turning_manager_off_cancels_pending_trailing_worker(self, hass):
        """Manager off must cancel pending work even without a registered P1 meter."""
        manager = make_manager(hass, operation=ManagerMode.MATCHING)
        never_finished = asyncio.Event()
        followup_task = hass.async_create_task(never_finished.wait())
        manager._p1_followup_task = followup_task
        operation = Mock()
        operation.value = ManagerMode.OFF.value

        await manager.update_operation(operation, ManagerMode.OFF.value)

        with pytest.raises(asyncio.CancelledError):
            await followup_task
        assert manager.operation is ManagerMode.OFF
        assert manager._p1_followup_task is None

    async def test_forced_update_waits_for_active_route(self, hass):
        """A forced update must run after, rather than overlap, an active route."""
        primary = make_device(hass, device_id="serialized-forced-primary", level=50)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        first_poll_started = asyncio.Event()
        release_first_poll = asyncio.Event()
        active_polls = 0
        maximum_active_polls = 0
        poll_count = 0

        async def delayed_first_power_get() -> bool:
            nonlocal active_polls, maximum_active_polls, poll_count
            poll_count += 1
            active_polls += 1
            maximum_active_polls = max(maximum_active_polls, active_polls)
            if poll_count == 1:
                first_poll_started.set()
                await release_first_poll.wait()
            active_polls -= 1
            return True

        primary.power_get = AsyncMock(side_effect=delayed_first_power_get)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        first_time = datetime.now()

        first_route = asyncio.create_task(
            manager._route_p1_update(100, first_time, force=True),
        )
        await first_poll_started.wait()
        forced_route = asyncio.create_task(
            manager._route_p1_update(200, first_time + timedelta(seconds=1), force=True),
        )
        await asyncio.sleep(0)

        assert poll_count == 1

        release_first_poll.set()
        assert await asyncio.gather(first_route, forced_route) == [True, True]
        assert poll_count == 2
        assert maximum_active_polls == 1

    async def test_unused_device_is_not_polled_by_p1_routing(self, hass):
        """An unmanaged device must not delay or participate in a routing cycle."""
        primary = make_device(hass, device_id="managed-primary", level=50)
        unused = make_device(hass, device_id="unused-peer", level=50)
        unused.fuseGroup.update_value(0)
        manager = make_manager(
            hass,
            devices=(primary, unused),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        unused.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        unused.power_charge = AsyncMock(side_effect=lambda power: power)
        unused.power_discharge = AsyncMock(side_effect=lambda power: power)

        await manager._route_p1_update(100, datetime.now(), force=True)

        primary.power_get.assert_awaited_once()
        unused.power_get.assert_not_awaited()
        unused.power_charge.assert_not_awaited()
        unused.power_discharge.assert_not_awaited()

    async def test_unused_pv_does_not_enable_charge_lag_fast_path(self, hass):
        """PV on an unmanaged device must not bypass the routing debounce."""
        primary = make_device(hass, device_id="managed-fast-primary", level=50)
        unused = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="unused-fast-peer",
            product_model="SolarFlow 800 Pro",
            level=50,
            ac_mode=AcMode.INPUT,
            battery_input=300,
        )
        unused.solarInput.update_value(300)
        unused.fuseGroup.update_value(0)
        manager = make_manager(
            hass,
            devices=(primary, unused),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        now = datetime.now()
        manager.zero_fast = now + timedelta(seconds=SmartMode.TIMEFAST)
        manager.zero_next = now + timedelta(seconds=SmartMode.TIMEZERO)
        manager.p1_charge_lag_last_update = now - SmartMode.P1_MIN_UPDATE
        _mock_prepared_power_routing(manager)

        routed = await manager._route_p1_update(150, now)

        assert routed is False
        _prepare_mock(manager).assert_not_called()


class TestP1SpikeFilter:
    """Verify optional short upward P1 spike suppression."""

    SPIKE_POWER = 1000
    DEFAULT_THRESHOLD = 800
    HIGH_THRESHOLD = 1200
    DEFAULT_DURATION = 3

    @staticmethod
    def _enable_spike_filter(
        manager,
        *,
        threshold: int = DEFAULT_THRESHOLD,
        duration: float = DEFAULT_DURATION,
    ) -> None:
        manager.p1_history.clear()
        manager.p1_history.extend([0, 0])
        manager.spike_filter.update_value(1)
        manager.spike_filter_threshold.update_value(threshold)
        manager.spike_filter_duration.update_value(duration)

    async def test_suppresses_upward_spike_before_duration(self, hass):
        manager = make_manager(hass)
        self._enable_spike_filter(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))

        _prepare_mock(manager).assert_not_called()
        assert list(manager.p1_history) == [0, 0]
        assert manager.p1_spike_started is not None
        assert manager._p1_generation == 0
        assert manager._latest_p1 is None
        assert manager._p1_followup_task is None

    async def test_fast_change_routes_sustained_spike_after_duration(self, hass):
        manager = make_manager(hass)
        self._enable_spike_filter(manager)
        manager.zero_fast = datetime.min
        manager.zero_next = datetime.now() + timedelta(seconds=SmartMode.TIMEZERO)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))
        assert list(manager.p1_history) == [0, 0]
        assert manager.p1_spike_started is not None
        manager.p1_spike_started = datetime.now() - timedelta(seconds=4)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))

        _prepare_mock(manager).assert_called_once()
        await_args = _prepare_mock(manager).call_args
        assert await_args is not None
        assert await_args.args[0] == self.SPIKE_POWER
        assert manager.p1_spike_started is None
        assert list(manager.p1_history) == [self.SPIKE_POWER]

    async def test_drops_spike_candidate_when_reading_returns_before_duration(self, hass):
        manager = make_manager(hass)
        self._enable_spike_filter(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))
        await manager._p1_changed(make_p1_event(0))

        _prepare_mock(manager).assert_called_once()
        await_args = _prepare_mock(manager).call_args
        assert await_args is not None
        assert await_args.args[0] == 0
        assert manager.p1_spike_started is None

    async def test_uses_configured_threshold(self, hass):
        manager = make_manager(hass)
        self._enable_spike_filter(manager, threshold=self.HIGH_THRESHOLD)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))

        _prepare_mock(manager).assert_called_once()
        assert manager.p1_spike_started is None

    async def test_filter_switch_off_preserves_existing_p1_handling(self, hass):
        manager = make_manager(hass)
        manager.p1_history.clear()
        manager.p1_history.extend([0, 0])
        manager.spike_filter.update_value(0)
        manager.spike_filter_threshold.update_value(self.DEFAULT_THRESHOLD)
        manager.spike_filter_duration.update_value(self.DEFAULT_DURATION)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))

        _prepare_mock(manager).assert_called_once()
        assert manager.p1_spike_started is None

    async def test_turning_filter_off_clears_pending_candidate(self, hass):
        manager = make_manager(hass)
        self._enable_spike_filter(manager)

        await manager._p1_changed(make_p1_event(self.SPIKE_POWER))
        assert manager.p1_spike_started is not None

        await manager.spike_filter.async_turn_off()

        assert manager.spike_filter.is_on is False
        assert manager.p1_spike_started is None


class TestP1ChargeLagFastPath:
    """Verify active charge correction can bypass normal P1 debounce."""

    @staticmethod
    def _block_normal_p1_debounce(manager) -> None:
        now = datetime.now()
        manager.zero_next = now + timedelta(seconds=SmartMode.TIMEZERO)
        manager.zero_fast = now + timedelta(seconds=SmartMode.TIMEFAST)
        manager.p1_charge_lag_last_update = now - SmartMode.P1_MIN_UPDATE

    @pytest.mark.parametrize("p1_value", [pytest.param(150, id="import"), pytest.param(-100, id="export")])
    async def test_active_charge_deviation_bypasses_p1_debounce(self, hass, p1_value):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-fast-charge-{p1_value}",
            device_name=f"sf800 pro fast charge {p1_value}",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        last_charge_lag_update = manager.p1_charge_lag_last_update
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(p1_value))

        _prepare_mock(manager).assert_called_once()
        await_args = _prepare_mock(manager).call_args
        assert await_args is not None
        assert await_args.args[0] == p1_value
        assert manager.p1_charge_lag_last_update > last_charge_lag_update

    async def test_active_charge_deviation_without_primary_keeps_existing_p1_debounce(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-charge-without-primary",
            device_name="sf800 pro fast charge without primary",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_not_called()

    @pytest.mark.parametrize("charging_device_is_primary", [True, False])
    async def test_charge_telemetry_bypasses_p1_debounce_without_previous_manager_bucket(
        self,
        hass,
        charging_device_is_primary,
    ):
        p1_value = 150
        charging = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-fast-telemetry-charge-{charging_device_is_primary}",
            device_name=f"sf800 pro fast telemetry charge {charging_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=600,
            output_limit=0,
            home_input=600,
            battery_input=600,
        )
        charging.solarInput.update_value(100)
        full_bypass = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-fast-telemetry-full-{charging_device_is_primary}",
            device_name=f"sf800 pro fast telemetry full {charging_device_is_primary}",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_output=200,
        )
        full_bypass.solarInput.update_value(700)
        full_bypass.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(charging, full_bypass),
            operation=ManagerMode.MATCHING,
            primary_device_id=charging.deviceId if charging_device_is_primary else full_bypass.deviceId,
        )
        self._block_normal_p1_debounce(manager)
        last_charge_lag_update = manager.p1_charge_lag_last_update
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(p1_value))

        _prepare_mock(manager).assert_called_once()
        await_args = _prepare_mock(manager).call_args
        assert await_args is not None
        assert await_args.args[0] == p1_value
        assert manager.p1_charge_lag_last_update > last_charge_lag_update

    async def test_first_charge_lag_deviation_after_normal_update_bypasses_p1_debounce(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-charge-after-normal-update",
            device_name="sf800 pro fast charge after normal update",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        self._block_normal_p1_debounce(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_called_once()

    async def test_active_charge_without_pv_keeps_existing_p1_debounce(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-charge-without-pv",
            device_name="sf800 pro fast charge without pv",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_not_called()

    async def test_bypassing_primary_with_charge_candidate_bypasses_p1_debounce(self, hass):
        p1_value = -100
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-bypass-primary",
            device_name="sf800 pro fast bypass primary",
            product_model="SolarFlow 800 Pro",
            level=100,
            home_output=200,
        )
        primary.solarInput.update_value(200)
        primary.byPass.update_value(1)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-bypass-secondary",
            device_name="sf800 pro fast bypass secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            discharge_devices=(primary,),
            idle_devices=(secondary,),
        )
        self._block_normal_p1_debounce(manager)
        last_charge_lag_update = manager.p1_charge_lag_last_update
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(p1_value))

        _prepare_mock(manager).assert_called_once()
        await_args = _prepare_mock(manager).call_args
        assert await_args is not None
        assert await_args.args[0] == p1_value
        assert manager.p1_charge_lag_last_update > last_charge_lag_update

    @pytest.mark.parametrize(
        "p1_value",
        [
            pytest.param(20, id="positive-edge"),
            pytest.param(-20, id="negative-edge"),
            pytest.param(10, id="positive-small"),
            pytest.param(-10, id="negative-small"),
        ],
    )
    async def test_charge_lag_deadband_keeps_existing_p1_debounce(self, hass, p1_value):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-fast-deadband-{p1_value}",
            device_name=f"sf800 pro fast deadband {p1_value}",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(p1_value))

        _prepare_mock(manager).assert_not_called()

    async def test_charge_lag_fast_path_respects_minimum_p1_interval(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-charge-min-interval",
            device_name="sf800 pro fast charge min interval",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        manager.p1_charge_lag_last_update = datetime.now()
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_not_called()

    async def test_charge_lag_fast_path_respects_last_route_interval(self, hass):
        """A fast correction must not immediately follow another routed command."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-charge-last-route",
            device_name="sf800 pro fast charge last route",
            product_model="SolarFlow 800 Pro",
            level=60,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
            home_input=300,
            battery_input=300,
        )
        device.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            charge_devices=(device,),
        )
        self._block_normal_p1_debounce(manager)
        manager.p1_charge_lag_last_update = datetime.min
        manager._p1_last_route_finished = datetime.now()
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_not_called()

    async def test_charge_lag_fast_path_requires_active_charge_state(self, hass):
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-fast-no-charge-state",
            device_name="sf800 pro fast no charge state",
            product_model="SolarFlow 800 Pro",
            level=60,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        self._block_normal_p1_debounce(manager)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(150))

        _prepare_mock(manager).assert_not_called()


class TestP1ExportTrimFastPath:
    """Verify strong export can trim active battery output without starting charge."""

    @staticmethod
    def _block_normal_p1_debounce(manager, p1_value: int) -> None:
        now = datetime.now()
        manager.zero_next = now + timedelta(seconds=SmartMode.TIMEZERO)
        manager.zero_fast = now + timedelta(seconds=SmartMode.TIMEFAST)
        manager.p1_export_trim_last_update = now - SmartMode.P1_MIN_UPDATE
        manager.p1_history.clear()
        manager.p1_history.extend([p1_value, p1_value])

    @pytest.mark.parametrize("operation", [ManagerMode.MATCHING, ManagerMode.MATCHING_DISCHARGE])
    async def test_strong_export_bypasses_p1_debounce_and_trims_output_without_charging(self, hass, operation):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-export-trim-primary-{operation.name.lower()}",
            device_name=f"sf800 pro export trim primary {operation.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=800,
            battery_output=700,
        )
        primary.solarInput.update_value(100)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"sf800-pro-export-trim-recovering-secondary-{operation.name.lower()}",
            device_name=f"sf800 pro export trim recovering secondary {operation.name.lower()}",
            product_model="SolarFlow 800 Pro",
            level=13,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=80,
        )
        secondary.solarInput.update_value(90)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=operation,
            discharge_recovery_margin=5,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -650)
        last_export_trim_update = manager.p1_export_trim_last_update
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        routed = await manager._p1_changed(make_p1_event(-650))

        assert routed is True
        assert manager.p1_export_trim_last_update > last_export_trim_update
        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(150)
        secondary.power_discharge.assert_awaited_once_with(80)

    async def test_strong_export_trim_to_zero_stays_on_output_path(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-trim-zero-primary",
            device_name="sf800 pro export trim zero primary",
            product_model="SolarFlow 800 Pro",
            level=80,
            min_soc=5,
            reserve=10,
            soc_set=100,
            home_output=300,
            battery_output=300,
        )
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -500)
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        routed = await manager._p1_changed(make_p1_event(-500))

        assert routed is True
        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(0)

    async def test_small_export_keeps_existing_p1_debounce(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-trim-small-export",
            device_name="sf800 pro export trim small export",
            product_model="SolarFlow 800 Pro",
            level=80,
            home_output=800,
            battery_output=700,
        )
        primary.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -100)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(-100))

        _prepare_mock(manager).assert_not_called()

    async def test_pv_only_export_keeps_existing_p1_debounce(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-trim-pv-only",
            device_name="sf800 pro export trim pv only",
            product_model="SolarFlow 800 Pro",
            level=80,
            home_output=100,
            battery_output=0,
        )
        primary.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -650)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(-650))

        _prepare_mock(manager).assert_not_called()

    async def test_unsupported_mode_keeps_existing_p1_debounce(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-trim-unsupported-mode",
            device_name="sf800 pro export trim unsupported mode",
            product_model="SolarFlow 800 Pro",
            level=80,
            home_output=800,
            battery_output=700,
        )
        primary.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING_CHARGE,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -650)
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(-650))

        _prepare_mock(manager).assert_not_called()

    async def test_export_trim_fast_path_respects_minimum_p1_interval(self, hass):
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-export-trim-min-interval",
            device_name="sf800 pro export trim min interval",
            product_model="SolarFlow 800 Pro",
            level=80,
            home_output=800,
            battery_output=700,
        )
        primary.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        self._block_normal_p1_debounce(manager, -650)
        manager.p1_export_trim_last_update = datetime.now()
        _mock_prepared_power_routing(manager)

        await manager._p1_changed(make_p1_event(-650))

        _prepare_mock(manager).assert_not_called()


class TestZeroFastRecovery:
    """Verify that zero_fast is always restored after power distribution calls."""

    async def test_p1_changed_resets_zero_fast_after_successful_routing_pipeline(self, hass):
        """zero_fast must not stay at datetime.max after a normal _p1_changed cycle."""
        device = make_device(hass, level=50, home_output=100, battery_output=100)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        # Ensure the debounce window is open
        manager.zero_next = datetime.min
        manager.zero_fast = datetime.min

        state = Mock()
        state.state = "100"
        event_data = {"new_state": state, "old_state": None, "entity_id": "sensor.power_actual"}
        event = Mock()
        event.data = event_data

        await manager._p1_changed(event)

        assert manager.zero_fast != datetime.max
        assert manager.zero_fast < datetime.now() + timedelta(seconds=10)
        assert manager._p1_routing_lock.locked() is False

    async def test_p1_changed_resets_zero_fast_after_routing_stage_raises(self, hass):
        """zero_fast must be restored even when a routing pipeline stage raises an exception."""
        device = make_device(hass, level=50)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
        )
        manager.zero_next = datetime.min
        manager.zero_fast = datetime.min

        state = Mock()
        state.state = "100"
        event = Mock()
        event.data = {"new_state": state, "old_state": None, "entity_id": "sensor.power_actual"}

        with patch.object(manager, "_poll_devices_and_prepare_routing_state", side_effect=RuntimeError("boom")):
            await manager._p1_changed(event)

        assert manager.zero_fast != datetime.max
        assert manager.zero_fast < datetime.now() + timedelta(seconds=10)

    async def test_p1_changed_resets_zero_fast_after_cancelled_error(self, hass):
        """zero_fast must be restored even when a routing pipeline stage is cancelled."""
        device = make_device(hass, level=50)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
        )
        manager.zero_next = datetime.min
        manager.zero_fast = datetime.min

        state = Mock()
        state.state = "100"
        event = Mock()
        event.data = {"new_state": state, "old_state": None, "entity_id": "sensor.power_actual"}

        with (
            patch.object(manager, "_poll_devices_and_prepare_routing_state", side_effect=asyncio.CancelledError),
            pytest.raises(asyncio.CancelledError),
        ):
            await manager._p1_changed(event)

        assert manager.zero_fast != datetime.max
        assert manager.zero_fast < datetime.now() + timedelta(seconds=10)
        assert manager._p1_routing_lock.locked() is False

    async def test_update_primary_device_resets_zero_fast(self, hass):
        """zero_fast must not remain at datetime.max after update_primary_device runs."""
        device = make_device(
            hass,
            device_id="primary",
            device_name="primary",
            level=50,
            home_output=100,
            battery_output=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        # Simulate HA returning a P1 state
        p1_state = Mock()
        p1_state.state = "200"
        p1_state.attributes = {"unit_of_measurement": "W"}
        manager.hass.states = Mock()
        manager.hass.states.get = Mock(return_value=p1_state)

        manager.zero_fast = datetime.min

        await manager.update_primary_device(manager.primarydevice, device.deviceId)

        assert manager.zero_fast != datetime.max
        assert manager.zero_fast < datetime.now() + timedelta(seconds=10)

    async def test_update_primary_device_resets_zero_fast_on_error(self, hass):
        """zero_fast must be restored even when a forced routing stage raises during update_primary_device."""
        device = make_device(
            hass,
            device_id="primary",
            device_name="primary",
            level=50,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )

        p1_state = Mock()
        p1_state.state = "200"
        p1_state.attributes = {"unit_of_measurement": "W"}
        manager.hass.states = Mock()
        manager.hass.states.get = Mock(return_value=p1_state)

        manager.zero_fast = datetime.min

        with (
            patch.object(manager, "_poll_devices_and_prepare_routing_state", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            await manager.update_primary_device(manager.primarydevice, device.deviceId)

        assert manager.zero_fast != datetime.max
        assert manager.zero_fast < datetime.now() + timedelta(seconds=10)


class TestNearFullChargeTaper:
    """Manager routing tests for near-full (SOCNEARLYFULL) charge taper behavior."""

    async def test_tapered_secondary_deducts_own_pv_from_primary_overflow_capacity(self, hass):
        """A secondary may absorb primary taper overflow only within its remaining AC headroom."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-taper-overflow-source",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=300,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(300)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-taper-overflow-target",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=100,
            max_cell_voltage=3.54,
        )
        secondary.solarInput.update_value(100)
        FuseGroup("group-tapered-secondary-overflow", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -400, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        assert secondary.state is DeviceState.SOCNEARLYFULL
        primary.power_discharge.assert_awaited_once_with(150)
        secondary.power_charge.assert_awaited_once_with(-50)

    async def test_standard_weighted_input_respects_taper_headroom_after_local_pv(self, hass):
        """Weighted input without a selected primary must honor the combined PV and AC taper."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="standard-tapered-input",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=200,
            max_cell_voltage=3.54,
        )
        device.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -200, datetime.now())

        assert device.state is DeviceState.SOCNEARLYFULL
        device.power_charge.assert_awaited_once_with(-50)

    async def test_weighted_input_routes_taper_remainder_to_an_eligible_device(self, hass):
        """Power rejected by a taper cap should remain available to another charge device."""
        tapered = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="weighted-tapered-input",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=50,
            home_input=50,
            battery_input=150,
            max_cell_voltage=3.54,
        )
        tapered.solarInput.update_value(100)
        available = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="weighted-available-input",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=100,
        )
        FuseGroup("group-weighted-taper-remainder", 800, -1200, [tapered, available])
        manager = make_manager(
            hass,
            devices=(tapered, available),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
        )
        tapered.power_get = AsyncMock(return_value=True)
        available.power_get = AsyncMock(return_value=True)
        tapered.power_charge = AsyncMock(side_effect=lambda power: power)
        available.power_charge = AsyncMock(side_effect=lambda power: power)
        tapered.power_discharge = AsyncMock(side_effect=lambda power: power)
        available.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -350, datetime.now())

        tapered.power_charge.assert_awaited_once_with(-50)
        available.power_charge.assert_awaited_once_with(-550)

    async def test_standard_weighted_input_stops_at_zero_taper_headroom(self, hass):
        """Local PV filling the taper allowance must leave no capacity for AC input."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="standard-zero-taper-headroom",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=250,
            max_cell_voltage=3.54,
        )
        device.solarInput.update_value(150)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -100, datetime.now())

        assert device.state is DeviceState.SOCNEARLYFULL
        device.power_charge.assert_awaited_once_with(0)

    async def test_idle_tapered_device_is_not_started_beyond_small_headroom(self, hass):
        """Idle startup must skip a tapering device whose AC headroom is below startup power."""
        active = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="active-normal-input",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=100,
        )
        tapered_idle = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="idle-small-taper-headroom",
            product_model="SolarFlow 800 Pro",
            level=40,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            max_cell_voltage=3.60,
        )
        available_idle = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="idle-available-headroom",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
        )
        manager = make_manager(
            hass,
            devices=(active, tapered_idle, available_idle),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
        )
        active.power_get = AsyncMock(return_value=True)
        tapered_idle.power_get = AsyncMock(return_value=True)
        available_idle.power_get = AsyncMock(return_value=True)
        active.power_charge = AsyncMock(side_effect=lambda power: power)
        tapered_idle.power_charge = AsyncMock(side_effect=lambda power: power)
        available_idle.power_charge = AsyncMock(side_effect=lambda power: power)
        active.power_discharge = AsyncMock(side_effect=lambda power: power)
        tapered_idle.power_discharge = AsyncMock(side_effect=lambda power: power)
        available_idle.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -1000, datetime.now())

        assert tapered_idle.state is DeviceState.SOCNEARLYFULL
        tapered_idle.power_charge.assert_not_awaited()
        available_idle.power_charge.assert_awaited_once_with(-SmartMode.POWER_START)

    async def test_near_full_input_accounts_for_local_pv_before_applying_taper(self, hass):
        """A tapered input target should cover only the battery headroom left after local PV."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-nearlyfull-local-pv-input",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            home_input=200,
            battery_input=257,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(57)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-active-input",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=100,
        )
        FuseGroup("group-nearlyfull-local-pv-input", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert primary.state is DeviceState.SOCNEARLYFULL
        primary.power_charge.assert_awaited_once_with(-93)
        primary.power_discharge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once_with(-207)

    async def test_near_full_input_stays_below_available_taper_headroom(self, hass):
        """A small charge allocation should not be raised to the available taper headroom."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-limited-input",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=60,
            home_input=60,
            battery_input=117,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(57)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 30, datetime.now())

        primary.power_charge.assert_awaited_once_with(-30)
        primary.power_discharge.assert_not_awaited()

    async def test_near_full_input_stops_when_local_pv_fills_taper(self, hass):
        """AC input should stop when local PV alone fills the battery taper allowance."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-zero-input-headroom",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=300,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(200)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(50)

    async def test_near_full_input_switches_to_output_when_local_pv_exceeds_taper(self, hass):
        """PV above the taper should become home output rather than additional battery charge."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-nearlyfull-pv-output",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=200,
            home_input=200,
            battery_input=457,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(257)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-balkon-pv-output-peer",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=100,
            home_input=100,
            battery_input=100,
        )
        FuseGroup("group-nearlyfull-pv-output", 800, -1200, [primary, secondary])
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(107)
        secondary.power_charge.assert_awaited_once_with(-407)

    async def test_household_demand_raises_near_full_output_above_taper_floor(self, hass):
        """Household demand should raise output above the minimum required by the taper."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-demand-output",
            product_model="SolarFlow 800 Pro",
            level=99,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            output_limit=250,
            home_output=250,
            battery_input=50,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(250)

    async def test_near_full_sf800_pro_output_accounts_for_local_pv_taper(self, hass):
        """Local PV already flowing into the battery should raise the output target to honor taper."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-local-pv-output",
            product_model="SolarFlow 800 Pro",
            level=98,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            battery_input=322,
            output_limit=250,
            max_cell_voltage=3.54,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert device.state is DeviceState.SOCNEARLYFULL
        device.power_discharge.assert_awaited_once_with(422)

    async def test_near_full_sf800_pro_is_not_bypassed_when_reduced_to_zero(self, hass):
        """A near-full SF800 Pro should NOT switch to bypass; bypass is reserved for SOCFULL."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-nobypass",
            product_model="SolarFlow 800 Pro",
            level=98,
            soc_set=100,
            home_input=100,
            max_cell_voltage=3.54,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_bypass = AsyncMock(return_value=0)
        device.power_discharge = AsyncMock(return_value=0)
        device.power_charge = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        assert device.state is DeviceState.SOCNEARLYFULL
        device.power_bypass.assert_not_awaited()

    async def test_near_full_sf800_pro_discharge_is_not_restricted(self, hass):
        """A near-full SF800 Pro should discharge normally — SOCNEARLYFULL does not block discharge."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-nearlyfull-discharge",
            product_model="SolarFlow 800 Pro",
            level=97,
            soc_set=100,
            home_output=100,
            max_cell_voltage=3.54,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId,
            discharge_devices=(device,),
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        device.power_bypass = AsyncMock(return_value=0)

        await _run_prepared_power_routing(manager, 300, datetime.now())

        assert device.state is DeviceState.SOCNEARLYFULL
        device.power_discharge.assert_awaited_once()
        called_power = device.power_discharge.call_args[0][0]
        assert called_power > 0


class TestPowerTransitionGates:
    """Verify automatic AC direction changes require sustained useful energy."""

    def test_legacy_charge_timer_does_not_stack_with_transition_gate(self, hass) -> None:
        device = make_device(hass)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime.now()

        assert manager._apply_charge_holdoff(-200, started, allow_charge=False) == -200
        assert manager.charge_time == started + timedelta(seconds=1)

    @pytest.mark.parametrize(
        ("direction", "power", "elapsed"),
        [
            pytest.param(_TransitionDirection.INPUT, 20, 10, id="input-20w-10s"),
            pytest.param(_TransitionDirection.INPUT, 40, 10, id="input-40w-10s"),
            pytest.param(_TransitionDirection.INPUT, 100, 10, id="input-100w-10s"),
            pytest.param(_TransitionDirection.OUTPUT, 20, 10, id="output-20w-10s"),
            pytest.param(_TransitionDirection.OUTPUT, 40, 5, id="output-40w-5s"),
            pytest.param(_TransitionDirection.OUTPUT, 100, 2, id="output-100w-2s"),
        ],
    )
    def test_gate_requires_200_ws_and_direction_minimum(self, hass, direction, power, elapsed) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT if direction is _TransitionDirection.INPUT else AcMode.INPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        assert manager._transition_gate_allows(device, direction, power, started) is False
        assert (
            manager._transition_gate_allows(
                device,
                direction,
                power,
                started + timedelta(seconds=elapsed - 0.001),
            )
            is False
        )
        assert (
            manager._transition_gate_allows(
                device,
                direction,
                power,
                started + timedelta(seconds=elapsed),
            )
            is True
        )

    @pytest.mark.parametrize("power", [0, 15])
    def test_gate_requires_strictly_more_than_15_w(self, hass, power) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        assert manager._transition_gate_allows(device, _TransitionDirection.INPUT, 40, started) is False
        assert (
            manager._transition_gate_allows(
                device,
                _TransitionDirection.INPUT,
                power,
                started + timedelta(seconds=5),
            )
            is False
        )
        assert not manager._transition_candidates

    def test_gate_integrates_varying_power_conservatively(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        assert manager._transition_gate_allows(device, _TransitionDirection.INPUT, 16, started) is False
        # Conservative integration credits min(16, 100) over the interval, so 160 Ws stays below the threshold.
        assert (
            manager._transition_gate_allows(
                device,
                _TransitionDirection.INPUT,
                100,
                started + timedelta(seconds=10),
            )
            is False
        )
        assert (
            manager._transition_gate_allows(
                device,
                _TransitionDirection.INPUT,
                100,
                started + timedelta(seconds=13),
            )
            is True
        )

    def test_stale_sample_gap_restarts_candidate(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        assert manager._transition_gate_allows(device, _TransitionDirection.OUTPUT, 100, started) is False
        assert (
            manager._transition_gate_allows(
                device,
                _TransitionDirection.OUTPUT,
                100,
                started + timedelta(seconds=16),
            )
            is False
        )
        candidate = next(iter(manager._transition_candidates.values()))
        assert candidate.started_at == started + timedelta(seconds=16)
        assert candidate.energy_ws == 0

    async def test_input_command_waits_without_stacking_legacy_holdoff(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        manager._routing_transition_time = started
        assert await manager._command_input(device, -40) == 0
        device.power_charge.assert_not_awaited()

        manager._routing_transition_time = started + timedelta(seconds=10)
        assert await manager._command_input(device, -40) == -40
        device.power_charge.assert_awaited_once_with(-40)

    async def test_output_command_uses_zero_charge_safe_harbor_before_switch(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.INPUT, home_input=100, input_limit=100)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        manager._routing_transition_time = started
        assert await manager._command_home_output(device, 100) == 0
        device.power_charge.assert_awaited_once_with(0)
        device.power_discharge.assert_not_awaited()

        device.homeInput.update_value(0)
        device.limitInput.update_value(0)
        manager._routing_transition_time = started + timedelta(seconds=2)
        assert await manager._command_home_output(device, 100) == 0
        manager._routing_transition_time = started + timedelta(seconds=4)
        assert await manager._command_home_output(device, 100) == 100
        device.power_discharge.assert_awaited_once_with(100)

    async def test_stale_input_limit_does_not_block_output_switch_without_measured_input(self, hass) -> None:
        """A requested input cap without actual intake must not reset output transition evidence."""
        device = make_device(hass, ac_mode=AcMode.INPUT, home_input=0, input_limit=8)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 13, 3, 1, 42, tzinfo=UTC)

        manager._routing_transition_time = started
        assert await manager._command_home_output(device, 100) == 0
        device.power_charge.assert_awaited_once_with(0)
        device.power_discharge.assert_not_awaited()

        manager._routing_transition_time = started + timedelta(seconds=2)
        assert await manager._command_home_output(device, 100) == 100
        device.power_discharge.assert_awaited_once_with(100)

    async def test_zero_output_keeps_an_input_mode_device_in_input(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        assert await manager._command_home_output(device, 0) == 0

        device.power_charge.assert_awaited_once_with(0)
        device.power_discharge.assert_not_awaited()

    def test_pending_gate_has_a_followup_deadline(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        started = datetime.now()
        sample = manager._new_p1_sample(-40, started)

        assert manager._transition_gate_allows(device, _TransitionDirection.INPUT, 40, started) is False
        manager._consume_p1_sample(sample, routed=True)

        assert manager._p1_followup_needed(sample) is True
        assert manager._p1_followup_due(sample) == started + timedelta(seconds=10)

    async def test_standard_routing_excludes_input_device_until_gate_releases(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT, input_limit=0, output_limit=0)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min.replace(tzinfo=UTC),
            transition_gates=True,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 9, 12, 0, tzinfo=UTC)

        await _run_prepared_power_routing(manager, -100, started)
        device.power_charge.assert_not_awaited()

        await _run_prepared_power_routing(manager, -100, started + timedelta(seconds=9.999))
        device.power_charge.assert_not_awaited()

        await _run_prepared_power_routing(manager, -100, started + timedelta(seconds=10))
        device.power_charge.assert_awaited_once_with(-100)

    async def test_manual_command_bypasses_transition_gate(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MANUAL,
            transition_gates=True,
        )
        device.power_charge = AsyncMock(side_effect=lambda power: power)

        assert await manager._command_input(device, -100) == -100
        device.power_charge.assert_awaited_once_with(-100)
        assert not manager._transition_candidates

    async def test_same_mode_limit_adjustments_are_immediate(self, hass) -> None:
        input_device = make_device(hass, device_id="input-device", ac_mode=AcMode.INPUT)
        output_device = make_device(hass, device_id="output-device", ac_mode=AcMode.OUTPUT)
        manager = make_manager(
            hass,
            devices=(input_device, output_device),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        input_device.power_charge = AsyncMock(side_effect=lambda power: power)
        output_device.power_discharge = AsyncMock(side_effect=lambda power: power)

        assert await manager._command_input(input_device, -40) == -40
        assert await manager._command_home_output(output_device, 40) == 40

        input_device.power_charge.assert_awaited_once_with(-40)
        output_device.power_discharge.assert_awaited_once_with(40)
        assert not manager._transition_candidates

    @pytest.mark.parametrize("selected_primary", [False, True], ids=["secondary", "selected-primary"])
    async def test_active_output_zero_holds_until_sustained_export_evidence(
        self,
        hass,
        selected_primary,
    ) -> None:
        device = make_device(
            hass,
            device_id=f"protected-output-{selected_primary}",
            ac_mode=AcMode.OUTPUT,
            home_output=100,
            output_limit=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            primary_device_id=device.deviceId if selected_primary else None,
            transition_gates=True,
        )
        device.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 13, 8, 13, tzinfo=UTC)

        manager._routing_transition_time = started
        assert await manager._command_home_output(device, 0, output_stop_evidence_w=100) == 60
        manager._routing_transition_time = started + timedelta(seconds=9.999)
        assert await manager._command_home_output(device, 0, output_stop_evidence_w=100) == 60
        manager._routing_transition_time = started + timedelta(seconds=10)
        assert await manager._command_home_output(device, 0, output_stop_evidence_w=100) == 0

        assert device.power_discharge.await_args_list == [call(60), call(60), call(0)]

    async def test_active_input_zero_holds_until_sustained_import_evidence(self, hass) -> None:
        device = make_device(
            hass,
            ac_mode=AcMode.INPUT,
            home_input=100,
            input_limit=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 13, 3, 1, 42, tzinfo=UTC)

        manager._routing_transition_time = started
        assert await manager._command_input(device, 0, input_stop_residual_w=100) == -60
        manager._routing_transition_time = started + timedelta(seconds=1.999)
        assert await manager._command_input(device, 0, input_stop_residual_w=100) == -60
        manager._routing_transition_time = started + timedelta(seconds=2)
        assert await manager._command_input(device, 0, input_stop_residual_w=100) == 0

        assert device.power_charge.await_args_list == [call(-60), call(-60), call(0)]

    async def test_stale_input_limit_with_zero_measured_intake_clears_immediately(self, hass) -> None:
        device = make_device(
            hass,
            ac_mode=AcMode.INPUT,
            home_input=0,
            input_limit=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        device.power_charge = AsyncMock(side_effect=lambda power: power)

        assert await manager._command_input(device, 0, input_stop_residual_w=100) == 0

        device.power_charge.assert_awaited_once_with(0)
        assert not manager._transition_candidates

    @pytest.mark.parametrize(
        ("operation", "protect_zero"),
        [
            pytest.param(ManagerMode.MANUAL, True, id="manual"),
            pytest.param(ManagerMode.OFF, True, id="off"),
            pytest.param(ManagerMode.STORE_SOLAR, False, id="strict-safety"),
        ],
    )
    async def test_immediate_output_stop_paths_bypass_flow_protection(
        self,
        hass,
        operation,
        protect_zero,
    ) -> None:
        device = make_device(hass, ac_mode=AcMode.OUTPUT, home_output=100, output_limit=100)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=operation,
            transition_gates=True,
        )
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        assert (
            await manager._command_home_output(
                device,
                0,
                output_stop_evidence_w=100,
                protect_zero=protect_zero,
            )
            == 0
        )

        device.power_discharge.assert_awaited_once_with(0)
        assert not manager._transition_candidates

    async def test_bypass_entry_waits_for_sustained_export_evidence(self, hass) -> None:
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="protected-bypass-zero",
            product_model="SolarFlow 800 Pro",
            level=100,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=100,
            output_limit=100,
        )
        device.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        device.power_bypass = AsyncMock(return_value=0)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        started = datetime(2026, 9, 23, 17, 48, 34, tzinfo=UTC)
        manager._routing_transition_time = started
        assert (
            await manager._command_home_output(
                device,
                0,
                allow_bypass_zero=True,
                output_stop_evidence_w=100,
            )
            == 60
        )
        manager._routing_transition_time = started + timedelta(seconds=9.999)
        assert (
            await manager._command_home_output(
                device,
                0,
                allow_bypass_zero=True,
                output_stop_evidence_w=100,
            )
            == 60
        )
        manager._routing_transition_time = started + timedelta(seconds=10)
        assert (
            await manager._command_home_output(
                device,
                0,
                allow_bypass_zero=True,
                output_stop_evidence_w=100,
            )
            == 0
        )

        device.power_discharge.assert_has_awaits([call(60), call(60)])
        device.power_bypass.assert_awaited_once_with()

    async def test_offline_output_zero_remains_immediate(self, hass) -> None:
        device = make_device(
            hass,
            ac_mode=AcMode.OUTPUT,
            home_output=100,
            output_limit=100,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        device.lastseen = datetime.min
        device.setStatus()
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        assert await manager._command_home_output(device, 0, output_stop_evidence_w=100) == 0

        device.power_discharge.assert_awaited_once_with(0)
        assert not manager._transition_candidates

    async def test_active_charge_bypasses_and_clears_spike_filter_candidate(self, hass) -> None:
        device = make_device(hass, ac_mode=AcMode.INPUT, home_input=100, input_limit=100)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        manager.spike_filter.update_value(1)
        manager.spike_filter_threshold.update_value(800)
        manager.spike_filter_duration.update_value(3)
        manager.zero_fast = datetime.min
        manager.zero_next = datetime.min
        _mock_prepared_power_routing(manager)

        routed = await manager._route_p1_update(1000, datetime.now())

        assert routed is True
        assert manager.p1_spike_started is None
        _execute_mock(manager).assert_awaited_once()


class TestHiddenPowerFlowInterruptions:
    """Protect useful same-direction flow from automatic zero commands."""

    async def test_no_primary_local_pv_charge_does_not_select_input_route(self, hass) -> None:
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-no-primary-local-pv",
            product_model="SolarFlow 800 Pro",
            ac_mode=AcMode.OUTPUT,
            home_output=300,
            output_limit=300,
            battery_input=200,
        )
        device.solarInput.update_value(500)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            charge_time=datetime.min,
            transition_gates=True,
        )
        device.power_get = AsyncMock(return_value=True)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -20, datetime.now())

        device.power_charge.assert_not_awaited()
        device.power_discharge.assert_awaited_once_with(280)

    async def test_fast_export_trim_preserves_primary_production_floor_before_load_spike(self, hass) -> None:
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="fast-trim-production-floor",
            product_model="SolarFlow 800 Pro",
            ac_mode=AcMode.OUTPUT,
            home_output=800,
            output_limit=800,
            battery_output=500,
        )
        primary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min.replace(tzinfo=UTC),
            transition_gates=True,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 12, 9, 0, 40, tzinfo=UTC)

        manager._reset_power_distribution_state()
        setpoint = await manager._poll_devices_and_prepare_routing_state(-616)
        intent, routing, _ = manager._prepare_power_routing(
            -616,
            started,
            setpoint,
            trim_home_output_only=True,
        )
        await manager._execute_power_routing(intent, started, routing)

        primary.power_discharge.assert_awaited_once_with(300)

        primary.power_discharge.reset_mock()
        primary.homeOutput.update_value(300)
        primary.limitOutput.update_value(300)
        primary.batteryOutput.update_value(0)
        await _run_prepared_power_routing(
            manager,
            1128,
            started.replace(tzinfo=None) + timedelta(seconds=3),
        )

        primary.power_discharge.assert_awaited_once_with(800)


class TestLowSocImmediatePromotion:
    """Low-SoC devices avoid AC input unless there is a real external source."""

    @pytest.mark.parametrize(("level", "state"), LOW_SOC_DEVICE_CASES)
    async def test_idle_low_soc_device_is_not_promoted_to_ac_input_for_small_meter_export(self, hass, level, state):
        """At-reserve devices should not switch to AC input for a small export alone."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="low-soc-primary",
            device_name="low soc primary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=15,
            soc_set=100,
            home_output=100,
            battery_input=100,
        )
        idle_low = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="low-soc-idle-secondary",
            device_name="low soc idle secondary",
            product_model="SolarFlow 800 Pro",
            level=level,
            min_soc=5,
            reserve=15,
            soc_set=100,
            battery_input=800,
        )
        assert idle_low.state is state

        manager = make_manager(
            hass,
            devices=(primary, idle_low),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        idle_low.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        idle_low.power_charge = AsyncMock(side_effect=lambda power: power)
        idle_low.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -49, datetime.now())

        if state == DeviceState.SOCEMPTY:
            idle_low.power_charge.assert_not_awaited()
            idle_low.power_discharge.assert_awaited_once_with(0)
        else:
            idle_low.power_charge.assert_not_awaited()
            idle_low.power_discharge.assert_not_awaited()

    async def test_recovery_primary_local_pv_does_not_start_input_without_external_source(self, hass):
        """The 13:45-style reserve-recovery primary should not switch to input for local PV only."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="source-gated-recovery-primary",
            device_name="source gated recovery primary",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=15,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
            battery_input=72,
        )
        primary.solarInput.update_value(72)
        primary.update_device_state(None, DeviceState.RESERVE_RECOVERY.value)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="source-gated-normal-secondary",
            device_name="source gated normal secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=15,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
            battery_input=80,
        )
        secondary.solarInput.update_value(80)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()

    async def test_already_input_device_exits_when_no_external_source_remains(self, hass):
        """A device already in input mode should switch back to output when only local PV remains."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="source-gated-input-primary",
            device_name="source gated input primary",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=15,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=1,
            output_limit=0,
            battery_input=17,
        )
        primary.solarInput.update_value(17)
        primary.update_device_state(None, DeviceState.RESERVE_RECOVERY.value)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="source-gated-input-secondary",
            device_name="source gated input secondary",
            product_model="SolarFlow 800 Pro",
            level=60,
            min_soc=5,
            reserve=15,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=180,
            home_output=180,
            battery_output=164,
        )
        secondary.solarInput.update_value(16)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 167, datetime.now())

        primary.power_charge.assert_not_awaited()
        assert call(0) in primary.power_discharge.await_args_list


class TestPrimaryNoLocalSolarDefers:
    """Primary that has no local solar defers charge allocation to a secondary with surplus."""

    async def test_primary_without_local_solar_defers_charge_to_secondary_with_surplus(self, hass):
        """Primary with no local solar defers charge allocation to secondary local surplus."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="no-solar-primary",
            device_name="no solar primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            home_input=300,  # currently charging from grid — no local solar
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="local-solar-secondary",
            device_name="local solar secondary",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            battery_input=300,
            ac_mode=AcMode.INPUT,
            input_limit=300,
            output_limit=0,
        )
        secondary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.now() + timedelta(seconds=30),  # holdoff active
            charge_devices=(primary,),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        # Primary should be zeroed; secondary absorbs the local surplus.
        primary.power_charge.assert_awaited_once_with(0)
        secondary.power_charge.assert_awaited_once()
        secondary_target = secondary.power_charge.call_args[0][0]
        assert secondary_target < 0

    async def test_blocked_primary_surplus_does_not_restart_secondary_ac_charge(self, hass):
        """
        Primary-local PV must not be transferred to secondary charging, and secondary-local PV stays local.

        The primary is already serving output and cannot switch to input.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="output-primary-local-surplus",
            device_name="output primary local surplus",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            battery_input=322,
            input_limit=0,
            output_limit=250,
        )
        primary.solarInput.update_value(572)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-own-small-surplus",
            device_name="secondary own small surplus",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            battery_input=72,
            input_limit=0,
            output_limit=0,
        )
        secondary.solarInput.update_value(72)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.now() + timedelta(seconds=30),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -8, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(250)
        secondary.power_charge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    @pytest.mark.parametrize(
        ("p1", "expected_output"),
        [
            pytest.param(-10, 252, id="ten-watts-ignored"),
            pytest.param(-11, 241, id="above-ten-watts-trims"),
            pytest.param(10, 262, id="import-does-not-trim"),
        ],
    )
    async def test_selected_primary_output_trim_uses_strict_export_threshold(self, hass, p1, expected_output):
        """Primary output is only trimmed when measured export is greater than 10 W."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"primary-output-trim-threshold-{p1}",
            device_name=f"primary output trim threshold {p1}",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=252,
            battery_input=88,
            input_limit=0,
            output_limit=252,
        )
        primary.solarInput.update_value(340)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=f"secondary-output-trim-threshold-{p1}",
            device_name=f"secondary output trim threshold {p1}",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            battery_input=200,
            output_limit=0,
        )
        secondary.solarInput.update_value(200)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, p1, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(expected_output)

    async def test_selected_primary_output_trim_reproduces_low_export_local_pv_pattern(self, hass):
        """A 10:12-style low export should reduce primary output without restarting secondary AC input."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-output-trim-low-export-pattern",
            device_name="primary output trim low export pattern",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=252,
            battery_input=88,
            input_limit=0,
            output_limit=252,
        )
        primary.solarInput.update_value(340)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-output-trim-low-export-pattern",
            device_name="secondary output trim low export pattern",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            battery_input=200,
            output_limit=0,
        )
        secondary.solarInput.update_value(200)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -43, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(209)
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.call_args.args[0] < 0
        secondary.power_discharge.assert_not_awaited()

    async def test_selected_primary_output_trim_reduces_non_local_charge_budget(self, hass):
        """Trimming output must not also keep AC charge that would create import."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-output-trim-no-import",
            device_name="primary output trim no import",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=252,
            battery_input=88,
            input_limit=0,
            output_limit=252,
        )
        primary.solarInput.update_value(340)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-output-trim-no-import",
            device_name="secondary output trim no import",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            battery_input=100,
            output_limit=0,
        )
        secondary.solarInput.update_value(100)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -143, datetime.now())

        primary.power_discharge.assert_awaited_once_with(109)
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.call_args.args[0] < 0

    async def test_blocked_primary_input_does_not_fall_back_to_weighted_secondary_charge(self, hass):
        """Gated selected-primary input must not fall back to weighted secondary charge."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="blocked-primary-input-output",
            device_name="blocked primary input output",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            battery_input=322,
            input_limit=0,
            output_limit=250,
        )
        primary.solarInput.update_value(572)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="active-secondary-local-charge-only",
            device_name="active secondary local charge only",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_input=72,
            battery_input=144,
            input_limit=72,
            output_limit=0,
        )
        secondary.solarInput.update_value(72)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        manager._reset_power_distribution_state()
        await manager._poll_devices_and_prepare_routing_state(-60)
        routing = manager._power_routing_snapshot(primary, primary_aware=True)

        await manager._apply_primary_input(-400, datetime.now(), routing, allow_selected_primary_input=False)

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(250)
        secondary.power_charge.assert_awaited_once_with(-72)
        secondary.power_discharge.assert_not_awaited()

    async def test_active_secondary_pv_input_is_not_counted_twice_as_ac_charge(self, hass):
        """An input-mode secondary keeps local PV by stopping duplicate AC input."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="export-shaped-primary",
            device_name="export shaped primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=462,
            battery_input=126,
            input_limit=0,
            output_limit=463,
        )
        primary.solarInput.update_value(588)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="export-shaped-secondary",
            device_name="export shaped secondary",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.INPUT,
            home_input=79,
            battery_input=158,
            input_limit=79,
            output_limit=0,
        )
        secondary.solarInput.update_value(79)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(462)
        secondary.power_charge.assert_awaited_once_with(-79)
        secondary.power_discharge.assert_not_awaited()

    async def test_idle_secondary_pv_input_is_not_restarted_as_ac_charge(self, hass):
        """A PV-only secondary should not be restarted as AC input after being zeroed."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="export-shaped-idle-primary",
            device_name="export shaped idle primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=462,
            battery_input=126,
            input_limit=0,
            output_limit=463,
        )
        primary.solarInput.update_value(588)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="export-shaped-idle-secondary",
            device_name="export shaped idle secondary",
            product_model="SolarFlow 800 Pro",
            level=40,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            battery_input=79,
            input_limit=0,
            output_limit=0,
        )
        secondary.solarInput.update_value(79)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
            discharge_devices=(primary,),
            idle_devices=(secondary,),
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.pwr_produced = -588
        secondary.pwr_produced = -79
        routing = manager._power_routing_snapshot(primary, primary_aware=True)

        await manager._apply_primary_input(-400, datetime.now(), routing, allow_selected_primary_input=False)

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()
        secondary.power_discharge.assert_not_awaited()

    async def test_secondary_local_solar_surplus_does_not_suppress_primary_battery_under_household_demand(self, hass):
        """
        Test secondary local PV surplus must not suppress primary battery discharge.

        Regression: secondary local PV surplus must not suppress primary battery discharge when household
        demand is unmet.

        Scenario mirrors the 2026-06-10 17:54 telemetry export:
        - Primary (k_balkon): OUTPUT mode, 247 W home output (192 W battery + 45 W solar), 50 % SoC
        - Secondary (wz_balkon): OUTPUT mode, 27 W home output (33 W solar), 6 W going into battery
        - p1 = -34 W (tiny grid export because solar slightly exceeds demand)

        The bug in _shape_primary_aware_setpoint incorrectly set setpoint = -6 (charge mode)
        because protects_selected_primary_floor was True and charge_without_primary_floor = 6 > 0,
        ignoring that surplus_setpoint = 162 > 0 (household demand is not fully covered by solar).

        The fix adds ``and surplus_setpoint <= 0`` to the condition so that the else branch fires
        when there is unmet demand, keeping setpoint = 240 (home-output mode).
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-surplus-suppresses-primary-primary",
            device_name="secondary surplus suppresses primary primary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=247,
            battery_output=192,
            input_limit=0,
            output_limit=247,
        )
        # pwr_produced = min(0, 192+0-0-247) = -55 but solarInput=45 caps produced_limit at 45
        primary.solarInput.update_value(45)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-surplus-suppresses-primary-secondary",
            device_name="secondary surplus suppresses primary secondary",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=27,
            battery_input=6,
            input_limit=0,
            output_limit=27,
        )
        # pwr_produced = min(0, 0+0-6-27) = -33; charge_surplus = max(0, 33-27) = 6
        secondary.solarInput.update_value(33)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        # p1 = -34: household import from grid = 34 W export, total home demand = 247+27-34 = 240 W
        await _run_prepared_power_routing(manager, -34, datetime.now())

        # Primary must NOT be switched to charging while household demand is unmet.
        primary.power_charge.assert_not_awaited()
        # Primary must discharge at a substantial level to serve household demand (not trimmed to ≤10 W).
        primary.power_discharge.assert_awaited_once()
        assert primary.power_discharge.call_args.args[0] > 45, (
            f"Primary was commanded {primary.power_discharge.call_args.args[0]} W; "
            "expected > 45 W to serve unmet household demand"
        )


class TestSelectedPrimaryChargeStability:
    """Regression tests for selected-primary charge overcorrection without bypass."""

    async def test_selected_primary_local_pv_is_not_added_to_its_ac_charge_target(self, hass):
        """
        A charging selected primary must not count its own locally absorbed PV twice.

        Scenario from the 2026-09-06 18:12 telemetry:
        - selected primary is the only managed device;
        - current AC input is 68 W and local PV charge is 67 W;
        - P1 is -254 W, so the correct absolute AC target is 68 + 254 = 322 W.

        Before the fix, extra_surplus also included the 67 W local PV and the
        resulting target was 389 W.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-primary-charge",
            device_name="wz primary charge",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=80,
            ac_mode=AcMode.INPUT,
            home_input=68,
            home_output=0,
            battery_input=135,
            battery_output=0,
        )
        primary.solarInput.update_value(67)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -254, datetime.now())

        primary.power_charge.assert_awaited_once_with(-322)

        primary.homeInput.update_value(322)
        primary.batteryInput.update_value(389)
        primary.power_charge.reset_mock()

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_awaited_once_with(-322)

    async def test_non_primary_production_remains_available_for_redistribution(self, hass):
        """The fix must remove only the selected primary's locally absorbed PV."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-charge-with-peer",
            device_name="primary charge with peer",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=80,
            ac_mode=AcMode.INPUT,
            home_input=68,
            battery_input=135,
        )
        primary.solarInput.update_value(67)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="secondary-charge-with-pv",
            device_name="secondary charge with PV",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=80,
            ac_mode=AcMode.INPUT,
            home_input=100,
            battery_input=150,
        )
        secondary.solarInput.update_value(50)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)

        manager._reset_power_distribution_state()
        polled_setpoint = await manager._poll_devices_and_prepare_routing_state(-254)
        _intent, _routing, shaped_setpoint = manager._prepare_power_routing(
            -254,
            datetime.now(),
            polled_setpoint,
        )

        assert polled_setpoint == -422
        assert shaped_setpoint == -472

    async def test_idle_primary_local_pv_is_not_added_during_input_transition(self, hass):
        """The first AC target must exclude local PV before AC input becomes measurable."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="idle-primary-with-pv",
            device_name="idle primary with PV",
            product_model="SolarFlow 800 Pro",
            level=50,
            soc_set=80,
            ac_mode=AcMode.INPUT,
            home_input=0,
            battery_input=95,
        )
        primary.solarInput.update_value(95)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -201, datetime.now())

        primary.power_charge.assert_awaited_once_with(-201)


class TestBypassModeChargeStability:
    """
    Regression tests for charge oscillation when a battery is in SOCFULL bypass mode.

    Root cause: devices in self.charge that have their own solar production were counted
    in extra_surplus inside _shape_primary_aware_setpoint. When p1 ≤ 0 the routing added
    that solar to the charge setpoint, causing an overcorrection on every export cycle.
    This created a self-sustaining oscillation (charge too much → import → charge too
    little → export → charge too much …).

    Fix: charge_device_produced is subtracted from extra_surplus so that solar already
    flowing through a charging device does not cause a double-correction.
    """

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _make_socfull_bypass_device(hass, *, device_id: str, solar_w: int = 400) -> Any:
        """SOCFULL device in bypass mode — solar passes straight through to the home."""
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=device_id,
            device_name=f"bypass-{device_id}",
            product_model="SolarFlow 800 Pro",
            level=100,  # 100 % ≥ soc_set(80) → SOCFULL
            soc_set=80,
            ac_mode=AcMode.OUTPUT,
            home_output=solar_w,
            home_input=0,
            battery_input=0,
            battery_output=0,
        )
        device.byPass.update_value(1)
        device.solarInput.update_value(solar_w)
        # After poll: pwr_produced = min(0, 0+0-0-solar_w) = -solar_w
        return device

    @staticmethod
    def _make_charging_device(
        hass,
        *,
        device_id: str,
        ac_draw_w: int,
        solar_w: int,
        level: int = 50,
    ) -> Any:
        """Device in charge mode drawing from grid plus local solar."""
        device = make_device(
            hass,
            device_id=device_id,
            device_name=f"charging-{device_id}",
            level=level,
            ac_mode=AcMode.INPUT,
            home_input=ac_draw_w,
            home_output=0,
            battery_input=ac_draw_w + solar_w,
            battery_output=0,
        )
        device.solarInput.update_value(solar_w)
        # After poll: pwr_produced = min(0, 0+ac_draw_w-(ac_draw_w+solar_w)-0) = -solar_w
        return device

    @staticmethod
    def _mock_all(primary, secondary) -> None:
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

    # ------------------------------------------------------------------ tests

    async def test_primary_bypass_export_not_overcorrected_by_secondary_solar(self, hass):
        """
        Core regression: export correction must not include secondary solar.

        Scenario from CSV 13:38: wz-balkon in SOCFULL bypass (solar=400 W) passes
        through to home; k-keller charges at 200 W AC + 225 W solar.

        setpoint = -172 + 400(wz_out) - 200(k_AC) = 28
        net_setpoint = 28 - 400(discharge_bypass) = -372 W

        Before fix: extra_surplus = 625-400 = 225 W → command = -597 W (overcorrects).
        After fix:  extra_surplus = max(0, 625-400-225) = 0 → command = -372 W.
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        await _run_prepared_power_routing(manager, -172, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.await_args.args[0] == -372

    async def test_primary_bypass_small_export_no_solar_overcorrection(self, hass):
        """
        Small export (below 100 W) must be corrected without including secondary solar.

        setpoint = -30 + 400 - 200 = 170 → net = -230 W
        Without fix: -230 - 225 = -455 W (overcorrects).
        With fix:    -230 W.
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-small", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-small", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        await _run_prepared_power_routing(manager, -30, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.await_args.args[0] == -230

    async def test_primary_bypass_p1_zero_no_solar_overcorrection(self, hass):
        """
        At p1=0 (balanced), the charge command must not include secondary solar.

        setpoint = 0 + 400 - 200 = 200 → net = -200 W
        Without fix: extra_surplus=225 → -200 - 225 = -425 W.
        With fix:    -200 W.
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-zero", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-zero", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.await_args.args[0] == -200

    async def test_primary_bypass_import_reduces_secondary_charge(self, hass):
        """
        Positive P1 (import) must reduce secondary charging proportionally.

        p1>0 never enters the extra_surplus path, so this case is the same before/after
        the fix. Included to guard against regressions in the positive branch.

        setpoint = 131 + 400 - 200 = 331 → net = -69 W
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-pos", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-pos", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        await _run_prepared_power_routing(manager, 131, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.await_args.args[0] == -69

    async def test_secondary_bypass_primary_charging_not_overcorrected(self, hass):
        """
        Symmetric case: secondary in SOCFULL bypass, primary charges with local solar.

        The fix is symmetric — charge_device_produced covers whichever device is charging.
        setpoint = -172 + 400(k_out) - 200(wz_AC) = 28 → net = -372 W
        Before fix: -597 W.  After fix: -372 W.
        """
        primary = self._make_charging_device(hass, device_id="wz-sym", ac_draw_w=200, solar_w=225)
        secondary = self._make_socfull_bypass_device(hass, device_id="k-sym", solar_w=400)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(return_value=0)
        secondary.power_bypass = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        await _run_prepared_power_routing(manager, -172, datetime.now())

        secondary.power_charge.assert_not_awaited()
        primary.power_charge.assert_awaited_once()
        assert primary.power_charge.await_args is not None
        assert primary.power_charge.await_args.args[0] == -372

    async def test_bypassed_battery_receives_no_charge_command_across_p1_range(self, hass):
        """A SOCFULL bypass device must never receive a charge command, regardless of P1."""
        primary = self._make_socfull_bypass_device(hass, device_id="wz-nochg", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-nochg", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        for p1 in (-172, -50, 0, 88, 205):
            primary.power_charge.reset_mock()
            await _run_prepared_power_routing(manager, p1, datetime.now())
            assert not primary.power_charge.called, (
                f"Bypassed primary must not be charged at p1={p1}; was called with {primary.power_charge.call_args}"
            )

    async def test_charging_device_without_local_solar_fix_is_inert(self, hass):
        """
        When the charging device has no solar, charge_device_produced=0, fix is no-op.

        setpoint = -80 + 400 - 100 = 220 → net = -180 W (same before and after fix).
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-nosol", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-nosol", ac_draw_w=100, solar_w=0)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        await _run_prepared_power_routing(manager, -80, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_awaited_once()
        assert secondary.power_charge.await_args.args[0] == -180

    async def test_charge_setpoint_equals_export_plus_current_ac_draw(self, hass):
        """
        Charge target must equal -(export + current_AC_draw) after bypass correction.

        General identity: net_setpoint = p1 + bypass_out - ac_draw - discharge_bypass
                                       = p1 + bypass_out - ac_draw - bypass_out
                                       = p1 - ac_draw
        So |target| = |p1| + ac_draw  (for negative p1 and with fix).
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-sign", solar_w=300)
        secondary = self._make_charging_device(hass, device_id="k-sign", ac_draw_w=150, solar_w=180)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        export_w = 90  # p1 = -90 W
        # net_setpoint = -90 + 300 - 150 - 300 = -240 W = -(90 + 150)
        await _run_prepared_power_routing(manager, -export_w, datetime.now())

        secondary.power_charge.assert_awaited_once()
        expected = -(export_w + 150)
        assert secondary.power_charge.await_args.args[0] == expected

    async def test_two_cycles_stable_no_oscillation(self, hass):
        """
        Two consecutive routing cycles must not produce a growing charge oscillation.

        Cycle 1 (p1=-172): command = -372 W  (with fix).
        Cycle 2 (device responds, p1≈0): command must stay near -372 W, not swing to ≈0 W
        or -597 W, which would indicate the oscillation is still present.
        """
        primary = self._make_socfull_bypass_device(hass, device_id="wz-osc", solar_w=400)
        secondary = self._make_charging_device(hass, device_id="k-osc", ac_draw_w=200, solar_w=225)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_all(primary, secondary)

        # Cycle 1: exporting 172 W.
        await _run_prepared_power_routing(manager, -172, datetime.now())
        cycle1 = secondary.power_charge.await_args.args[0]
        assert cycle1 == -372

        # Simulate device response: secondary AC draw rises from 200 W to 372 W.
        secondary.homeInput.update_value(372)
        secondary.batteryInput.update_value(372 + 225)
        secondary.power_charge.reset_mock()

        # Cycle 2: p1 ≈ 0 (balanced after device responded).
        await _run_prepared_power_routing(manager, 0, datetime.now())

        secondary.power_charge.assert_awaited_once()
        cycle2 = secondary.power_charge.await_args.args[0]
        # Must stay near -372 W — not oscillate toward 0 W (undershoot) or -597 W (overshoot).
        assert -400 <= cycle2 <= -344, f"Oscillation detected: cycle1={cycle1} W, cycle2={cycle2} W; expected ~-372 W"

    async def test_normal_two_battery_discharge_not_regressed(self, hass):
        """
        Normal two-battery discharge operation (no bypass) must be unaffected by the fix.

        Both devices in self.discharge; self.charge is empty, so charge_device_produced=0
        and the extra_surplus subtraction is a no-op.
        """
        primary = make_device(
            hass,
            device_id="norm-primary",
            device_name="normal primary",
            level=60,
            ac_mode=AcMode.OUTPUT,
            home_output=400,
            battery_input=0,
            battery_output=300,
        )
        secondary = make_device(
            hass,
            device_id="norm-secondary",
            device_name="normal secondary",
            level=55,
            ac_mode=AcMode.OUTPUT,
            home_output=200,
            battery_input=0,
            battery_output=150,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(return_value=0)
        primary.power_discharge = AsyncMock(side_effect=lambda p: p)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        # p1=+100 W: net household demand requires sustained discharge.
        await _run_prepared_power_routing(manager, 100, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()


class TestPrimaryOutputOscillation:
    """
    Regression tests for oscillation when a discharging primary has local solar surplus.

    Root cause: inside _shape_primary_aware_setpoint when discharge_bypass > 0:

    Bug 1 — extra_surplus counts the full solar of discharging devices, including
    the portion already absorbed by their battery in output mode.  Consequence: the
    surplus figure is inflated, pushing the shaped setpoint negative (input mode).

    Bug 2 — selected_primary_local_surplus remains non-zero even when the primary is
    already in routing.discharge_devices (output mode), treating its battery-absorbed
    solar as free capacity for new grid-side charging.  Both bugs together cause the
    shaped setpoint to target -34 W, switching the primary from OUTPUT to INPUT mode.

    Both bugs are required to reproduce the oscillation observed in the 2026-06-11
    export (16:30-17:24): primary (k_balkon) in OUTPUT mode, homeOutput=229 W, solar=263 W
    (battery absorbs 34 W); secondary (wz_balkon) in SOCFULL bypass, homeOutput=135 W.
    With P1=-65 W the logic incorrectly shaped a -34 W setpoint, switching k_balkon to
    INPUT.  That immediately dropped 229 W of home coverage, the meter jumped to ≈ +200 W,
    the fast-change detector fired at once, and the cycle repeated continuously.

    Fix 1: subtract discharge-device battery-charge (charge_surplus) from extra_surplus.
    Fix 2: zero selected_primary_local_surplus when the primary is in discharge_devices.
    """

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _make_primary_discharging_with_solar(
        hass,
        *,
        device_id: str,
        home_output_w: int,
        solar_w: int,
        level: int = 60,
    ) -> Any:
        """
        Primary in output mode: solar charges battery, battery serves home.

        pwr_produced = min(0, battery_output + home_input - battery_input - home_output)
                     = min(0, home_output_w + 0 - solar_w - home_output_w) = -solar_w
        charge_surplus = min(1000, max(0, solar_w - home_output_w))
        """
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=device_id,
            device_name=f"primary-{device_id}",
            product_model="SolarFlow 800 Pro",
            level=level,
            soc_set=80,
            ac_mode=AcMode.OUTPUT,
            home_output=home_output_w,
            home_input=0,
            battery_input=solar_w,
            battery_output=home_output_w,
        )
        device.solarInput.update_value(solar_w)
        device.byPass.update_value(0)
        return device

    @staticmethod
    def _make_socfull_bypass_secondary(
        hass,
        *,
        device_id: str,
        solar_w: int,
        home_output_w: int,
    ) -> Any:
        """
        Secondary in SOCFULL bypass mode: solar passes through to home.

        pwr_produced = min(0, 0 + 0 - 0 - home_output_w) = -home_output_w
        discharge_bypass contribution = +home_output_w (SOCFULL device)
        """
        device = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id=device_id,
            device_name=f"secondary-{device_id}",
            product_model="SolarFlow 800 Pro",
            level=100,
            soc_set=80,
            ac_mode=AcMode.OUTPUT,
            home_output=home_output_w,
            home_input=0,
            battery_input=0,
            battery_output=0,
        )
        device.solarInput.update_value(solar_w)
        device.byPass.update_value(1)
        return device

    @staticmethod
    def _mock_both(primary, secondary) -> None:
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_discharge = AsyncMock(side_effect=lambda p: p)
        primary.power_bypass = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(return_value=0)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)
        secondary.power_bypass = AsyncMock(return_value=0)

    # ------------------------------------------------------------------ tests

    async def test_primary_not_switched_to_input_with_small_export(self, hass):
        """
        Primary in output mode must stay in output mode when P1 shows a small export.

        Exact scenario from export-2026-06-11_1615.csv at ~16:31:09:
          k_balkon (primary): OUTPUT, homeOutput=229 W, solar=263 W, battery absorbs 34 W.
          wz_balkon (secondary): SOCFULL bypass, homeOutput=135 W, solar=166 W.
          P1 = -65 W (small export).

        Before fix: extra_surplus=263 W; selected_primary_local_surplus=34 W.
          Together they target setpoint=-34 W -> primary switches to INPUT.
        After fix: extra_surplus=229 W; selected_primary_local_surplus=0.
          setpoint=+229 W (primary output floor) → primary stays in OUTPUT.
        """
        primary = self._make_primary_discharging_with_solar(hass, device_id="k-primary", home_output_w=229, solar_w=263)
        secondary = self._make_socfull_bypass_secondary(hass, device_id="wz-secondary", solar_w=166, home_output_w=135)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_both(primary, secondary)

        await _run_prepared_power_routing(manager, -65, datetime.now())

        primary.power_charge.assert_not_awaited()

    async def test_two_consecutive_cycles_stable_with_small_export(self, hass):
        """
        Two consecutive routing cycles with small export must not oscillate.

        The oscillation pattern: cycle 1 shapes a negative setpoint → primary switches
        to INPUT → household meter jumps → cycle 2 routes back to OUTPUT.  After the fix
        both cycles must keep the primary in OUTPUT mode.
        """
        primary = self._make_primary_discharging_with_solar(hass, device_id="k-primary", home_output_w=229, solar_w=263)
        secondary = self._make_socfull_bypass_secondary(hass, device_id="wz-secondary", solar_w=166, home_output_w=135)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )

        self._mock_both(primary, secondary)
        await _run_prepared_power_routing(manager, -65, datetime.now())
        primary.power_charge.assert_not_awaited()

        self._mock_both(primary, secondary)
        await _run_prepared_power_routing(manager, -65, datetime.now())
        primary.power_charge.assert_not_awaited()

    async def test_genuine_large_export_exceeding_primary_floor_still_triggers_input(self, hass):
        """
        When P1 export exceeds the primary produced floor, input mode must still be allowed.

        With P1=-300 W the primary's 229 W floor is exceeded (-300 < -229), so
        protects_selected_primary_floor is False and the shaping code routes directly to
        surplus_setpoint without entering the fix path.  The primary must switch to INPUT.
        This verifies the fix does not suppress legitimate large-surplus routing.
        """
        primary = self._make_primary_discharging_with_solar(hass, device_id="k-primary", home_output_w=229, solar_w=263)
        secondary = self._make_socfull_bypass_secondary(hass, device_id="wz-secondary", solar_w=166, home_output_w=135)
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        self._mock_both(primary, secondary)

        await _run_prepared_power_routing(manager, -300, datetime.now())

        primary.power_charge.assert_awaited()

    async def test_primary_battery_charge_surplus_is_34w_in_csv_scenario(self, hass):
        """
        Confirm device fixture: primary absorbs exactly 34 W in its battery in the CSV scenario.

        current_charge_surplus_limit() = min(-effective_charge_limit, max(0, solar-home_output))
                                       = min(1000, max(0, 263-229)) = 34 W.
        This is the exact value Fix 1 subtracts from extra_surplus.
        """
        primary = self._make_primary_discharging_with_solar(hass, device_id="k-primary", home_output_w=229, solar_w=263)
        # Simulate pwr_produced as _poll_devices_and_prepare_routing_state does.
        primary.pwr_produced = min(
            0,
            primary.batteryOutput.asInt
            + primary.homeInput.asInt
            - primary.batteryInput.asInt
            - primary.homeOutput.asInt,
        )
        assert primary.pwr_produced == -263
        assert primary.current_charge_surplus_limit() == 34

    async def test_no_regression_on_pure_discharge_without_bypass(self, hass):
        """
        Pure battery-discharge (no solar, no SOCFULL bypass) must be unaffected by the fix.

        Without a SOCFULL bypass device, discharge_bypass stays at 0 and the
        extra_surplus fix branch is never entered; behaviour must be identical to before.
        """
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="k-primary",
            device_name="k-primary",
            product_model="SolarFlow 800 Pro",
            level=60,
            soc_set=80,
            ac_mode=AcMode.OUTPUT,
            home_output=400,
            battery_output=400,
        )
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-secondary",
            device_name="wz-secondary",
            product_model="SolarFlow 800 Pro",
            level=55,
            soc_set=80,
            ac_mode=AcMode.OUTPUT,
            home_output=200,
            battery_output=200,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(return_value=0)
        secondary.power_charge = AsyncMock(return_value=0)
        primary.power_discharge = AsyncMock(side_effect=lambda p: p)
        secondary.power_discharge = AsyncMock(side_effect=lambda p: p)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        primary.power_charge.assert_not_awaited()
        secondary.power_charge.assert_not_awaited()


class TestRegressionTaperOscillation:
    """Regression tests for taper-related energy oscillation."""

    @pytest.mark.parametrize(
        ("max_cell_voltage", "expected_taper_limit"),
        [
            (3.54, 150),
            (3.55, 80),
            (3.60, 20),
        ],
    )
    async def test_taper_handling_at_max_cell_voltage(self, hass, max_cell_voltage: float, expected_taper_limit: int):
        """Taper routing should follow the maximum-cell-voltage charge cap."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-taper-test",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=350,
            max_cell_voltage=max_cell_voltage,
        )
        primary.solarInput.update_value(350)

        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_discharge = AsyncMock(return_value=0)
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_get = AsyncMock(return_value=True)

        await _run_prepared_power_routing(manager, -50, datetime.now())

        expected_floor = 350 - expected_taper_limit
        primary.power_discharge.assert_awaited_once_with(expected_floor)

    async def test_near_full_primary_keeps_taper_floor_with_residual_headroom(self, hass):
        """A near-full selected primary must not count its own taper floor as input source."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="near-full-primary-stability",
            level=99,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=182,
            battery_input=118,
            input_limit=0,
            output_limit=182,
            max_cell_voltage=3.54,
        )
        primary.solarInput.update_value(300)
        secondary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="near-full-secondary-available",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            input_limit=0,
            output_limit=0,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            charge_time=datetime.min,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)

        await _run_prepared_power_routing(manager, -30, datetime.now())

        primary.power_charge.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(152)
        secondary.power_charge.assert_not_awaited()

    async def test_pv_covers_household_before_grid_import(self, hass):
        """5: PV covers household before grid import."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-pv-covers",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=300,
        )
        primary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_discharge = AsyncMock(return_value=0)
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_get = AsyncMock(return_value=True)

        await _run_prepared_power_routing(manager, 200, datetime.now())

        primary.power_discharge.assert_awaited_once_with(200)

    async def test_no_short_cycle_with_unused_pv(self, hass):
        """6: No short cycle with unused PV."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-no-short-cycle",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=200,
            battery_input=100,
        )
        primary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_discharge = AsyncMock(return_value=0)
        primary.power_charge = AsyncMock(return_value=0)
        primary.power_get = AsyncMock(return_value=True)

        await _run_prepared_power_routing(manager, 100, datetime.now())

        primary.power_discharge.assert_awaited()
        assert primary.power_discharge.call_args[0][0] > 0

    async def test_energy_balance_consistency(self, hass):
        """8: Energy balance consistency."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="primary-energy-balance",
            level=50,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=200,
            battery_input=100,
        )
        primary.solarInput.update_value(300)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
        )
        primary.power_discharge = AsyncMock(return_value=0)
        primary.power_get = AsyncMock(return_value=True)

        await _run_prepared_power_routing(manager, 50, datetime.now())

        primary.power_discharge.assert_awaited()
        target = primary.power_discharge.call_args[0][0]
        assert target == 250


class TestImmediateForcedUpdates:
    """Verify that mode and manual power changes immediately force a routing update."""

    async def test_update_operation_forces_routing_update(self, hass):
        """Switching operation mode should trigger a forced routing update."""
        manager = make_manager(hass)
        manager.p1meterEvent = Mock()
        manager._route_p1_update = AsyncMock(return_value=True)

        device = make_device(hass, device_id="test-device", level=50)
        attach_devices(manager, device)
        hass.states.async_set("sensor.power_actual", "150", {"unit_of_measurement": "W"})

        operation_entity = Mock(value=ManagerMode.MANUAL.value)
        await manager.update_operation(operation_entity, ManagerMode.MANUAL.value)

        assert manager._route_p1_update.call_count == 1
        args, kwargs = manager._route_p1_update.call_args
        assert args[0] == 150
        assert isinstance(args[1], datetime)
        assert kwargs["force"] is True
        assert kwargs["raise_on_error"] is True

    async def test_update_operation_forces_routing_update_matching(self, hass):
        """Switching to MATCHING mode should trigger a forced routing update."""
        manager = make_manager(hass)
        manager.p1meterEvent = Mock()
        manager._route_p1_update = AsyncMock(return_value=True)

        device = make_device(hass, device_id="test-device", level=50)
        attach_devices(manager, device)
        hass.states.async_set("sensor.power_actual", "180", {"unit_of_measurement": "W"})

        operation_entity = Mock(value=ManagerMode.MATCHING.value)
        await manager.update_operation(operation_entity, ManagerMode.MATCHING.value)

        assert manager._route_p1_update.call_count == 1
        args, kwargs = manager._route_p1_update.call_args
        assert args[0] == 180
        assert kwargs["force"] is True

    async def test_update_operation_off_does_not_force_routing_update(self, hass):
        """Switching to OFF mode should NOT trigger a forced routing update (instead calls power_off)."""
        manager = make_manager(hass)
        manager.p1meterEvent = Mock()
        manager._route_p1_update = AsyncMock(return_value=True)

        device = make_device(hass, device_id="test-device", level=50)
        device.power_off = AsyncMock()
        attach_devices(manager, device)
        hass.states.async_set("sensor.power_actual", "150", {"unit_of_measurement": "W"})

        operation_entity = Mock(value=ManagerMode.OFF.value)
        await manager.update_operation(operation_entity, ManagerMode.OFF.value)

        assert manager._route_p1_update.call_count == 0
        device.power_off.assert_awaited_once()

    async def test_update_manual_power_in_manual_mode_forces_routing_update(self, hass):
        """Adjusting manual power setpoint in MANUAL mode should trigger a forced routing update."""
        manager = make_manager(hass)
        manager.p1meterEvent = Mock()
        manager._route_p1_update = AsyncMock(return_value=True)

        # Force the manager to MANUAL mode
        manager.operation = ManagerMode.MANUAL

        device = make_device(hass, device_id="test-device", level=50)
        attach_devices(manager, device)
        hass.states.async_set("sensor.power_actual", "220", {"unit_of_measurement": "W"})

        # Update manual power through its number entity
        await manager.manualpower.async_set_native_value(120.0)

        assert manager._route_p1_update.call_count == 1
        args, kwargs = manager._route_p1_update.call_args
        assert args[0] == 220
        assert kwargs["force"] is True

    async def test_update_manual_power_in_matching_mode_does_not_force_routing_update(self, hass):
        """Adjusting manual power setpoint in MATCHING mode should NOT trigger a forced routing update."""
        manager = make_manager(hass)
        manager.p1meterEvent = Mock()
        manager._route_p1_update = AsyncMock(return_value=True)

        # Manager is in MATCHING mode
        manager.operation = ManagerMode.MATCHING

        device = make_device(hass, device_id="test-device", level=50)
        attach_devices(manager, device)
        hass.states.async_set("sensor.power_actual", "220", {"unit_of_measurement": "W"})

        # Update manual power through its number entity
        await manager.manualpower.async_set_native_value(120.0)

        assert manager._route_p1_update.call_count == 0


class TestCorrectedStopResiduals:
    """Stop evidence must exclude the device's own AC contribution to the meter."""

    @staticmethod
    def _route(hass: Any, *, p1: int, home_output: int = 0, home_input: int = 0) -> Any:
        device = make_device(
            hass,
            device_id="stop-residual",
            ac_mode=AcMode.INPUT if home_input else AcMode.OUTPUT,
            home_output=home_output,
            home_input=home_input,
        )
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            discharge_devices=(device,),
            transition_gates=True,
        )
        return device, manager, manager._power_routing_snapshot(None, primary_aware=False, p1=p1).devices[device]

    @pytest.mark.parametrize(
        ("p1", "home_output", "home_input", "expected_input_residual", "expected_output_residual"),
        [
            # Telemetry 2026-09-16 16:32:20: stopping 51 W of output moves the meter to +6 W.
            pytest.param(-45, 51, 0, 0, 0, id="output-stop-would-import"),
            # Stopping 30 W of input while the meter reads +17 W leaves -13 W of export.
            pytest.param(17, 0, 30, 0, 0, id="input-stop-would-export"),
            # Genuine surplus survives the correction: -90 W meter, 43 W output, 47 W residual.
            pytest.param(-90, 43, 0, 0, 47, id="output-stop-keeps-real-export"),
            pytest.param(100, 0, 30, 70, 0, id="input-stop-keeps-real-demand"),
            pytest.param(0, 0, 0, 0, 0, id="balanced-meter"),
        ],
    )
    async def test_stop_residuals_exclude_the_devices_own_ac_flow(
        self,
        hass: Any,
        p1: int,
        home_output: int,
        home_input: int,
        expected_input_residual: int,
        expected_output_residual: int,
    ) -> None:
        _device, _manager, route = self._route(hass, p1=p1, home_output=home_output, home_input=home_input)

        assert route.input_stop_residual_w == expected_input_residual
        assert route.output_stop_evidence_w == expected_output_residual

    async def test_home_output_is_held_when_stopping_it_would_cause_grid_import(self, hass: Any) -> None:
        device, manager, route = self._route(hass, p1=-45, home_output=51)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        start = datetime(2026, 9, 16, 16, 32, 20, tzinfo=UTC)
        for offset in (0, 10):
            manager._routing_transition_time = start + timedelta(seconds=offset)
            await manager._command_input(device, -100, route=route)

        device.power_charge.assert_not_awaited()
        device.power_discharge.assert_awaited_with(51)

    async def test_real_export_still_releases_the_output_stop(self, hass: Any) -> None:
        device, manager, route = self._route(hass, p1=-90, home_output=43)
        device.power_charge = AsyncMock(side_effect=lambda power: power)
        device.power_discharge = AsyncMock(side_effect=lambda power: power)

        start = datetime(2026, 9, 16, 16, 32, 20, tzinfo=UTC)
        for offset in (0, 10):
            manager._routing_transition_time = start + timedelta(seconds=offset)
            await manager._command_input(device, -100, route=route)

        device.power_discharge.assert_awaited_with(0)
        device.power_charge.assert_awaited_with(-100)


class TestSelectedPrimarySecondaryOutputRetirement:
    """A covered secondary output should complete its protected stop."""

    @pytest.mark.parametrize(
        ("p1", "secondary_output", "expected_primary_target"),
        [
            pytest.param(-60, 60, 250, id="balanced-after-stop"),
            pytest.param(-45, 51, 256, id="six-watt-import-after-stop"),
        ],
    )
    async def test_secondary_returns_to_zero_after_primary_covers_household_demand(
        self,
        hass: Any,
        p1: int,
        secondary_output: int,
        expected_primary_target: int,
    ) -> None:
        primary = make_device(
            hass,
            device_id="covered-output-primary",
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            output_limit=250,
            battery_output=250,
        )
        secondary = make_device(
            hass,
            device_id="covered-output-secondary",
            ac_mode=AcMode.OUTPUT,
            home_output=secondary_output,
            output_limit=secondary_output,
            battery_output=secondary_output,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_charge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 22, 19, 44, 19, tzinfo=UTC).replace(tzinfo=None)

        await _run_prepared_power_routing(manager, p1, started)
        await _run_prepared_power_routing(manager, p1, started + timedelta(seconds=10))

        assert primary.power_discharge.await_args_list == [
            call(expected_primary_target),
            call(expected_primary_target),
        ]
        assert secondary.power_discharge.await_args_list == [call(secondary_output), call(0)]
        secondary.power_charge.assert_not_awaited()

    async def test_secondary_waits_until_primary_output_actually_covers_demand(self, hass: Any) -> None:
        primary = make_device(
            hass,
            device_id="lagging-output-primary",
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            output_limit=250,
            battery_output=250,
        )
        secondary = make_device(
            hass,
            device_id="protected-output-secondary",
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            output_limit=60,
            battery_output=60,
        )
        manager = make_manager(
            hass,
            devices=(primary, secondary),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
        )
        primary.power_get = AsyncMock(return_value=True)
        secondary.power_get = AsyncMock(return_value=True)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        secondary.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 22, 19, 44, 19, tzinfo=UTC).replace(tzinfo=None)

        await _run_prepared_power_routing(manager, -20, started)
        await _run_prepared_power_routing(manager, -20, started + timedelta(seconds=10))

        assert secondary.power_discharge.await_args_list == [call(60), call(60)]

        primary.homeOutput.update_value(290)
        primary.batteryOutput.update_value(290)
        await _run_prepared_power_routing(manager, -60, started + timedelta(seconds=20))
        await _run_prepared_power_routing(manager, -60, started + timedelta(seconds=30))

        assert secondary.power_discharge.await_args_list == [call(60), call(60), call(60), call(0)]

    async def test_multiple_secondaries_reserve_removable_output_capacity(self, hass: Any) -> None:
        primary = make_device(
            hass,
            device_id="aggregate-output-primary",
            ac_mode=AcMode.OUTPUT,
            home_output=250,
            output_limit=250,
            battery_output=250,
        )
        first = make_device(
            hass,
            device_id="aggregate-output-first",
            level=40,
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            output_limit=60,
            battery_output=60,
        )
        second = make_device(
            hass,
            device_id="aggregate-output-second",
            level=60,
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            output_limit=60,
            battery_output=60,
        )
        manager = make_manager(
            hass,
            devices=(primary, first, second),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
        )
        for device in (primary, first, second):
            device.power_get = AsyncMock(return_value=True)
            device.power_discharge = AsyncMock(side_effect=lambda power: power)
        started = datetime(2026, 9, 22, 19, 44, 19, tzinfo=UTC).replace(tzinfo=None)

        await _run_prepared_power_routing(manager, -60, started)
        await _run_prepared_power_routing(manager, -60, started + timedelta(seconds=10))

        assert cast("AsyncMock", first.power_discharge).await_args_list == [call(60), call(0)]
        assert cast("AsyncMock", second.power_discharge).await_args_list == [call(60), call(60)]


class TestAcInputDwell:
    """Starting AC input needs sustained evidence, not a short export transient."""

    @staticmethod
    def _gate(hass: Any) -> Any:
        device = make_device(hass, device_id="dwell-gate", ac_mode=AcMode.OUTPUT)
        manager = make_manager(
            hass,
            devices=(device,),
            operation=ManagerMode.MATCHING,
            transition_gates=True,
        )
        return device, manager

    @pytest.mark.parametrize(
        ("elapsed_seconds", "releases"),
        [
            pytest.param(5, False, id="five-seconds-is-no-longer-enough"),
            pytest.param(10, True, id="ten-second-dwell"),
        ],
    )
    async def test_starting_ac_input_requires_a_ten_second_dwell(
        self, hass: Any, elapsed_seconds: int, releases: bool
    ) -> None:
        device, manager = self._gate(hass)
        start = datetime(2026, 9, 16, 16, 0, 0, tzinfo=UTC)
        manager._transition_evidence_allows(device, _TransitionDirection.INPUT, 100, start)

        released = manager._transition_evidence_allows(
            device,
            _TransitionDirection.INPUT,
            100,
            start + timedelta(seconds=elapsed_seconds),
        )

        assert released is releases

    async def test_starting_home_output_still_uses_the_two_second_dwell(self, hass: Any) -> None:
        device, manager = self._gate(hass)
        start = datetime(2026, 9, 16, 16, 0, 0, tzinfo=UTC)
        manager._transition_evidence_allows(device, _TransitionDirection.OUTPUT, 120, start)

        assert manager._transition_evidence_allows(
            device,
            _TransitionDirection.OUTPUT,
            120,
            start + timedelta(seconds=2),
        )


class TestEnergyTransfer:
    """One-shot AC transfer routes source output into the selected receiver safely."""

    @staticmethod
    def _manager(hass: Any, source: Any, receiver: Any, *, cutoff: int = 100) -> ZendureManager:
        manager = make_manager(
            hass,
            devices=(source, receiver),
            operation=ManagerMode.TRANSFER,
            primary_device_id=source.deviceId,
        )
        manager.transfertarget = Mock(value=receiver.deviceId)
        manager.transfertargetsoc = Mock(asInt=cutoff)
        manager.operationmode = Mock()
        for device in (source, receiver):
            device.power_get = AsyncMock(return_value=True)
            device.power_charge = AsyncMock(side_effect=lambda power: power)
            device.power_discharge = AsyncMock(side_effect=lambda power: power)
        return manager

    @staticmethod
    async def _intent(manager: ZendureManager, p1: int = 0) -> _PowerRoutingIntent:
        manager._reset_power_distribution_state()
        setpoint = await manager._poll_devices_and_prepare_routing_state(p1)
        intent, _routing, _setpoint = manager._prepare_power_routing(p1, datetime.now(), setpoint)
        return intent

    async def test_household_demand_gets_source_output_before_receiver_charge(self, hass: Any) -> None:
        source = make_device(
            hass,
            device_id="transfer-source",
            ac_mode=AcMode.OUTPUT,
            home_output=800,
            output_limit=800,
            battery_output=800,
        )
        receiver = make_device(
            hass,
            device_id="transfer-receiver",
            ac_mode=AcMode.INPUT,
            home_input=500,
            input_limit=500,
            battery_input=500,
        )
        manager = self._manager(hass, source, receiver)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        cast("AsyncMock", source.power_discharge).assert_awaited_with(800)
        cast("AsyncMock", receiver.power_charge).assert_awaited_with(-500)
        assert manager.operationstate.asInt == ManagerState.TRANSFER.value

    async def test_receiver_cap_limits_source_output(self, hass: Any) -> None:
        source = make_device(hass, device_id="capped-transfer-source", home_output=500, battery_output=500)
        receiver = make_device(
            hass,
            device_id="capped-transfer-receiver",
            ac_mode=AcMode.INPUT,
            home_input=200,
            battery_input=200,
        )
        receiver.fuseGrp.minpower = -200
        manager = self._manager(hass, source, receiver)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        cast("AsyncMock", source.power_discharge).assert_awaited_with(500)
        cast("AsyncMock", receiver.power_charge).assert_awaited_with(-200)

    async def test_source_pv_above_ac_ceiling_does_not_increase_receiver_input(self, hass: Any) -> None:
        source = make_device(
            hass,
            device_id="solar-transfer-source",
            home_output=800,
            battery_input=400,
        )
        receiver = make_device(
            hass,
            device_id="solar-transfer-receiver",
            ac_mode=AcMode.INPUT,
            home_input=500,
            battery_input=500,
        )
        manager = self._manager(hass, source, receiver)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        cast("AsyncMock", source.power_discharge).assert_awaited_with(800)
        cast("AsyncMock", receiver.power_charge).assert_awaited_with(-500)

    async def test_demand_above_source_capacity_uses_matching_for_receiver_remainder(self, hass: Any) -> None:
        source = make_device(hass, device_id="demand-transfer-source", home_output=800, battery_output=800)
        receiver = make_device(hass, device_id="demand-transfer-receiver", home_output=400, battery_output=400)
        manager = self._manager(hass, source, receiver)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        cast("AsyncMock", source.power_discharge).assert_awaited_with(800)
        cast("AsyncMock", receiver.power_discharge).assert_awaited_with(400)
        cast("AsyncMock", receiver.power_charge).assert_not_awaited()
        assert manager.operation is ManagerMode.TRANSFER
        assert manager.operationstate.asInt == ManagerState.DISCHARGE.value

    async def test_cutoff_switches_visible_mode_and_same_cycle_uses_matching(self, hass: Any) -> None:
        source = make_device(hass, device_id="cutoff-transfer-source", home_output=300, battery_output=300)
        receiver = make_device(hass, device_id="cutoff-transfer-receiver", level=80)
        manager = self._manager(hass, source, receiver, cutoff=80)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert manager.operation is ManagerMode.MATCHING
        cast("Mock", manager.operationmode.update_value).assert_called_once_with(ManagerMode.MATCHING.value)
        cast("AsyncMock", receiver.power_charge).assert_not_awaited()

        receiver.electricLevel.update_value(70)
        receiver.state = DeviceState.INACTIVE
        await _run_prepared_power_routing(manager, 0, datetime.now())
        assert manager.operation is ManagerMode.MATCHING

    async def test_cutoff_finishes_when_receiver_reports_socfull_below_cutoff(self, hass: Any) -> None:
        source = make_device(hass, device_id="socfull-cutoff-source", home_output=300, battery_output=300)
        receiver = make_device(hass, device_id="socfull-cutoff-receiver", level=99)
        receiver.state = DeviceState.SOCFULL
        manager = self._manager(hass, source, receiver, cutoff=100)

        await _run_prepared_power_routing(manager, 0, datetime.now())

        assert manager.operation is ManagerMode.MATCHING
        cast("Mock", manager.operationmode.update_value).assert_called_once_with(ManagerMode.MATCHING.value)
        cast("AsyncMock", receiver.power_charge).assert_not_awaited()

    @pytest.mark.parametrize(
        "source_state",
        [
            DeviceState.OFFLINE,
            DeviceState.SOCEMPTY,
            DeviceState.SOCSAFETYMARGIN,
            DeviceState.SOCRESERVE,
            DeviceState.RESERVE_RECOVERY,
        ],
    )
    async def test_blocked_source_falls_back_without_leaving_transfer(
        self,
        hass: Any,
        source_state: DeviceState,
    ) -> None:
        source = make_device(hass, device_id=f"blocked-source-{source_state.name.lower()}")
        receiver = make_device(hass, device_id=f"blocked-receiver-{source_state.name.lower()}")
        manager = self._manager(hass, source, receiver)
        if source_state is DeviceState.RESERVE_RECOVERY:
            source.electricLevel.update_value(15)
            source.discharge_recovery_margin_soc = 10
            source.discharge_recovery_active = True
            source.refresh_discharge_state()
        else:
            source.state = source_state

        intent = await self._intent(manager)

        assert intent.transfer_plan is None
        assert manager.operation is ManagerMode.TRANSFER

    @pytest.mark.parametrize(
        "receiver_state",
        [DeviceState.SOCEMPTY, DeviceState.SOCSAFETYMARGIN, DeviceState.SOCRESERVE, DeviceState.RESERVE_RECOVERY],
    )
    async def test_low_soc_receiver_remains_transfer_eligible(
        self,
        hass: Any,
        receiver_state: DeviceState,
    ) -> None:
        source = make_device(
            hass,
            device_id=f"low-receiver-source-{receiver_state.name.lower()}",
            home_output=800,
            battery_output=800,
        )
        receiver = make_device(
            hass,
            device_id=f"low-receiver-{receiver_state.name.lower()}",
            level=5,
            ac_mode=AcMode.INPUT,
            home_input=500,
            battery_input=500,
        )
        manager = self._manager(hass, source, receiver)
        receiver.state = receiver_state

        intent = await self._intent(manager)

        assert intent.transfer_plan is not None
        assert intent.transfer_plan.receiver is receiver

    async def test_unavailable_receiver_temporarily_falls_back(self, hass: Any) -> None:
        source = make_device(hass, device_id="fallback-source-offline")
        receiver = make_device(hass, device_id="fallback-receiver-offline", level=90)
        manager = self._manager(hass, source, receiver)
        receiver.state = DeviceState.OFFLINE

        intent = await self._intent(manager)

        assert intent.transfer_plan is None
        assert manager.operation is ManagerMode.TRANSFER

    async def test_external_export_adds_to_receiver_input_without_local_pv_double_counting(self, hass: Any) -> None:
        source = make_device(
            hass,
            device_id="export-transfer-source",
            home_output=800,
            battery_input=400,
        )
        receiver = make_device(
            hass,
            device_id="export-transfer-receiver",
            ac_mode=AcMode.INPUT,
            home_input=900,
            battery_input=900,
        )
        manager = self._manager(hass, source, receiver)

        intent = await self._intent(manager)

        assert intent.transfer_plan is not None
        assert intent.transfer_plan.source_output_target == 800
        assert intent.transfer_plan.receiver_input_target == 900

    async def test_receiver_waits_for_measured_source_output_before_increasing_input(self, hass: Any) -> None:
        source = make_device(hass, device_id="unproven-transfer-source")
        receiver = make_device(hass, device_id="unproven-transfer-receiver")
        manager = self._manager(hass, source, receiver)

        intent = await self._intent(manager)

        assert intent.transfer_plan is not None
        assert intent.transfer_plan.source_output_target == 800
        assert intent.transfer_plan.receiver_input_target == 0

    async def test_invalid_same_device_pair_falls_back_safely(self, hass: Any) -> None:
        source = make_device(hass, device_id="same-transfer-device")
        receiver = make_device(hass, device_id="unused-transfer-device")
        manager = self._manager(hass, source, receiver)
        manager.transfertarget = Mock(value=source.deviceId)

        intent = await self._intent(manager)

        assert intent.transfer_plan is None
        assert manager.operation is ManagerMode.TRANSFER

    async def test_receiver_without_input_capacity_temporarily_falls_back(self, hass: Any) -> None:
        source = make_device(hass, device_id="no-capacity-transfer-source")
        receiver = make_device(hass, device_id="no-capacity-transfer-receiver")
        receiver.charge_limit = 0
        manager = self._manager(hass, source, receiver)

        intent = await self._intent(manager)

        assert intent.transfer_plan is None
        assert manager.operation is ManagerMode.TRANSFER

    async def test_rising_demand_reduces_receiver_before_reissuing_source_output(self, hass: Any) -> None:
        source = make_device(
            hass,
            device_id="ordered-transfer-source",
            home_output=800,
            battery_output=800,
        )
        receiver = make_device(
            hass,
            device_id="ordered-transfer-receiver",
            ac_mode=AcMode.INPUT,
            home_input=500,
            input_limit=500,
            battery_input=500,
        )
        manager = self._manager(hass, source, receiver)
        commands: list[tuple[str, int]] = []
        receiver.power_charge = AsyncMock(side_effect=lambda power: commands.append(("receiver", power)) or power)
        source.power_discharge = AsyncMock(side_effect=lambda power: commands.append(("source", power)) or power)

        await _run_prepared_power_routing(manager, 400, datetime.now())

        assert commands[:2] == [("receiver", -100), ("source", 800)]

    async def test_transfer_reuses_both_physical_transition_gates(self, hass: Any) -> None:
        source = make_device(
            hass,
            device_id="gated-transfer-source",
            ac_mode=AcMode.INPUT,
            home_input=100,
            input_limit=100,
            battery_input=100,
        )
        receiver = make_device(
            hass,
            device_id="gated-transfer-receiver",
            ac_mode=AcMode.OUTPUT,
            home_output=100,
            output_limit=100,
            battery_output=100,
        )
        manager = self._manager(hass, source, receiver)
        manager._transition_gates_enabled = True

        await _run_prepared_power_routing(manager, -200, datetime.now())

        cast("AsyncMock", source.power_discharge).assert_not_awaited()
        cast("AsyncMock", source.power_charge).assert_awaited_with(-60)
        cast("AsyncMock", receiver.power_charge).assert_not_awaited()
        cast("AsyncMock", receiver.power_discharge).assert_awaited_with(60)

    async def test_transfer_control_changes_force_immediate_routing(self, hass: Any) -> None:
        source = make_device(hass, device_id="update-transfer-source")
        receiver = make_device(hass, device_id="update-transfer-receiver")
        manager = make_manager(
            hass,
            devices=(source, receiver),
            operation=ManagerMode.TRANSFER,
            primary_device_id=source.deviceId,
            transfer_target_id=receiver.deviceId,
        )
        manager._force_routing_update = AsyncMock()

        await manager.update_transfer_target(manager.transfertarget, receiver.deviceId)
        await manager.update_transfer_target_soc(manager.transfertargetsoc, 85)

        assert cast("AsyncMock", manager._force_routing_update).await_count == 2

    def test_global_soc_calculation_across_devices(self, hass: Any) -> None:
        """Global SoC calculates capacity-weighted average across online devices."""
        dev1 = make_device(hass, device_id="dev1", level=50)
        dev1.kWh = 2.0
        dev2 = make_device(hass, device_id="dev2", level=100)
        dev2.kWh = 1.0

        manager = make_manager(hass, devices=(dev1, dev2))
        manager.refresh_energy_kwh()

        # Weighted SoC: (50% * 2.0 kWh + 100% * 1.0 kWh) / (2.0 + 1.0 kWh) = 2.0 / 3.0 * 100 = 66.666...%
        assert round(manager.globalSoc.asNumber, 1) == 66.7


class TestP1FollowupDuePermutations:
    """Permutation tests for _p1_followup_due deadline calculation."""

    @pytest.mark.parametrize(
        ("charge_lag_due", "transition_due", "expected_offset"),
        [
            (timedelta(seconds=2), timedelta(seconds=5), timedelta(seconds=2)),
            (timedelta(seconds=5), timedelta(seconds=2), timedelta(seconds=2)),
            (timedelta(seconds=3), None, timedelta(seconds=3)),
        ],
    )
    def test_charge_lag_fast_eligible_precedence(
        self,
        hass: Any,
        charge_lag_due: timedelta,
        transition_due: timedelta | None,
        expected_offset: timedelta,
    ) -> None:
        """Charge-lag deadline combines with transition gate deadline or stands alone."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now - timedelta(seconds=10)
        manager.p1_charge_lag_last_update = now + charge_lag_due - SmartMode.P1_MIN_UPDATE
        manager._charge_lag_fast_eligible = Mock(return_value=True)
        manager._export_trim_fast_eligible = Mock(return_value=False)
        manager._pending_transition_due = Mock(return_value=now + transition_due if transition_due else None)

        sample = _P1RoutingSample(100, now, 1, False)
        assert manager._p1_followup_due(sample) == now + expected_offset

    @pytest.mark.parametrize(
        ("export_trim_due", "transition_due", "expected_offset"),
        [
            (timedelta(seconds=2), timedelta(seconds=5), timedelta(seconds=2)),
            (timedelta(seconds=5), timedelta(seconds=2), timedelta(seconds=2)),
            (timedelta(seconds=4), None, timedelta(seconds=4)),
        ],
    )
    def test_export_trim_fast_eligible_precedence(
        self,
        hass: Any,
        export_trim_due: timedelta,
        transition_due: timedelta | None,
        expected_offset: timedelta,
    ) -> None:
        """Export-trim deadline combines with transition gate deadline or stands alone."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now - timedelta(seconds=10)
        manager.p1_export_trim_last_update = now + export_trim_due - SmartMode.P1_MIN_UPDATE
        manager._charge_lag_fast_eligible = Mock(return_value=False)
        manager._export_trim_fast_eligible = Mock(return_value=True)
        manager._pending_transition_due = Mock(return_value=now + transition_due if transition_due else None)

        sample = _P1RoutingSample(-100, now, 1, False)
        assert manager._p1_followup_due(sample) == now + expected_offset

    def test_both_fast_eligible_picks_earliest(self, hass: Any) -> None:
        """When both charge lag and export trim are eligible, the earliest deadline wins."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now - timedelta(seconds=10)
        manager.p1_charge_lag_last_update = now + timedelta(seconds=2) - SmartMode.P1_MIN_UPDATE
        manager.p1_export_trim_last_update = now + timedelta(seconds=4) - SmartMode.P1_MIN_UPDATE
        manager._charge_lag_fast_eligible = Mock(return_value=True)
        manager._export_trim_fast_eligible = Mock(return_value=True)
        manager._pending_transition_due = Mock(return_value=None)

        sample = _P1RoutingSample(50, now, 1, False)
        assert manager._p1_followup_due(sample) == now + timedelta(seconds=2)

    @pytest.mark.parametrize(
        ("transition_offset", "route_floor_offset", "expected_offset"),
        [
            (timedelta(seconds=8), timedelta(seconds=2), timedelta(seconds=8)),
            (timedelta(seconds=1), timedelta(seconds=5), timedelta(seconds=5)),
        ],
    )
    def test_consumed_generation_returns_transition_due_or_floor(
        self,
        hass: Any,
        transition_offset: timedelta,
        route_floor_offset: timedelta,
        expected_offset: timedelta,
    ) -> None:
        """An already-consumed sample follows transition deadline clamped to route floor."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now + route_floor_offset - SmartMode.P1_MIN_UPDATE
        manager._p1_consumed_generation = 5
        manager._charge_lag_fast_eligible = Mock(return_value=False)
        manager._export_trim_fast_eligible = Mock(return_value=False)
        manager._pending_transition_due = Mock(return_value=now + transition_offset)

        sample = _P1RoutingSample(0, now, 5, False)
        assert manager._p1_followup_due(sample) == now + expected_offset

    @pytest.mark.parametrize(
        ("fast_change", "configured_offset", "transition_due", "expected_offset"),
        [
            (True, timedelta(seconds=3), timedelta(seconds=6), timedelta(seconds=3)),
            (True, timedelta(seconds=6), timedelta(seconds=3), timedelta(seconds=3)),
            (True, timedelta(seconds=3), None, timedelta(seconds=3)),
            (False, timedelta(seconds=7), timedelta(seconds=4), timedelta(seconds=4)),
            (False, timedelta(seconds=4), timedelta(seconds=7), timedelta(seconds=4)),
            (False, timedelta(seconds=5), None, timedelta(seconds=5)),
        ],
    )
    def test_unconsumed_sample_timing_permutations(
        self,
        hass: Any,
        fast_change: bool,
        configured_offset: timedelta,
        transition_due: timedelta | None,
        expected_offset: timedelta,
    ) -> None:
        """Unconsumed samples use fast/slow timing and combine with transition deadlines."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now - timedelta(seconds=10)
        manager._p1_consumed_generation = 0
        manager._charge_lag_fast_eligible = Mock(return_value=False)
        manager._export_trim_fast_eligible = Mock(return_value=False)
        if fast_change:
            manager.zero_fast = now + configured_offset
            manager.zero_next = now + timedelta(seconds=20)
        else:
            manager.zero_fast = now + timedelta(seconds=1)
            manager.zero_next = now + configured_offset
        manager._pending_transition_due = Mock(return_value=now + transition_due if transition_due else None)

        sample = _P1RoutingSample(50, now, 1, fast_change)
        assert manager._p1_followup_due(sample) == now + expected_offset

    def test_route_floor_clamps_all_deadlines(self, hass: Any) -> None:
        """Any computed deadline earlier than route floor is clamped to route floor."""
        manager = make_manager(hass)
        now = datetime.now()
        manager._p1_last_route_finished = now
        manager._p1_consumed_generation = 0
        manager._charge_lag_fast_eligible = Mock(return_value=False)
        manager._export_trim_fast_eligible = Mock(return_value=False)
        manager.zero_fast = now - timedelta(seconds=5)
        manager.zero_next = now - timedelta(seconds=5)
        manager._pending_transition_due = Mock(return_value=now - timedelta(seconds=3))

        sample = _P1RoutingSample(20, now, 1, False)
        assert manager._p1_followup_due(sample) == now + SmartMode.P1_MIN_UPDATE


class TestP1SpikeFilterPermutations:
    """Permutation tests for _is_p1_spike_increase."""

    def test_filter_disabled_always_resets_and_returns_false(self, hass: Any) -> None:
        """When disabled, any existing candidate is cleared and False is returned."""
        manager = make_manager(hass)
        manager.spike_filter.update_value(0)
        manager.p1_spike_started = datetime.now()
        manager.p1_spike_baseline = 100

        assert manager._is_p1_spike_increase(1000, datetime.now()) is False
        assert manager.p1_spike_started is None

    @pytest.mark.parametrize(
        ("p1", "baseline", "threshold", "expected_suppressed"),
        [
            (100, 0, 200, False),
            (200, 0, 200, True),
            (300, 0, 200, True),
            (150, 100, 50, True),
            (149, 100, 50, False),
        ],
    )
    def test_no_candidate_initialization(
        self,
        hass: Any,
        p1: int,
        baseline: int,
        threshold: int,
        expected_suppressed: bool,
    ) -> None:
        """Starting a spike candidate depends on delta reaching the threshold."""
        manager = make_manager(hass)
        manager.spike_filter.update_value(1)
        manager.spike_filter_threshold.update_value(threshold)
        manager.spike_filter_duration.update_value(3)
        manager.p1_history.clear()
        manager.p1_history.append(baseline)
        now = datetime.now()

        result = manager._is_p1_spike_increase(p1, now)
        assert result is expected_suppressed
        if expected_suppressed:
            assert manager.p1_spike_started == now
            assert manager.p1_spike_baseline == baseline
        else:
            assert manager.p1_spike_started is None

    @pytest.mark.parametrize(
        ("p1", "elapsed_seconds", "duration", "expected_suppressed", "candidate_cleared"),
        [
            (1000, 1.0, 3.0, True, False),
            (1000, 2.999, 3.0, True, False),
            (1000, 3.0, 3.0, False, True),
            (1000, 4.0, 3.0, False, True),
            (50, 1.0, 3.0, False, True),
            (50, 4.0, 3.0, False, True),
        ],
    )
    def test_active_candidate_evaluations(
        self,
        hass: Any,
        p1: int,
        elapsed_seconds: float,
        duration: float,
        expected_suppressed: bool,
        candidate_cleared: bool,
    ) -> None:
        """Active candidate suppression releases after duration or when reading drops."""
        manager = make_manager(hass)
        manager.spike_filter.update_value(1)
        manager.spike_filter_threshold.update_value(800)
        manager.spike_filter_duration.update_value(duration)
        started = datetime.now()
        manager.p1_spike_started = started
        manager.p1_spike_baseline = 0

        eval_time = started + timedelta(seconds=elapsed_seconds)
        result = manager._is_p1_spike_increase(p1, eval_time)
        assert result is expected_suppressed
        if candidate_cleared:
            assert manager.p1_spike_started is None
        else:
            assert manager.p1_spike_started == started


class TestFlowStopAllowsPermutations:
    """Permutation tests for _flow_stop_allows and flow-stop protection."""

    @pytest.mark.parametrize(
        ("protect_zero", "residual_w", "online", "gates_enabled", "bypassed", "operation"),
        [
            (False, 50, True, True, False, ManagerMode.MATCHING),
            (True, None, True, True, False, ManagerMode.MATCHING),
            (True, 50, False, True, False, ManagerMode.MATCHING),
            (True, 50, True, False, False, ManagerMode.MATCHING),
            (True, 50, True, True, True, ManagerMode.MATCHING),
            (True, 50, True, True, False, ManagerMode.MANUAL),
            (True, 50, True, True, False, ManagerMode.OFF),
        ],
    )
    def test_inactive_flow_protection_allows_stop_and_resets(
        self,
        hass: Any,
        protect_zero: bool,
        residual_w: int | None,
        online: bool,
        gates_enabled: bool,
        bypassed: bool,
        operation: ManagerMode,
    ) -> None:
        """When flow protection is inactive, stop is allowed and candidate resets."""
        device = make_device(hass, ac_mode=AcMode.OUTPUT, home_output=50)
        device.connectionStatus.update_value(SmartMode.CONNECTED if online else 0)
        manager = make_manager(hass, devices=(device,), operation=operation)
        manager._transition_gates_enabled = gates_enabled
        manager._transition_gates_bypassed = bypassed
        manager._reset_transition_candidate = Mock()

        allowed = manager._flow_stop_allows(
            device,
            _TransitionDirection.INPUT,
            residual_w,
            protect_zero=protect_zero,
        )

        assert allowed is True
        manager._reset_transition_candidate.assert_called_once_with(device, _TransitionDirection.INPUT)

    @pytest.mark.parametrize(
        ("direction", "actual_input", "home_output"),
        [
            (_TransitionDirection.OUTPUT, 15, 0),
            (_TransitionDirection.OUTPUT, 0, 0),
            (_TransitionDirection.INPUT, 0, 15),
            (_TransitionDirection.INPUT, 0, 0),
        ],
    )
    def test_low_actual_flow_allows_stop(
        self,
        hass: Any,
        direction: _TransitionDirection,
        actual_input: int,
        home_output: int,
    ) -> None:
        """When actual measured flow is at or below the floor (15W), stop is allowed."""
        device = make_device(hass, home_input=actual_input, home_output=home_output)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        manager._reset_transition_candidate = Mock()

        allowed = manager._flow_stop_allows(
            device,
            direction,
            50,
            protect_zero=True,
        )

        assert allowed is True
        manager._reset_transition_candidate.assert_called_once_with(device, direction)

    @pytest.mark.parametrize("evidence_allowed", [True, False])
    def test_active_flow_delegates_to_transition_evidence(
        self,
        hass: Any,
        evidence_allowed: bool,
    ) -> None:
        """Active flow with protection active delegates to _transition_evidence_allows."""
        device = make_device(hass, ac_mode=AcMode.OUTPUT, home_output=100)
        manager = make_manager(hass, devices=(device,), operation=ManagerMode.MATCHING, transition_gates=True)
        manager._transition_evidence_allows = Mock(return_value=evidence_allowed)

        allowed = manager._flow_stop_allows(
            device,
            _TransitionDirection.INPUT,
            50,
            protect_zero=True,
        )

        assert allowed is evidence_allowed
        manager._transition_evidence_allows.assert_called_once()


class TestAllocateProducedFloorPermutations:
    """Permutation tests for _allocate_produced_floor."""

    @pytest.mark.parametrize("setpoint", [0, -50])
    def test_zero_or_negative_setpoint(self, hass: Any, setpoint: int) -> None:
        """Non-positive setpoint returns all zero targets immediately."""
        dev = make_device(hass, level=50)
        manager = make_manager(hass, devices=(dev,))

        targets, remaining = manager._allocate_produced_floor(setpoint, [dev])
        assert targets == {dev: 0}
        assert remaining == setpoint

    def test_empty_devices_list(self, hass: Any) -> None:
        """Empty device list returns empty targets and unchanged setpoint."""
        manager = make_manager(hass)
        targets, remaining = manager._allocate_produced_floor(100, [])
        assert targets == {}
        assert remaining == 100

    def test_zero_produced_capacity(self, hass: Any) -> None:
        """When total produced limit is zero, returns zero targets and unchanged setpoint."""
        dev1 = make_device(hass, device_id="d1", level=30)
        dev2 = make_device(hass, device_id="d2", level=70)
        manager = make_manager(hass, devices=(dev1, dev2))
        manager._current_produced_output_limit = Mock(return_value=0)

        targets, remaining = manager._allocate_produced_floor(100, [dev1, dev2])
        assert targets == {dev1: 0, dev2: 0}
        assert remaining == 100

    def test_setpoint_exceeds_total_capacity(self, hass: Any) -> None:
        """When setpoint exceeds sum of caps, all devices get full capacity."""
        dev1 = make_device(hass, device_id="d1", level=30)
        dev2 = make_device(hass, device_id="d2", level=70)
        manager = make_manager(hass, devices=(dev1, dev2))
        caps = {dev1: 100, dev2: 200}
        manager._current_produced_output_limit = Mock(side_effect=lambda d, **_kwargs: caps[d])

        targets, remaining = manager._allocate_produced_floor(500, [dev1, dev2])
        assert targets == {dev1: 100, dev2: 200}
        assert remaining == 200

    def test_partial_allocation_integer_division_and_soc_order(self, hass: Any) -> None:
        """Partial allocation preserves exact integer budget without deficits and respects SoC order."""
        dev1 = make_device(hass, device_id="d1", level=20)
        dev2 = make_device(hass, device_id="d2", level=50)
        dev3 = make_device(hass, device_id="d3", level=80)
        manager = make_manager(hass, devices=(dev1, dev2, dev3))
        caps = {dev1: 100, dev2: 100, dev3: 100}
        manager._current_produced_output_limit = Mock(side_effect=lambda d, **_kwargs: caps[d])

        targets, remaining = manager._allocate_produced_floor(100, [dev1, dev2, dev3])
        assert sum(targets.values()) == 100
        assert remaining == 0
        assert targets[dev1] > 0
        assert targets[dev2] > 0
        assert targets[dev3] > 0


class TestPreparePowerRoutingFactReuse:
    """Tests for fact reuse in _prepare_power_routing and _unexplained_export_for_primary_input."""

    def test_unexplained_export_uses_input_source_battery_trim_capacity(self, hass: Any) -> None:
        """Unexplained export calculation subtracts battery trim capacity from input_source."""
        manager = make_manager(hass)
        routing = Mock()
        routing.selected_primary = None
        pv_floors = _PvFloorSummary(
            active_primary_produced_floor=0,
            active_non_primary_produced_floor=0,
            active_serving_pv_floor=0,
            replaceable_non_primary_serving_pv=0,
            uncovered_chargeable_serving_pv_floor=0,
        )
        input_source = _InputSourceSummary(
            source_budget=0,
            meter_export=100,
            battery_trim_capacity=30,
        )

        export = manager._unexplained_export_for_primary_input(
            -100,
            routing,
            pv_floors,
            input_source,
        )
        assert export == 70

    def test_unexplained_export_zero_when_battery_trim_covers_export(self, hass: Any) -> None:
        """Unexplained export is zero when battery trim capacity covers all meter export."""
        manager = make_manager(hass)
        routing = Mock()
        routing.selected_primary = None
        pv_floors = _PvFloorSummary(
            active_primary_produced_floor=0,
            active_non_primary_produced_floor=0,
            active_serving_pv_floor=0,
            replaceable_non_primary_serving_pv=0,
            uncovered_chargeable_serving_pv_floor=0,
        )
        input_source = _InputSourceSummary(
            source_budget=0,
            meter_export=50,
            battery_trim_capacity=100,
        )

        export = manager._unexplained_export_for_primary_input(
            -50,
            routing,
            pv_floors,
            input_source,
        )
        assert export == 0

    def test_unexplained_export_zero_when_p1_non_negative(self, hass: Any) -> None:
        """Unexplained export is zero when meter export is zero."""
        manager = make_manager(hass)
        routing = Mock()
        pv_floors = Mock()
        input_source = Mock()

        export = manager._unexplained_export_for_primary_input(
            50,
            routing,
            pv_floors,
            input_source,
        )
        assert export == 0


class TestTrueGridLoadingCounter:
    """Tests for true grid loading counter (aggrNetGridCharge) and solar accounting."""

    def test_get_total_solar_power_from_configured_sensor(self, hass: Any) -> None:
        """Total solar power should read from configured sensor with W or kW units."""
        from .common import config_entry_data

        cfg = {**config_entry_data(), CONF_TOTAL_SOLAR: "sensor.rooftop_solar"}
        manager = make_manager(hass, config_data=cfg)

        # Sensor in W
        hass.states.async_set("sensor.rooftop_solar", "750", {"unit_of_measurement": "W"})
        assert manager._get_total_solar_power() == 750.0

        # Sensor in kW
        hass.states.async_set("sensor.rooftop_solar", "2.4", {"unit_of_measurement": "kW"})
        assert manager._get_total_solar_power() == 2400.0

        # Sensor unavailable -> fallback to Zendure devices
        hass.states.async_set("sensor.rooftop_solar", "unavailable", {})
        device = make_device(hass, device_id="sf1")
        device.solarInput.update_value(320)
        manager.devices = [device]
        assert manager._get_total_solar_power() == 320.0

        # Sensor reporting energy in kWh -> rejected with warning, fallback to Zendure devices
        hass.states.async_set("sensor.rooftop_solar", "150.0", {"unit_of_measurement": "kWh"})
        assert manager._get_total_solar_power() == 320.0

    @pytest.mark.parametrize("empty_solar_val", [None, ""])
    def test_get_total_solar_power_fallback_to_zendure_pv(self, hass: Any, empty_solar_val: Any) -> None:
        """When total solar sensor is omitted, None, or empty string, sum Zendure PV inputs."""
        from .common import config_entry_data

        cfg = {**config_entry_data()}
        if empty_solar_val is not None:
            cfg[CONF_TOTAL_SOLAR] = empty_solar_val
        manager = make_manager(hass, config_data=cfg)
        device1 = make_device(hass, device_id="sf1")
        device1.solarInput.update_value(200)
        device2 = make_device(hass, device_id="sf2")
        device2.solarInput.update_value(350)
        manager.devices = [device1, device2]

        assert manager._get_total_solar_power() == 550.0

    def test_grid_charge_accounting_zero_during_export(self, hass: Any) -> None:
        """True grid loading must be 0 W when P1 is exporting (<= 0)."""
        device = make_device(hass, device_id="sf1", home_input=600, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, devices=(device,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        manager._update_grid_charge_accounting(-150, t0)

        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 0.0

    def test_grid_charge_accounting_gross_solar_covers_charging(self, hass: Any) -> None:
        """When total solar >= AC charging power, grid loading is 0 W even if house imports."""
        from .common import config_entry_data

        cfg = {**config_entry_data(), CONF_TOTAL_SOLAR: "sensor.total_solar"}
        device = make_device(hass, device_id="sf1", home_input=500, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, config_data=cfg, devices=[device])
        hass.states.async_set("sensor.total_solar", "800", {"unit_of_measurement": "W"})

        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        # House is importing 300 W (e.g. oven running), but solar (800 W) covers battery (500 W)
        manager._update_grid_charge_accounting(300, t0)

        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 0.0

    def test_grid_charge_accounting_unbacked_and_kwh_accumulation(self, hass: Any) -> None:
        """Unbacked AC charge accumulates kWh correctly based on Riemann sum."""
        device = make_device(hass, device_id="sf1", home_input=500, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, devices=(device,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        manager._update_grid_charge_accounting(500, t0)
        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 500.0

        # One hour later, still charging at 500 W from grid -> 0.5 kWh added
        t1 = t0 + timedelta(hours=1)
        manager._update_grid_charge_accounting(500, t1)
        val = device.aggrNetGridCharge._attr_native_value
        assert isinstance(val, (int, float))
        assert pytest.approx(float(val), rel=1e-3) == 0.5

    def test_grid_charge_aggregation_multi_step_timeline(self, hass: Any) -> None:
        """Verify dynamic aggregation across a realistic multi-step time-series."""
        from .common import config_entry_data

        cfg = {**config_entry_data(), CONF_TOTAL_SOLAR: "sensor.total_solar"}
        device = make_device(hass, device_id="sf1", home_input=600, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, config_data=cfg, devices=[device])

        def _kwh(dev: Any) -> float:
            assert dev.aggrNetGridCharge is not None
            v = dev.aggrNetGridCharge._attr_native_value
            assert isinstance(v, (int, float))
            return float(v)

        # Step 0: 12:00 - Start charging 600 W, 0 W solar, 600 W P1 import
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)
        hass.states.async_set("sensor.total_solar", "0", {"unit_of_measurement": "W"})
        manager._update_grid_charge_accounting(600, t0)
        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 600.0
        assert _kwh(device) == 0.0

        # Step 1: 12:30 (+30m) - 600 W drawn for 30m -> 0.30 kWh. Solar rises to 400 W, P1 drops to 200 W.
        t1 = t0 + timedelta(minutes=30)
        hass.states.async_set("sensor.total_solar", "400", {"unit_of_measurement": "W"})
        manager._update_grid_charge_accounting(200, t1)
        assert device.aggrNetGridCharge.last_value == 200.0
        assert pytest.approx(_kwh(device), rel=1e-3) == 0.30

        # Step 2: 13:00 (+30m) - 200 W drawn for 30m -> +0.10 kWh (Total 0.40 kWh). Solar surges to 1000 W (export).
        t2 = t1 + timedelta(minutes=30)
        hass.states.async_set("sensor.total_solar", "1000", {"unit_of_measurement": "W"})
        manager._update_grid_charge_accounting(-400, t2)
        assert device.aggrNetGridCharge.last_value == 0.0
        assert pytest.approx(_kwh(device), rel=1e-3) == 0.40

        # Step 3: 13:30 (+30m) - 0 W drawn -> +0.00 kWh. Device completes charging (input drops to 0 W).
        t3 = t2 + timedelta(minutes=30)
        device.homeInput.update_value(0)
        manager._update_grid_charge_accounting(-400, t3)
        assert device.aggrNetGridCharge.last_value == 0.0
        assert pytest.approx(_kwh(device), rel=1e-3) == 0.40

        # Step 4: Next day across midnight (08:00 UTC) - total_increasing must not reset.
        t4 = datetime(2026, 10, 21, 8, 0, 0, tzinfo=UTC)
        manager._update_grid_charge_accounting(100, t4)
        assert pytest.approx(_kwh(device), rel=1e-3) == 0.40

    def test_grid_charge_accounting_bounded_by_p1_import(self, hass: Any) -> None:
        """Grid charging power cannot exceed actual P1 grid import."""
        device = make_device(hass, device_id="sf1", home_input=800, ac_mode=AcMode.INPUT)
        manager = make_manager(hass, devices=(device,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        # Device draws 800 W, but grid only supplies 300 W (e.g. another local AC source supplies 500 W)
        manager._update_grid_charge_accounting(300, t0)

        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 300.0

    def test_grid_charge_accounting_multi_device_priority(self, hass: Any) -> None:
        """Primary device receives solar first; Secondary absorbs grid import first."""
        from .common import config_entry_data

        cfg = {**config_entry_data(), CONF_TOTAL_SOLAR: "sensor.total_solar"}
        primary = make_device(hass, device_id="prim", home_input=400, ac_mode=AcMode.INPUT)
        secondary = make_device(hass, device_id="sec", home_input=400, ac_mode=AcMode.INPUT)
        manager = make_manager(
            hass,
            config_data=cfg,
            devices=(primary, secondary),
            primary_device_id="prim",
        )
        # 400 W solar, 400 W grid import
        hass.states.async_set("sensor.total_solar", "400", {"unit_of_measurement": "W"})

        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)
        manager._update_grid_charge_accounting(400, t0)

        assert primary.aggrNetGridCharge is not None
        assert secondary.aggrNetGridCharge is not None
        # Primary gets 400 W solar -> 0 W grid charge
        assert primary.aggrNetGridCharge.last_value == 0.0
        # Secondary gets 0 W solar -> absorbs all 400 W grid import
        assert secondary.aggrNetGridCharge.last_value == 400.0

    def test_grid_charge_accounting_dc_only_device_ignored(self, hass: Any) -> None:
        """DC-only device (Hub1200) without aggrNetGridCharge is ignored safely."""
        from custom_components.zendure_ha.devices.hub1200 import Hub1200

        from .common import make_device_definition

        hub = Hub1200(
            hass,
            "h1",
            "Hub 1200",
            make_device_definition(device_id="h1", device_name="Hub 1200", product_model="hub1200"),
        )
        manager = make_manager(hass, devices=(hub,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        # Should not raise any attribute error
        manager._update_grid_charge_accounting(500, t0)
        assert hub.aggrNetGridCharge is None

    def test_grid_charge_accounting_accounts_ac_input_in_output_mode(self, hass: Any) -> None:
        """AC intake while in output mode (e.g. low-SoC battery recovery) accumulates net grid charge."""
        device = make_device(hass, device_id="sf1", home_input=500, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        manager._update_grid_charge_accounting(500, t0)
        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 500.0

        # 30 minutes later, still drawing 500 W from grid -> 0.25 kWh accumulated
        t1 = t0 + timedelta(minutes=30)
        manager._update_grid_charge_accounting(500, t1)
        val = device.aggrNetGridCharge._attr_native_value
        assert isinstance(val, (int, float))
        assert pytest.approx(float(val), rel=1e-3) == 0.25

    def test_grid_charge_accounting_zero_when_home_input_zero_in_output_mode(self, hass: Any) -> None:
        """Standard output mode without AC input draws 0 W grid charge."""
        device = make_device(hass, device_id="sf1", home_input=0, ac_mode=AcMode.OUTPUT)
        manager = make_manager(hass, devices=(device,))
        t0 = datetime(2026, 10, 20, 12, 0, 0, tzinfo=UTC)

        manager._update_grid_charge_accounting(500, t0)
        assert device.aggrNetGridCharge is not None
        assert device.aggrNetGridCharge.last_value == 0.0


class TestLoadDropExportTrimAndCharge:
    """Regression tests for 2026-11-07 load-drop export deadlock and input eligibility."""

    async def test_load_drop_export_trim_stops_output_without_flow_hold(self, hass: Any) -> None:
        """When household load drops creating -75 W export with 60 W output, output trims to 0 W."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-load-drop-primary",
            device_name="sf800 pro load drop primary",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            battery_input=14,
            input_limit=0,
            output_limit=60,
        )
        primary.solarInput.update_value(74)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        now = datetime(2026, 11, 7, 12, 44, 0, tzinfo=UTC)
        await _run_prepared_power_routing(manager, -75, now)

        primary.power_charge.assert_not_awaited()
        # Must trim output to 0 W without being held at 60 W by flow-stop protection
        primary.power_discharge.assert_awaited_once_with(0)

    async def test_load_drop_external_surplus_admits_primary_input(self, hass: Any) -> None:
        """External solar surplus above primary output admits primary input mode."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-unexplained-export",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            battery_input=14,
            output_limit=60,
        )
        primary.solarInput.update_value(74)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        now = datetime(2026, 11, 7, 12, 44, 0, tzinfo=UTC)
        manager._reset_power_distribution_state()
        setpoint = await manager._poll_devices_and_prepare_routing_state(-80)
        intent, _routing, _ = manager._prepare_power_routing(-80, now, setpoint)

        # Primary should be allowed to enter input mode because 80 - 60 = 20 W > 15 W
        assert intent.selected_primary_input_allowed is True

    async def test_load_drop_follow_on_cycle_preserves_zero_output(self, hass: Any) -> None:
        """After output is trimmed to zero, follow-on cycle with low export preserves 0 W output."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="sf800-pro-follow-on-primary",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=0,
            battery_input=74,
            input_limit=0,
            output_limit=0,
        )
        primary.solarInput.update_value(74)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)

        now = datetime(2026, 11, 7, 12, 44, 10, tzinfo=UTC)
        await _run_prepared_power_routing(manager, -15, now)

        primary.power_charge.assert_not_awaited()
        # Output is already zero; no redundant discharge command should be sent
        primary.power_discharge.assert_not_awaited()


class TestNonFullPassIndicatorStability:
    """Regression tests for 2026-11-24 non-full pass=on solar-to-battery fluctuations."""

    @pytest.mark.parametrize(
        ("p1", "solar_w"),
        [
            (5, 342),
            (40, 349),
            (92, 237),
        ],
    )
    async def test_reserve_primary_with_pass_on_preserves_solar_output(
        self,
        hass: Any,
        p1: int,
        solar_w: int,
    ) -> None:
        """A reserve primary reporting pass=on at zero battery flow must keep its full solar output target."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-reserve-pass-on",
            device_name="wz balkon reserve pass on",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=solar_w,
            output_limit=solar_w,
            input_limit=0,
            battery_input=0,
            battery_output=0,
        )
        primary.solarInput.update_value(solar_w)
        primary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        now = datetime(2026, 11, 24, 13, 5, 7, tzinfo=UTC)
        await _run_prepared_power_routing(manager, p1, now)

        assert primary.state is DeviceState.SOCRESERVE
        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(solar_w)

    async def test_normal_primary_with_pass_on_adds_demand_on_top_of_solar_output(
        self,
        hass: Any,
    ) -> None:
        """A normal primary reporting pass=on at zero battery flow must add positive P1 to its solar floor."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-normal-pass-on",
            device_name="wz balkon normal pass on",
            product_model="SolarFlow 800 Pro",
            level=50,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=342,
            output_limit=342,
            input_limit=0,
            battery_input=0,
            battery_output=0,
        )
        primary.solarInput.update_value(342)
        primary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        now = datetime(2026, 11, 24, 13, 5, 7, tzinfo=UTC)
        await _run_prepared_power_routing(manager, 40, now)

        assert primary.state is DeviceState.INACTIVE
        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(382)

    async def test_reserve_primary_with_pass_on_trims_to_zero_under_export(
        self,
        hass: Any,
    ) -> None:
        """A reserve primary reporting pass=on must still receive a 0 W discharge command when export-trimmed to zero."""
        primary = make_device(
            hass,
            device_cls=SolarFlow800Pro,
            device_id="wz-balkon-reserve-pass-on-trim-zero",
            device_name="wz balkon reserve pass on trim zero",
            product_model="SolarFlow 800 Pro",
            level=10,
            min_soc=5,
            reserve=10,
            soc_set=100,
            ac_mode=AcMode.OUTPUT,
            home_output=60,
            output_limit=60,
            input_limit=0,
            battery_input=0,
            battery_output=0,
        )
        primary.solarInput.update_value(60)
        primary.byPass.update_value(1)
        manager = make_manager(
            hass,
            devices=(primary,),
            operation=ManagerMode.MATCHING,
            primary_device_id=primary.deviceId,
            transition_gates=True,
            charge_time=datetime.min.replace(tzinfo=UTC),
        )
        primary.power_get = AsyncMock(return_value=True)
        primary.power_charge = AsyncMock(side_effect=lambda power: power)
        primary.power_discharge = AsyncMock(side_effect=lambda power: power)
        primary.power_bypass = AsyncMock(return_value=0)

        now = datetime(2026, 11, 24, 13, 5, 7, tzinfo=UTC)
        await _run_prepared_power_routing(manager, -75, now)

        primary.power_charge.assert_not_awaited()
        primary.power_bypass.assert_not_awaited()
        primary.power_discharge.assert_awaited_once_with(0)
