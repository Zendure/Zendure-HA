"""SolarFlow 3000 MIX AC+ device integration."""

from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.zendure_ha.device import ZendureZenSdk
from custom_components.zendure_ha.sensor import ZendureRestoreSensor, ZendureSensor


class SolarFlow3000MixACPlus(ZendureZenSdk):
    has_internal_i8000 = True

    def __init__(
        self, hass: HomeAssistant, deviceId: str, prodName: str, definition: Any
    ) -> None:
        """Initialise the SolarFlow 3000 MIX AC+."""
        super().__init__(
            hass, deviceId, prodName, definition["productModel"], definition
        )
        # Use the factory limits until the device reports its configured limits.
        self.setLimits(-800, 800)
        self.offGrid = ZendureSensor(
            self, "gridOffPower", None, "W", "power", "measurement"
        )
        self.aggrOffGrid = ZendureRestoreSensor(
            self, "aggrGridOffPower", None, "kWh", "energy", "total", 2
        )

    @property
    def pwr_offgrid(self) -> int:
        """Get the offgrid power."""
        return self.offGrid.asInt
