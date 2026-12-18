"""Module for the Solarflow4000 device integration in Home Assistant."""

import logging
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.zendure_ha.device import ZendureZenSdk
from custom_components.zendure_ha.sensor import ZendureRestoreSensor, ZendureSensor

_LOGGER = logging.getLogger(__name__)


class SolarFlow4000ACPlus(ZendureZenSdk):
    """Zendure SolarFlow 4000 AC+ device."""

    def __init__(self, hass: HomeAssistant, deviceId: str, prodName: str, definition: Any) -> None:
        """Initialise SolarFlow4000ACPlus."""
        super().__init__(hass, deviceId, prodName, definition["productModel"], definition)
        self.setLimits(-3200, 2400)
        self.maxSolar = -2400
        self.offGrid = ZendureSensor(self, "gridOffPower", None, "W", "power", "measurement")
        self.aggrOffGrid = ZendureRestoreSensor(self, "aggrGridOffPower", None, "kWh", "energy", "total", 2)

    @property
    def pwr_offgrid(self) -> int:
        """Get the offgrid power."""
        return self.offGrid.asInt


class SolarFlow3000Mix(SolarFlow4000ACPlus):
    """Zendure SolarFlow 3000 Mix AC+ device."""

    def __init__(self, hass: HomeAssistant, deviceId: str, prodName: str, definition: Any) -> None:
        """Initialise SolarFlow3000Mix."""
        super().__init__(hass, deviceId, prodName, definition)
        self.setLimits(-3000, 3000)


class SolarFlow3600Mix(SolarFlow4000ACPlus):
    """Zendure SolarFlow 3600/3680/4000 Mix and Max devices rated at 3600 W."""

    def __init__(self, hass: HomeAssistant, deviceId: str, prodName: str, definition: Any) -> None:
        """Initialise SolarFlow3600Mix."""
        super().__init__(hass, deviceId, prodName, definition)
        self.setLimits(-3600, 3600)
        self.maxSolar = -3000


SolarFlow4000AC_Plus = SolarFlow4000ACPlus
