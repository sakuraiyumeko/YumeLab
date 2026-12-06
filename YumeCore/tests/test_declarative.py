import unittest
from unittest.mock import MagicMock, patch
import os
import sys

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(base_dir, "PICO"))

import hardware
from hardware import HardwareManager
from devices import Device, DeviceRegistry, PropertyBacked
from declarative import Sensor, make_temperature_sensor
from events import EventBus


class TestPropertyBacked(unittest.TestCase):
    def _device(self):
        class Dummy(PropertyBacked):
            device_id = "test.dummy"
            device_type = "dummy"

        dev = Dummy()
        dev.properties = {
            "value": {"readable": True, "writable": False},
            "setting": {"readable": True, "writable": True},
            "secret": {"readable": False, "writable": True},
        }
        return dev

    def test_default_caching(self):
        dev = self._device()
        self.assertIsInstance(dev, Device)

        self.assertEqual(dev.write("setting", 42), 42)
        self.assertEqual(dev.read("setting"), 42)

    def test_error_strings_unchanged(self):
        dev = self._device()

        with self.assertRaises(ValueError) as ctx:
            dev.read("nope")
        self.assertEqual(str(ctx.exception), "UNKNOWN_PROPERTY: nope")

        with self.assertRaises(ValueError) as ctx:
            dev.write("value", 1)
        self.assertEqual(str(ctx.exception), "PROPERTY_READ_ONLY: value")

        with self.assertRaises(ValueError) as ctx:
            dev.read("secret")
        self.assertEqual(str(ctx.exception), "PROPERTY_WRITE_ONLY: secret")

        with self.assertRaises(ValueError) as ctx:
            dev.write("nope", 1)
        self.assertEqual(str(ctx.exception), "UNKNOWN_PROPERTY: nope")


class TestDeclarativeSensor(unittest.TestCase):
    def test_sample_decode_and_event(self):
        bus = EventBus()
        seen = []
        bus.subscribe("test.linear.changed", lambda data: seen.append(data))

        sensor = Sensor(
            device_id="test.linear",
            device_type="linear_sensor",
            properties={
                "value": {"readable": True, "writable": False},
                "raw": {"readable": True, "writable": False},
            },
            setup=lambda hw: hw,
            sample=lambda handle: handle["raw"],
            decode=lambda raw: round(raw / 10.0, 1),
            hardware={"raw": 512},
            event_bus=bus,
        )

        # Initial sample is taken in the constructor
        self.assertEqual(sensor.read("raw"), 512)
        self.assertEqual(sensor.read("value"), 51.2)
        self.assertEqual(sensor.device_id, "test.linear")
        self.assertEqual(sensor.info()["type"], "linear_sensor")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], {"value": 51.2, "raw": 512})

    def test_deadband(self):
        bus = EventBus()
        seen = []
        bus.subscribe("test.db.changed", lambda data: seen.append(data))

        holder = {"raw": 100}
        sensor = Sensor(
            device_id="test.db",
            device_type="counter",
            properties={"value": {"readable": True, "writable": False}},
            hardware=holder,
            sample=lambda h: h["raw"],
            event_bus=bus,
            deadband=5,
        )
        self.assertEqual(len(seen), 1)

        # Below the deadband: no new event, but the reading still refreshes
        holder["raw"] = 103
        sensor.update()
        self.assertEqual(len(seen), 1)
        self.assertEqual(sensor.read("value"), 103)

        # Exactly at the deadband: publishes
        holder["raw"] = 108
        sensor.update()
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[-1]["value"], 108)

    def test_deadband_none_publishes_every_sample(self):
        bus = EventBus()
        seen = []
        bus.subscribe("test.live.changed", lambda data: seen.append(data))

        sensor = Sensor(
            device_id="test.live",
            device_type="counter",
            properties={"value": {"readable": True, "writable": False}},
            sample=lambda _: 7,
            event_bus=bus,
        )
        sensor.update()
        sensor.update()
        self.assertEqual(len(seen), 3)

    def test_read_only_property_rules(self):
        sensor = Sensor(
            device_id="test.ro",
            device_type="counter",
            properties={"value": {"readable": True, "writable": False}},
            sample=lambda _: 1,
        )

        with self.assertRaises(ValueError) as ctx:
            sensor.write("value", 2)
        self.assertEqual(str(ctx.exception), "PROPERTY_READ_ONLY: value")

        with self.assertRaises(ValueError) as ctx:
            sensor.read("missing")
        self.assertEqual(str(ctx.exception), "UNKNOWN_PROPERTY: missing")

    def test_teardown_called_by_deinit(self):
        released = []
        sensor = Sensor(
            device_id="test.hw",
            device_type="counter",
            properties={"value": {"readable": True, "writable": False}},
            setup=lambda hw: hw,
            teardown=lambda: released.append(True),
            sample=lambda h: 0,
            hardware=object(),
        )

        registry = DeviceRegistry()
        registry.register(sensor)
        registry.unregister("test.hw")
        self.assertEqual(released, [True])

    def test_without_sample_never_updates(self):
        sensor = Sensor(
            device_id="test.idle",
            device_type="counter",
            properties={"value": {"readable": True, "writable": False}},
            initial={"value": 3},
        )
        sensor.update()
        self.assertEqual(sensor.read("value"), 3)


class TestTemperatureSensorDeclarative(unittest.TestCase):
    def test_matches_datasheet_formula(self):
        mock_adc = MagicMock()
        mock_adc.read_u16.return_value = 14000

        with patch.object(hardware, "ADC", return_value=mock_adc):
            hw = HardwareManager()
            sensor = make_temperature_sensor(hw, event_bus=None, deadband=0.1)

        # Reference: same formula as the hand-written driver
        raw = 14000
        expected = round(27.0 - (raw * 3.3 / 65535 - 0.706) / 0.001721, 2)

        self.assertEqual(sensor.read("raw"), raw)
        self.assertEqual(sensor.read("value"), expected)
        self.assertIsInstance(sensor.read("value"), float)

        with self.assertRaises(ValueError):
            sensor.write("value", 30)

    def test_releases_internal_temp_adc(self):
        mock_adc = MagicMock()
        mock_adc.read_u16.return_value = 14000

        with patch.object(hardware, "ADC", return_value=mock_adc):
            hw = HardwareManager()
            registry = DeviceRegistry()
            registry.register(make_temperature_sensor(hw))
            self.assertEqual(hw._internal_temp_claimed_by, "sensor.temperature")

            registry.unregister("sensor.temperature")
            self.assertIsNone(hw._internal_temp_claimed_by)

            # Claiming again must work after the release
            registry.register(make_temperature_sensor(hw))
            self.assertEqual(hw._internal_temp_claimed_by, "sensor.temperature")

    def test_event_topic_and_payload(self):
        mock_adc = MagicMock()
        mock_adc.read_u16.return_value = 14000

        bus = EventBus()
        seen = []
        bus.subscribe("sensor.temperature.changed", lambda data: seen.append(data))

        with patch.object(hardware, "ADC", return_value=mock_adc):
            hw = HardwareManager()
            sensor = make_temperature_sensor(hw, event_bus=bus, deadband=0.1)

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["raw"], 14000)
        self.assertEqual(seen[0]["value"], sensor.read("value"))

        # Same input twice: no additional event
        sensor.update()
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
