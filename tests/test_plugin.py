"""Unit tests for the Fully Kiosk plugin.

Run from the repository root:  python3 -m unittest discover -s tests -v

They load plugin.py with a fake Domoticz module (tests/fakes) and talk to a
small fake Fully Kiosk Remote Admin server and a fake Domoticz JSON API, both
running on localhost. No tablet or Domoticz installation is needed; only the
`requests` package that the plugin itself uses.
"""
import base64
import datetime
import importlib.util
import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "fakes"))
import Domoticz  # noqa: E402  (the fake)

PLUGIN = os.path.join(os.path.dirname(HERE), "plugin.py")

STATE = {}


def reset_state():
    STATE.clear()
    STATE.update({
        "password": "secret",
        "battery": 50,
        "brightness": 255,
        "charger": "Off",
        # Relative to now: a fixed date made the 16 h charger backup fire
        # once that date was more than 16 hours in the past.
        "charger_last_update": (
            datetime.datetime.now() - datetime.timedelta(minutes=5)
        ).strftime("%Y-%m-%d %H:%M:%S"),
        "set_brightness": None,
        "domoticz_auth": None,
    })


def _query(handler):
    return {k: v[0] for k, v in parse_qs(urlparse(handler.path).query).items()}


def _reply(handler, status, body=None):
    handler.send_response(status)
    handler.end_headers()
    if body is not None:
        handler.wfile.write(json.dumps(body).encode())


