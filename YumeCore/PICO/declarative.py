"""
YumeCore Declarative Sensors.
Folds the usual "sample -> decode -> cache -> publish on deadband" boilerplate
into one Sensor class, so adding a plain single-channel sensor is a few lines
of declaration instead of a copy-pasted driver class.

Devices with state machines, multi-register protocols, timing constraints or
exclusive resources that need a real deinit still belong in a hand-written
Device / PropertyBacked subclass.
"""

from devices import PropertyBacked


class Sensor(PropertyBacked):
    """
    Declarative sensor.

    setup(hardware)     creates the hardware handle (optional; the handle is
                        passed to sample(), and hardware itself when omitted)
    sample(handle)      reads one raw value (required)
    decode(raw)         raw -> physical value (optional; raw is used as-is)
    teardown()          releases whatever setup() claimed (optional)

    Every update() stores the decoded value under `value_property` and the raw
    reading under "raw"; an event is published on `event_topic` (defaults to
    "<device_id>.changed") with payload {"value": ..., "raw": ...}.
    With deadband=None every sample publishes, otherwise only changes of at
    least `deadband` do.
    """

    def __init__(self, device_id, device_type, properties,
                 setup=None, sample=None, decode=None, teardown=None,
                 hardware=None, event_bus=None, event_topic=None,
                 deadband=None, value_property="value", initial=None):
        super().__init__()
        self.device_id = device_id
        self.device_type = device_type
        self.properties = properties
        self._event_bus = event_bus
        self._topic = event_topic or "{}.changed".format(device_id)
        self._deadband = deadband
        self._value_property = value_property
        self._sample = sample
        self._decode = decode
        self._teardown = teardown
        self._handle = setup(hardware) if setup is not None else hardware
        self._last_published = None

        if initial:
            self._values.update(initial)
        if sample is not None:
            self.update()

    def update(self):
        if self._sample is None:
            return

        raw = self._sample(self._handle)
        value = self._decode(raw) if self._decode is not None else raw
        self._values[self._value_property] = value
        self._values["raw"] = raw

        if self._event_bus is None:
            return

        if (self._deadband is None
                or self._last_published is None
                or abs(value - self._last_published) >= self._deadband):
            self._last_published = value
            self._event_bus.publish(self._topic, {"value": value, "raw": raw})

    def deinit(self):
        if self._teardown is not None:
            self._teardown()


def make_temperature_sensor(hardware, event_bus=None, device_id="sensor.temperature", deadband=0.1):
    """
    RP2040 internal temperature sensor (ADC channel 4, never touches GPIO 4).

    The formula is the one from the RP2040 datasheet; the value is rounded to
    two decimals exactly like the hand-written driver it replaces.
    """
    def decode_temp(raw):
        voltage = raw * 3.3 / 65535
        # RP2040 datasheet: Temp = 27 - (ADC_V - 0.706) / 0.001721
        return round(27.0 - (voltage - 0.706) / 0.001721, 2)

    return Sensor(
        device_id=device_id,
        device_type="temperature_sensor",
        properties={
            "value": {"readable": True, "writable": False, "unit": "C"},
            "raw": {"readable": True, "writable": False, "unit": "u16"},
        },
        hardware=hardware,
        setup=lambda hw: hw.create_internal_temp_adc(owner=device_id),
        teardown=hardware.release_internal_temp_adc,
        sample=lambda adc: adc.read_u16(),
        decode=decode_temp,
        event_bus=event_bus,
        event_topic="sensor.temperature.changed",
        deadband=deadband,
    )
