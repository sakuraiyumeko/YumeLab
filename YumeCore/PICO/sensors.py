"""
YumeCore Sensors.
Implements sensor devices (TemperatureSensor, AnalogSensor, DigitalInputSensor,
LightSensor). Sensors gather data and publish events; they make no business
decisions.

read()/write() dispatch lives in PropertyBacked (devices.py); these classes only
deal with sampling and calibration. The internal temperature sensor moved to
declarative.py (make_temperature_sensor) - see TemperatureSensor below.
"""

import math

from devices import PropertyBacked
from declarative import make_temperature_sensor

try:
    from machine import Pin
except ImportError:
    Pin = None


def TemperatureSensor(hardware, device_id="sensor.temperature", event_bus=None, deadband=0.1):
    """
    DEPRECATED: kept for one release, use declarative.make_temperature_sensor().

    Same signature as before so existing call sites and tests keep working; the
    behaviour is the declarative implementation, bit for bit.
    """
    return make_temperature_sensor(
        hardware,
        event_bus=event_bus,
        device_id=device_id,
        deadband=deadband,
    )


class AnalogSensor(PropertyBacked):
    """
    General analog sensor using an external GPIO pin (26, 27, 28, 29).
    """
    device_type = "analog_sensor"

    def __init__(self, hardware, pin, device_id=None):
        super().__init__()
        self.device_id = device_id or "sensor.analog.{}".format(pin)
        self.hardware = hardware
        self.pin = pin

        self.properties = {
            "raw": {"readable": True, "writable": False, "unit": "u16"},
            "voltage": {"readable": True, "writable": False, "unit": "V"},
        }

        self._adc = hardware.create_adc(pin, owner=self.device_id)
        self.update()

    def update(self):
        raw = self._adc.read_u16()
        self._values["raw"] = raw
        self._values["voltage"] = round(raw * 3.3 / 65535, 3)

    def deinit(self):
        self.hardware.release_pin(self.pin)


class DigitalInputSensor(PropertyBacked):
    """
    General digital input sensor (e.g. physical button, reed switch).
    """
    device_type = "digital_input"

    def __init__(self, hardware, pin, device_id=None, pull=None):
        super().__init__()
        self.device_id = device_id or "sensor.digital.{}".format(pin)
        self.hardware = hardware
        self.pin = pin

        self.properties = {
            "value": {"readable": True, "writable": False},
        }

        pull_mode = None
        if Pin is not None:
            if pull == "UP":
                pull_mode = getattr(Pin, "PULL_UP", None)
            elif pull == "DOWN":
                pull_mode = getattr(Pin, "PULL_DOWN", None)

        self._pin_obj = hardware.create_pin(pin, mode=getattr(Pin, "IN", 0) if Pin else 0, pull=pull_mode, owner=self.device_id)

    def _read_value(self, property_name):
        return self._pin_obj.value()

    def deinit(self):
        self.hardware.release_pin(self.pin)



"""
Specific Sensors
"""

class LightSensor(AnalogSensor):
    """
    Ambient light sensor with configurable calibration and response curve.

    - curve="linear": brightness = (raw - dark_raw) / (bright_raw - dark_raw) * 100
    - curve="log":    brightness = 100 * ln(raw / dark_raw) / ln(bright_raw / dark_raw)

    The log curve is intended for photodiodes whose useful indoor level sits far
    below full scale (e.g. dark=780, indoor=6100, full=65535): it maps the whole
    range perceptually instead of squeezing normal indoor light into a few percent.
    """
    device_type = "light_sensor"

    def __init__(
        self,
        hardware,
        pin,
        device_id=None,
        dark_raw=1040,
        bright_raw=65535,
        event_bus=None,
        deadband=1.0,
        curve="linear"
    ):
        if bright_raw == dark_raw:
            raise ValueError("INVALID_CALIBRATION: bright_raw and dark_raw cannot be equal")

        self.curve = str(curve).lower()
        if self.curve in ("log", "logarithmic"):
            self.curve = "log"
            if bright_raw <= dark_raw:
                raise ValueError(
                    "INVALID_CALIBRATION: log curve requires bright_raw > dark_raw"
                )
        elif self.curve != "linear":
            raise ValueError("INVALID_CURVE: {}".format(curve))

        self.dark_raw = dark_raw
        self.bright_raw = bright_raw
        self.event_bus = event_bus
        self.deadband = float(deadband)
        self._last_published_brightness = None

        super().__init__(hardware, pin, device_id)

        self.properties = dict(self.properties)
        self.properties["brightness"] = {
            "readable": True,
            "writable": False,
            "unit": "%"
        }

    def _get_brightness(self):
        raw = self._values["raw"]

        if self.curve == "log":
            if raw <= self.dark_raw:
                return 0.0
            value = (
                100.0
                * math.log(raw / self.dark_raw)
                / math.log(self.bright_raw / self.dark_raw)
            )
        else:
            value = (
                (raw - self.dark_raw)
                / (self.bright_raw - self.dark_raw)
                * 100
            )

        return round(max(0, min(100, value)), 1)

    def update(self):
        super().update()

        brightness = self._get_brightness()
        self._values["brightness"] = brightness

        if self.event_bus is None:
            return

        should_publish = (
            self._last_published_brightness is None
            or abs(
                brightness - self._last_published_brightness
            ) >= self.deadband
        )

        if should_publish:
            self._last_published_brightness = brightness

            self.event_bus.publish(
                "sensor.light.changed",
                {
                    "value": brightness,
                    "raw": self._values["raw"]
                }
            )