class FakeFully(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        q = _query(self)
        STATE["calls"] = STATE.get("calls", 0) + 1
        if q.get("cmd") == "loadUrl":
            STATE["loaded_url"] = q.get("url")
        if STATE.get("raw"):
            handler = self
            handler.send_response(200)
            handler.end_headers()
            handler.wfile.write(b"<html>Fully Remote Admin</html>")
            return
        if q.get("password") != STATE["password"]:
            # What Fully Kiosk sends for a wrong password: HTTP 200 + status Error
            return _reply(self, 200, {"status": "Error", "statustext": "Please login"})
        if q["cmd"] == "getDeviceInfo":
            return _reply(self, 200, {
                "batteryLevel": STATE["battery"],
                "screenBrightness": STATE["brightness"],
                "screenOn": True,
                "isInScreensaver": False,
                "isPlugged": STATE["charger"] == "On",
                "startUrl": "http://dashboard",
            })
        if q["cmd"] == "setScreenBrightness":
            STATE["set_brightness"] = q["value"]
        return _reply(self, 200, {"status": "OK", "statustext": "done"})


class FakeDomoticzApi(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if STATE["domoticz_auth"] and self.headers.get("Authorization") != STATE["domoticz_auth"]:
            return _reply(self, 401)
        q = _query(self)
        if q["param"] == "getdevices":
            return _reply(self, 200, {"result": [{"Status": STATE["charger"], "LastUpdate": STATE["charger_last_update"]}]})
        STATE["charger"] = q["switchcmd"]
        return _reply(self, 200, {"status": "OK"})


def _serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


FULLY = _serve(FakeFully)
DOMOTICZ_API = _serve(FakeDomoticzApi)


def base_parameters(**overrides):
    params = {
        "Version": "test",
        "Address": "127.0.0.1",
        "Port": str(FULLY.server_address[1]),
        "Password": "secret",
        "ChargerSwitchID": "5",
        "DomoticzHost": "127.0.0.1",
        "DomoticzPort": str(DOMOTICZ_API.server_address[1]),
        "RefreshInterval": "1",
        "EnableDebug": "false",
    }
    params.update(overrides)
    return params


def load_plugin(parameters):
    Domoticz.reset()
    spec = importlib.util.spec_from_file_location("fullykiosk_plugin", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    module.Devices = Domoticz.DEVICES
    module.Parameters = parameters
    module.Images = Domoticz.IMAGES
    spec.loader.exec_module(module)
    return module


def errors():
    return [m for kind, m in Domoticz.LOG if kind == "Error"]


class PluginTestCase(unittest.TestCase):
    parameters = {}

    def setUp(self):
        reset_state()
        self.plugin = load_plugin(base_parameters(**self.parameters))
        self.plugin.onStart()

    def tearDown(self):
        self.plugin.onStop()

    def poll(self):
        """One full heartbeat cycle: start the worker, wait for it, apply."""
        self.plugin._plugin.last_full_refresh = 0
        self.plugin.onHeartbeat()
        thread = self.plugin._plugin._fetch_thread
        if thread is not None:
            thread.join(timeout=10)
        self.plugin.onHeartbeat()

    @property
    def devices(self):
        return Domoticz.DEVICES


class TestDevices(PluginTestCase):
    def test_devices_created(self):
        self.assertEqual(sorted(self.devices), [1, 2, 3, 4, 5, 6, 7])

    def test_icon_pack_loaded_and_applied(self):
        self.assertIn("FullyKiosk", Domoticz.IMAGES)
        image_id = self.plugin._plugin.imageID
        self.assertNotEqual(image_id, 0)
        self.assertTrue(all(d.Image == image_id for d in self.devices.values()))

    def test_poll_updates_devices(self):
        self.poll()
        self.assertEqual(self.devices[1].sValue, "On")
        self.assertEqual(self.devices[3].sValue, "50")
        self.assertEqual(self.devices[2].sValue, "Off")


class TestSwitchUpdates(PluginTestCase):
    def test_unchanged_switches_are_not_updated(self):
        self.poll()
        calls = []
        for unit in (1, 2, 4, 5, 7):
            dev = self.devices[unit]
            original = dev.Update
            dev.Update = (lambda original, unit: lambda **kw: (calls.append(unit), original(**kw)))(original, unit)
        self.poll()
        self.assertEqual(calls, [])

    def test_changed_switch_is_updated(self):
        self.poll()
        STATE["brightness"] = 128
        self.poll()
        self.assertEqual(self.devices[7].sValue, "50")


class TestNonJsonReply(PluginTestCase):
    def test_html_reply_keeps_switches_and_skips_backup(self):
        self.poll()
        self.assertEqual(self.devices[1].sValue, "On")
        STATE["raw"] = True
        STATE["charger_last_update"] = "2020-01-01 00:00:00"
        self.plugin._plugin.last_charger_off_time = 0
        self.poll()
        self.poll()
        self.assertEqual(self.devices[1].sValue, "On", "screen must not be set Off")
        self.assertEqual(STATE["charger"], "Off", "no backup: the tablet answered")
        self.assertEqual(len([m for m in errors() if "no JSON" in m]), 1)


class TestChargerBackup(PluginTestCase):
    parameters = {"Port": "1"}  # nothing listens: tablet unreachable

    def test_backup_after_16_hours_off(self):
        STATE["charger_last_update"] = (
            datetime.datetime.now() - datetime.timedelta(hours=17)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.poll()
        self.assertEqual(STATE["charger"], "On")

    def test_refreshed_last_update_does_not_block_backup(self):
        self.poll()  # first sighting: Off since 5 minutes (LastUpdate)
        self.assertEqual(STATE["charger"], "Off")
        # A smart plug re-reports its state: LastUpdate is fresh again, but
        # the switch has really been Off since 17 hours.
        self.plugin._plugin.last_charger_off_time = time.time() - 17 * 3600
        STATE["charger_last_update"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.poll()
        self.assertEqual(STATE["charger"], "On")


class TestStartupAndLoadUrl(PluginTestCase):
    def test_start_does_not_call_tablet(self):
        self.assertEqual(STATE.get("calls", 0), 0)

    def test_battery_logged_once_after_first_poll(self):
        self.poll()
        self.poll()
        logged = [m for kind, m in Domoticz.LOG if "Current battery level" in m]
        self.assertEqual(logged, ["Current battery level: 50%"])

    def test_load_url_uses_cached_start_url(self):
        self.poll()
        STATE["calls"] = 0
        self.plugin.onCommand(6, "On", 0, None)
        self.assertEqual(STATE["calls"], 1)
        self.assertEqual(STATE["loaded_url"], "http://dashboard")


class TestWrongPassword(PluginTestCase):
    parameters = {"Password": "wrong"}

    def test_error_reply_is_not_treated_as_empty_battery(self):
        self.poll()
        self.assertEqual(STATE["charger"], "Off", "charger must not be switched on")
        self.assertEqual(self.devices[3].sValue, "", "battery must not be set to 0")

    def test_error_reply_is_logged_without_password(self):
        self.poll()
        self.assertTrue(any("Please login" in m for m in errors()))
        for _kind, message in Domoticz.LOG:
            self.assertNotIn("wrong", message)

    def test_command_reports_failure(self):
        self.plugin.onCommand(1, "Off", 0, None)
        self.assertTrue(any("Failed to set screen" in m for m in errors()))


class TestBrightness(PluginTestCase):
    def test_read_converts_0_255_to_percent(self):
        STATE["brightness"] = 128
        self.poll()
        self.assertEqual(self.devices[7].sValue, "50")

    def test_set_converts_percent_to_0_255(self):
        self.plugin.onCommand(7, "Set Level", 100, None)
        self.assertEqual(STATE["set_brightness"], "255")
        self.plugin.onCommand(7, "Set Level", 40, None)
        self.assertEqual(STATE["set_brightness"], "102")
        self.assertEqual(self.devices[7].sValue, "40")

    def test_off_and_on_restore_last_level(self):
        self.plugin.onCommand(7, "Set Level", 60, None)
        self.plugin.onCommand(7, "Off", 0, None)
        self.assertEqual(STATE["set_brightness"], "0")
        self.assertEqual((self.devices[7].nValue, self.devices[7].sValue), (0, "60"))
        self.plugin.onCommand(7, "On", 0, None)
        self.assertEqual(STATE["set_brightness"], "153")
        self.assertEqual((self.devices[7].nValue, self.devices[7].sValue), (2, "60"))

    def test_invalid_brightness_does_not_break_heartbeat(self):
        STATE["brightness"] = "n/a"
        self.poll()
        self.assertEqual(self.devices[3].sValue, "50")


class TestChargeControl(PluginTestCase):
    def test_low_battery_starts_charging(self):
        STATE["battery"] = 20
        self.poll()
        self.assertEqual(STATE["charger"], "On")

    def test_high_battery_stops_charging(self):
        STATE["battery"], STATE["charger"] = 91, "On"
        self.poll()
        self.assertEqual(STATE["charger"], "Off")

    def test_mid_battery_changes_nothing(self):
        STATE["battery"] = 50
        self.poll()
        self.assertEqual(STATE["charger"], "Off")

    def test_missing_battery_level_skips_charge_control(self):
        self.assertIsNone(self.plugin._plugin._battery_level_from_info({}))
        self.assertIsNone(self.plugin._plugin._battery_level_from_info({"batteryLevel": "x"}))
        self.assertEqual(self.plugin._plugin._battery_level_from_info({"batteryLevel": "101"}), 100)


class TestDomoticzAuth(PluginTestCase):
    parameters = {"DomoticzUsername": "user", "DomoticzPassword": "pass"}

    def test_basic_auth_is_sent(self):
        STATE["domoticz_auth"] = "Basic " + base64.b64encode(b"user:pass").decode()
        STATE["battery"] = 20
        self.poll()
        self.assertEqual(STATE["charger"], "On")


class TestDomoticzAuthMissing(PluginTestCase):
    def test_401_is_reported(self):
        STATE["domoticz_auth"] = "Basic xyz"
        STATE["battery"] = 20
        self.poll()
        self.assertTrue(any("HTTP 401" in m for m in errors()))
        self.assertEqual(STATE["charger"], "Off")


class TestShutdown(PluginTestCase):
    def test_on_stop_waits_for_worker_and_is_bounded(self):
        self.plugin._plugin.last_full_refresh = 0
        self.plugin.onHeartbeat()
        start = time.time()
        self.plugin.onStop()
        self.assertLess(time.time() - start, 13)
        self.assertIsNone(self.plugin._plugin._fetch_thread)
        # No new worker after stop
        self.plugin._plugin.last_full_refresh = 0
        self.plugin.onHeartbeat()
        self.assertIsNone(self.plugin._plugin._fetch_thread)


class TestNewLayoutIgnoresModeFields(PluginTestCase):
    # Saved with the new layout, charger switch ID cleared; Mode2 still holds the old idx.
    parameters = {"ChargerSwitchID": "", "Mode2": "5", "Mode6": "true"}

    def test_empty_field_does_not_fall_back(self):
        self.assertEqual(self.plugin._plugin.charger_device_idx, 0)
        self.assertFalse(self.plugin._plugin.debug)


class TestLegacyParameters(unittest.TestCase):
    def test_mode_fields_still_work(self):
        reset_state()
        plugin = load_plugin({
            "Version": "test", "Address": "127.0.0.1", "Port": str(FULLY.server_address[1]),
            "Password": "secret", "Mode1": "30", "Mode2": "5", "Mode3": "127.0.0.1",
            "Mode4": str(DOMOTICZ_API.server_address[1]), "Mode6": "true",
        })
        plugin.onStart()
        try:
            self.assertEqual(plugin._plugin.full_refresh_interval, 30)
            self.assertEqual(plugin._plugin.charger_device_idx, 5)
            self.assertTrue(plugin._plugin.debug)
        finally:
            plugin.onStop()


if __name__ == "__main__":
    unittest.main()
