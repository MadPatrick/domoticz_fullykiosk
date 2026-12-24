"""
<plugin key="FullyKiosk" name="Fully Kiosk plugin" author="MadPatrick" version="1.3.1" wikilink="https://www.fully-kiosk.com/" externallink="https://github.com/MadPatrick/domoticz_fullykiosk">
    <description>
        <h2>Fully Kiosk Browser</h2>
        <p><strong>Version:</strong> 1.3.1</p>
        <p>Controls and monitors a tablet running Fully Kiosk Browser through its Remote Admin API.</p>
        <h3>Features</h3>
        <ul>
            <li>Screen, screensaver, motion sensor and brightness controls.</li>
            <li>Battery level and charging status.</li>
            <li>Loads the configured start URL from Domoticz.</li>
            <li>Optional charger control through an external Domoticz switch, including battery thresholds and a safety backup.</li>
        </ul>
        <h3>Configuration</h3>
        <p>Enter the tablet connection details. Leave the charger switch ID empty to disable charge control.</p>
    </description>
    <params>
        <param field="Address" label="Tablet IP" width="200px" required="true" default="192.168.1.200">
            <description>
                <h4 style="margin:4px 0 6px 0;">Tablet connection</h4>
            </description>
        </param>
        <param field="Port" label="Port" type="number" min="1" max="65535" step="1" width="100px" required="true" default="2323"/>
        <param field="Password" label="Remote Admin password" width="150px" password="true"/>
        <param field="UseHTTPS" type="boolean" label="Use HTTPS" default="">
            <description>
                <br/>Connects to the tablet's own Remote Admin HTTPS listener (enable "Remote Administration via HTTPS" in Fully Kiosk). Uses the tablet's self-signed certificate, so certificate verification is skipped for this connection.
            </description>
        </param>
        <param field="RefreshInterval" type="number" label="Refresh interval (sec)" min="1" max="86400" step="1" width="100px" default="">
            <description>
                <h4 style="margin:14px 0 6px 0; border-top:1px solid #ccc; padding-top:8px;">Polling</h4>
            </description>
        </param>
        <param field="ChargerSwitchID" type="number" label="Charger switch ID" min="0" step="1" width="100px" required="false" default="">
            <description>
                <h4 style="margin:14px 0 6px 0; border-top:1px solid #ccc; padding-top:8px;">Charge control</h4>
                <br/>Leave empty or use 0 to disable charge control.
            </description>
        </param>
        <param field="DomoticzHost" label="Domoticz host" width="150px" required="false" default=""/>
        <param field="DomoticzPort" type="number" label="Domoticz port" min="1" max="65535" step="1" width="100px" required="false" default=""/>
        <param field="DomoticzUsername" label="Domoticz username" width="150px" required="false" default="">
            <description>
                <br/>Optional. Leave empty when the Domoticz host is in "Trusted Networks". Otherwise enter a Domoticz user and enable "Allow Basic-Auth authentication over plain HTTP" in the Domoticz settings.
            </description>
        </param>
        <param field="DomoticzPassword" label="Domoticz password" width="150px" required="false" default="" password="true"/>
        <param field="EnableDebug" type="boolean" label="Debug logging" default="">
            <description>
                <h4 style="margin:14px 0 6px 0; border-top:1px solid #ccc; padding-top:8px;">Logging</h4>
            </description>
        </param>
    </params>
</plugin>
"""

import Domoticz
import datetime
import random
import requests
import time
import threading
import queue

import urllib3

# ---------------------------
# Unit constants
# ---------------------------
UNIT_SCREEN = 1
UNIT_SCREENSAVER = 2
UNIT_BATTERY = 3
UNIT_CHARGING = 4
UNIT_MOTION = 5
UNIT_LOADURL = 6
UNIT_BRIGHTNESS = 7

CHARGE_BACKUP_DELAY_SECONDS = 16 * 60 * 60

# (connect, read) timeouts in seconds for the tablet and the Domoticz API.
HTTP_TIMEOUT = (3, 5)
# One fetch cycle can still be in one request when onStop runs; the worker
# checks the stop event before every following request.
WORKER_STOP_TIMEOUT = sum(HTTP_TIMEOUT) + 2

# Settings of the Extended Settings layout. While none of them has a value,
# the hardware was not saved with this layout yet and the former Mode1-Mode6
# fields are still used.
NEW_LAYOUT_FIELDS = (
    "UseHTTPS", "RefreshInterval", "ChargerSwitchID", "DomoticzHost",
    "DomoticzPort", "DomoticzUsername", "EnableDebug",
)

# Switch devices, updated only when their value changes: every Update() of a
# switch fires the event system and adds a switch-log entry.
SWITCH_UNITS = (UNIT_SCREEN, UNIT_SCREENSAVER, UNIT_CHARGING, UNIT_MOTION, UNIT_BRIGHTNESS)


def _percent_to_fully_brightness(percent):
    """Domoticz dimmer 0-100 -> Fully Kiosk / Android brightness 0-255."""
    percent = max(0, min(100, int(percent)))
    return int(round(percent * 255 / 100))


def _fully_brightness_to_percent(value):
    """Fully Kiosk / Android brightness 0-255 -> Domoticz dimmer 0-100."""
    value = max(0, min(255, int(float(value))))
    return int(round(value * 100 / 255))

class BasePlugin:
    def __init__(self):
        self.base_url = ""
        self.port = 2323
        self.password = ""
        self.debug = False
        self.heartbeat_interval = 10
        self.last_full_refresh = 0
        self.full_refresh_interval = 300
        self.connection_error_delay = 60
        self.first_failure_time = None
        self.connection_error_logged = False
        self.last_error_type = None
        self.domoticz_api_host = "127.0.0.1"
        self.domoticz_api_port = "8080"
        self.domoticz_api_auth = None
        self.charger_device_idx = 0
        self.charger_state = None
        self.last_charger_off_time = None
        self.charge_stop_target = random.randint(80, 90)
        self.charge_start_target = random.randint(25, 30)
        self.previous_charge_status = ""
        self.charger_api_error_logged = False
        self.api_error_logged = None
        self.imageID = 0
        self.start_url = ""          # from the last getDeviceInfo, for Load Start URL
        self.last_brightness = 100   # last non-zero dimmer level, for Brightness On
        self.startup_battery_logged = False
        self.raw_reply_logged = False

        # Reuse TCP connections instead of opening a new one per request.
        # requests.Session is not guaranteed thread-safe and api_call() also
        # updates the connection-error bookkeeping, while it is called from
        # both the heartbeat worker and onCommand, so every tablet call goes
        # through _http_lock. The Domoticz API has its own Session and lock,
        # so a command never waits for the charge control's Domoticz calls.
        self.http = requests.Session()
        self._http_lock = threading.RLock()
        self.domoticz_http = requests.Session()
        self._domoticz_lock = threading.Lock()
        # True when the last tablet reply was a Fully "status: Error" (wrong
        # password, Remote Admin off): the tablet is reachable, so the
        # charger backup for an unreachable tablet must not run.
        self.last_reply_rejected = False
        self.legacy_layout = False

        self.use_https = False
        self.api_base_url = ""

        # The heartbeat fetch (tablet status + charge control) runs on a
        # background thread so a slow/unreachable tablet never blocks
        # Domoticz's single callback thread. The worker only calls api_call()/
        # domoticz_api_call()/handle_charge_control() (none of which touch
        # Devices[...] - charge control talks to Domoticz's own HTTP API, not
        # this plugin's Devices dict); Devices[...] updates happen in
        # _processHeartbeatResult(), on the main thread, from onHeartbeat.
        self._fetch_lock = threading.Lock()
        self._fetch_in_progress = False
        self._fetch_thread = None
        self._result_queue = queue.Queue()
        # Set by onStop() so no new worker starts and a running one stops
        # calling Domoticz.* once the plugin is being unloaded.
        self._stop_event = threading.Event()

    def _load_device_icon(self):
        # The zip file on disk keeps its historical short name, but the icon's
        # Base (in icons.txt, used as the Images dict key) must start with
        # this plugin's key ("FullyKiosk") - Domoticz only loads a plugin's
        # pre-existing custom icons into Images at startup when
        # Base LIKE '<PluginKey>%'. A Base that doesn't satisfy that (the
        # short "Fully" used before) means Images never contains it on
        # restart, so it gets silently recreated (and re-logged as "created")
        # every single time instead of being found.
        _ZIP_FILE = "Fully"
        _IMAGE = "FullyKiosk"
        existing_image = next(
            (image for name, image in Images.items()
             if str(name).casefold() == _IMAGE.casefold()),
            None,
        )
        if existing_image is not None:
            self.imageID = existing_image.ID
            Domoticz.Log(f"Icons found in database (ImageID={self.imageID}).")
            return

        try:
            Domoticz.Image(f"{_ZIP_FILE}.zip").Create()
        except Exception as e:
            Domoticz.Error(f"Unable to load icon pack '{_ZIP_FILE}.zip': {e}")
            return
        created_image = next(
            (image for name, image in Images.items()
             if str(name).casefold() == _IMAGE.casefold()),
            None,
        )
        if created_image is not None:
            self.imageID = created_image.ID
            Domoticz.Log("Icons created and loaded.")
        else:
            Domoticz.Error(f"Unable to load icon pack '{_ZIP_FILE}.zip'")

    def _update_switch(self, unit, nvalue, svalue):
        """Update a device if it exists; a switch only when its value changes."""
        if unit not in Devices:
            return
        device = Devices[unit]
        if unit in SWITCH_UNITS and device.nValue == nvalue and device.sValue == svalue:
            return
        device.Update(nValue=nvalue, sValue=svalue)

    def _apply_device_icon(self):
        if not self.imageID:
            return
        for device in Devices.values():
            if device.Image != self.imageID:
                device.Update(nValue=device.nValue, sValue=device.sValue, Image=self.imageID)

    # ---------------------------
    # Logging
    # ---------------------------
    def log(self, message):
        if self.debug:
            Domoticz.Log(f"DEBUG: {message}")

    def _read_migrated_parameter(self, field, legacy_field, default=""):
        """Read a named setting, falling back to its former Mode field.

        The fallback is only used while the hardware has not been saved with
        the new field names yet (self.legacy_layout). After that an empty field
        means empty: otherwise clearing e.g. the charger switch ID would pick
        up the old Mode2 value and keep charge control on.
        """
        raw = Parameters.get(field, "")
        if self.legacy_layout and legacy_field and (raw is None or str(raw).strip() == ""):
            raw = Parameters.get(legacy_field, "")
        if raw is None or str(raw).strip() == "":
            return default
        return raw

    def _read_migrated_int_parameter(
        self, field, legacy_field, default, minimum=None, maximum=None
    ):
        raw = self._read_migrated_parameter(field, legacy_field, default)
        try:
            value = int(raw)
            if minimum is not None and value < minimum:
                raise ValueError
            if maximum is not None and value > maximum:
                raise ValueError
            return value
        except (TypeError, ValueError):
            Domoticz.Error(
                f"Invalid {field} value '{raw}'. Using default {default}."
            )
            return default

    def _read_migrated_boolean_parameter(self, field, legacy_field, default=False):
        raw = self._read_migrated_parameter(
            field, legacy_field, "true" if default else "false"
        )
        return str(raw).strip().lower() in ("true", "1", "yes", "on")

    # ---------------------------
    # Plugin start
    # ---------------------------
    def onStart(self):
        self._stop_event.clear()
        Domoticz.Log(f"Starting Plugin version {Parameters['Version']}")
        self.legacy_layout = not any(
            str(Parameters.get(field, "") or "").strip() for field in NEW_LAYOUT_FIELDS
        )
        if self.legacy_layout:
            Domoticz.Log("Using the former Mode settings; open and save the hardware once to switch to the new settings.")

        self._load_device_icon()

        # Parameters
        self.base_url = Parameters["Address"]
        self.port = self._read_migrated_int_parameter("Port", None, 2323, 1, 65535)
        self.password = Parameters.get("Password", "")
        self.use_https = self._read_migrated_boolean_parameter(
            "UseHTTPS", "Mode5"
        )
        if self.use_https:
            # Tablet's own self-signed HTTPS listener - no CA to verify against.
            # Each plugin has its own interpreter, so this doesn't affect others.
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        scheme = "https" if self.use_https else "http"
        self.api_base_url = f"{scheme}://{self.base_url}:{self.port}"
        self.debug = self._read_migrated_boolean_parameter(
            "EnableDebug", "Mode6"
        )
        self.domoticz_api_host = str(
            self._read_migrated_parameter(
                "DomoticzHost", "Mode3", "127.0.0.1"
            )
        ).strip()
        self.domoticz_api_port = str(
            self._read_migrated_int_parameter(
                "DomoticzPort", "Mode4", 8080, 1, 65535
            )
        )
        domoticz_user = str(Parameters.get("DomoticzUsername", "") or "").strip()
        domoticz_pass = str(Parameters.get("DomoticzPassword", "") or "")
        self.domoticz_api_auth = (domoticz_user, domoticz_pass) if domoticz_user else None
        self.charger_device_idx = self._read_migrated_int_parameter(
            "ChargerSwitchID", "Mode2", 0, 0
        )

        # Refresh interval
        self.full_refresh_interval = self._read_migrated_int_parameter(
            "RefreshInterval", "Mode1", 60, 1, 86400
        )
        Domoticz.Log(f"Polling interval set to {self.full_refresh_interval} seconds")

        if self.charger_device_idx > 0:
            Domoticz.Log(
                f"Charge control enabled for switch ID {self.charger_device_idx} "
                f"(start {self.charge_start_target}%, stop {self.charge_stop_target}%, "
                f"Domoticz API {self.domoticz_api_host}:{self.domoticz_api_port}"
                f"{', basic auth' if self.domoticz_api_auth else ''})"
            )
        else:
            Domoticz.Log("Charge control disabled: configure Charger switch ID")

        # Short heartbeat
        Domoticz.Heartbeat(self.heartbeat_interval)

        # Create devices
        created_devices = []

        if UNIT_SCREEN not in Devices:
            Domoticz.Device(Name="Screen", Unit=UNIT_SCREEN, TypeName="Switch", Used=1, Image=self.imageID).Create()
            created_devices.append("Screen")
        if UNIT_SCREENSAVER not in Devices:
            Domoticz.Device(Name="Screensaver", Unit=UNIT_SCREENSAVER, TypeName="Switch", Used=1, Image=self.imageID).Create()
            created_devices.append("Screensaver")
        if UNIT_BATTERY not in Devices:
            Domoticz.Device(Name="Battery", Unit=UNIT_BATTERY, Type=243, Subtype=6, Used=1, Image=self.imageID).Create()
            created_devices.append("Battery")
        if UNIT_CHARGING not in Devices:
            Domoticz.Device(Name="Charging", Unit=UNIT_CHARGING, TypeName="Switch", Used=1, Image=self.imageID).Create()
            created_devices.append("Charging")
        if UNIT_MOTION not in Devices:
            Domoticz.Device(Name="Motion Sensor", Unit=UNIT_MOTION, TypeName="Switch", Used=1, Image=self.imageID).Create()
            created_devices.append("Motion Sensor")
        if UNIT_LOADURL not in Devices:
            Domoticz.Device(Name="Load Start URL", Unit=UNIT_LOADURL, Type=244, Switchtype=9, Subtype=73, Used=1, Image=self.imageID).Create()
            created_devices.append("Load Start URL")
        if UNIT_BRIGHTNESS not in Devices:
            Domoticz.Device(Name="Brightness", Unit=UNIT_BRIGHTNESS, TypeName="Dimmer", Used=1, Image=self.imageID).Create()
            created_devices.append("Brightness")

        self._apply_device_icon()

        if created_devices:
            Domoticz.Log(f"Devices created: {', '.join(created_devices)}")

    # ---------------------------
    # API Call
    # ---------------------------
    def api_call(self, cmd, extra_params=None):
        """Call the Fully Kiosk Remote Admin API.

        Returns the parsed JSON (or {"raw": text} for a non-JSON 2xx body) on
        success and None on any failure: no connection, an HTTP error, or a
        JSON reply with status "Error" (Fully answers a wrong password or a
        rejected command with HTTP 200 plus {"status": "Error", ...})."""
        params = {"cmd": cmd, "password": self.password}
        if extra_params:
            params.update(extra_params)
        url = self.api_base_url
        safe_params = dict(params)
        if safe_params.get("password"):
            safe_params["password"] = "********"
        self.log(f"API call: {url} params={safe_params}")

        with self._http_lock:
            self.last_reply_rejected = False
            try:
                r = self.http.get(url, params=params, timeout=HTTP_TIMEOUT, verify=not self.use_https)
                r.raise_for_status()
            except Exception as e:
                self._handle_connection_failure(e)
                return None

            # The tablet answered: the connection itself is fine.
            if self.connection_error_logged:
                Domoticz.Log("Connection restored")
            self.first_failure_time = None
            self.connection_error_logged = False
            self.last_error_type = None

            try:
                data = r.json()
            except Exception:
                # HTTP succeeded (2xx) but the body wasn't JSON. That is still a
                # successful round-trip, so callers must not see None here.
                self.log(f"API returned non-JSON: {r.text}")
                self.api_error_logged = None
                return {"raw": r.text}

            self.log(f"API response: {data}")
            if isinstance(data, dict) and str(data.get("status", "")).lower() == "error":
                reason = str(data.get("statustext") or "unknown error")
                self.last_reply_rejected = True
                if self.api_error_logged != reason:
                    Domoticz.Error(f"Fully Kiosk rejected '{cmd}': {reason}")
                    self.api_error_logged = reason
                return None
            self.api_error_logged = None
            return data

    def _handle_connection_failure(self, e):
        """Classify a failed tablet request and log it once it has persisted
        for connection_error_delay seconds. Never logs str(e): for requests
        errors that contains the full URL, including password=..."""
        if isinstance(e, requests.exceptions.HTTPError):
            response = getattr(e, "response", None)
            code = response.status_code if response is not None else "unknown"
            short = f"HTTP {code}"
        else:
            msg = str(e)
            if "No route to host" in msg:
                short = "No route to host"
            elif "Connection refused" in msg:
                short = "Connection refused"
            elif "timed out" in msg.lower():
                short = "Connection timed out"
            else:
                short = "Connection failed"

        now = time.time()
        if self.first_failure_time is None:
            self.first_failure_time = now
            self.log(f"{short} (waiting {self.connection_error_delay}s before error)")

        # Log only after connection_error_delay seconds of continuous failures,
        # and again if the error type changes while it is still failing.
        if now - self.first_failure_time >= self.connection_error_delay:
            if (not self.connection_error_logged) or (self.last_error_type != short):
                Domoticz.Error(f"{short} (Connection failed to Tablet)")
            self.connection_error_logged = True
            self.last_error_type = short

    @staticmethod
    def _battery_level_from_info(info):
        """Return the battery level 0-100 from getDeviceInfo, or None if it is
        missing or not numeric. Never defaults to 0: a missing value must not
        look like an empty battery to the charge control."""
        raw = info.get("batteryLevel") if isinstance(info, dict) else None
        if raw is None:
            return None
        try:
            return max(0, min(100, int(float(raw))))
        except (TypeError, ValueError):
            return None

    # ---------------------------
    # Domoticz charger switch
    # ---------------------------
    def domoticz_api_call(self, params):
        url = f"http://{self.domoticz_api_host}:{self.domoticz_api_port}/json.htm"
        try:
            self.log(f"Domoticz API call: {url} params={params}")
            if self._stop_event.is_set():
                return None
            with self._domoticz_lock:
                r = self.domoticz_http.get(url, params=params, timeout=HTTP_TIMEOUT, auth=self.domoticz_api_auth)
            r.raise_for_status()
            data = r.json()
            self.charger_api_error_logged = False
            return data
        except requests.exceptions.HTTPError as e:
            response = getattr(e, "response", None)
            status_code = response.status_code if response is not None else "unknown"
            if not self.charger_api_error_logged:
                hint = (
                    " Check the Domoticz username/password and that Basic-Auth over HTTP is allowed."
                    if status_code in (401, 403) else ""
                )
                Domoticz.Error(
                    f"Domoticz API error for charger switch ID {self.charger_device_idx}: "
                    f"HTTP {status_code} at {url}. Check Domoticz API Host/Port and API access.{hint}"
                )
            self.charger_api_error_logged = True
            return None
        except Exception as e:
            if not self.charger_api_error_logged:
                Domoticz.Error(f"Domoticz API error for charger switch ID {self.charger_device_idx}: {e}")
            self.charger_api_error_logged = True
            return None

    def get_charger_device_info(self):
        if self.charger_device_idx <= 0:
            return None

        data = self.domoticz_api_call({
            "type": "command",
            "param": "getdevices",
            "rid": str(self.charger_device_idx)
        })
        if not data:
            return None

        result = data.get("result") or []
        if not result:
            self.log(f"No Domoticz device found for charger switch ID {self.charger_device_idx}")
            return None
        return result[0]

    def parse_domoticz_datetime(self, value):
        if not value:
            return None

        value = str(value).strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
            try:
                return datetime.datetime.strptime(value, fmt)
            except Exception:
                pass
        return None

    def charger_state_from_info(self, info):
        if not info:
            return None

        state = str(info.get("Status") or info.get("Data") or "").strip().lower()
        if state == "on":
            return "On"
        if state == "off":
            return "Off"

        nvalue = str(info.get("nValue", "")).strip()
        if nvalue == "1":
            return "On"
        if nvalue == "0":
            return "Off"

        return None

    def read_charger_switch(self):
        info = self.get_charger_device_info()
        state = self.charger_state_from_info(info)

        if state:
            if state == "Off":
                # Remember when the switch went Off, once. LastUpdate is only
                # used as the starting point when the plugin first sees the
                # switch Off: smart plugs often re-report their state, which
                # refreshes LastUpdate and would keep the backup from firing.
                if self.charger_state != "Off" or self.last_charger_off_time is None:
                    last_update = self.parse_domoticz_datetime(info.get("LastUpdate")) if info else None
                    if self.charger_state is None and last_update:
                        self.last_charger_off_time = last_update.timestamp()
                    else:
                        self.last_charger_off_time = time.time()
            else:
                self.last_charger_off_time = None
            self.charger_state = state

        return state, info

    def charger_off_age_seconds(self, info):
        if self.last_charger_off_time is not None:
            return max(0, time.time() - self.last_charger_off_time)

        return None

    def set_charger_switch(self, command, reason=None, log_action=True):
        if self.charger_device_idx <= 0:
            return False

        data = self.domoticz_api_call({
            "type": "command",
            "param": "switchlight",
            "idx": str(self.charger_device_idx),
            "switchcmd": command
        })
        if not data:
            return False

        status = str(data.get("status", "OK")).upper()
        if status != "OK":
            Domoticz.Error(f"Unable to switch charger ID {self.charger_device_idx} to {command}: {data}")
            return False

        self.charger_state = command
        if command == "Off":
            self.last_charger_off_time = time.time()
        else:
            self.last_charger_off_time = None

        if log_action and reason:
            Domoticz.Log(f"{reason}: Switch ID {self.charger_device_idx} -> {command}")
        return True

    def start_charging(self, battery_level, reason):
        if not self.set_charger_switch("On", log_action=False):
            return False

        self.charge_stop_target = random.randint(80, 90)
        self.charge_start_target = random.randint(25, 30)
        Domoticz.Log(
            f"Charging started at {battery_level}% ({reason}); "
            f"charger switch ID {self.charger_device_idx} -> On; "
            f"stop target {self.charge_stop_target}%."
        )
        self.previous_charge_status = "Charging"
        return True

    def stop_charging(self, battery_level, reason):
        next_start_target = random.randint(25, 30)
        if not self.set_charger_switch("Off", log_action=False):
            return False

        self.charge_start_target = next_start_target
        Domoticz.Log(
            f"Charging stopped at {battery_level}% ({reason}); "
            f"charger switch ID {self.charger_device_idx} -> Off; "
            f"next start at {self.charge_start_target}%."
        )
        self.previous_charge_status = "Discharging"
        return True

    def log_charge_status(self, battery_level, charger_state):
        current_status = "Charging" if charger_state == "On" else "Discharging"
        if current_status == "Charging":
            status_string = (
                f"Battery {battery_level}%; charging "
                f"(stop target {self.charge_stop_target}%)"
            )
        else:
            status_string = (
                f"Battery {battery_level}%; discharging "
                f"(starts charging at {self.charge_start_target}%)"
            )

        if current_status != self.previous_charge_status:
            Domoticz.Log(status_string)
            self.previous_charge_status = current_status

    def handle_charge_control(self, battery_level):
        if self.charger_device_idx <= 0:
            return

        charger_state, _ = self.read_charger_switch()
        if charger_state is None:
            charger_state = self.charger_state

        if charger_state not in ("On", "Off"):
            self.log("Charge control skipped: charger switch state is unknown")
            return

        # The start target is always 25-30% and the stop target 80-90%, so
        # these two thresholds also cover the old "hard" 15%/95% limits.
        if battery_level <= self.charge_start_target and charger_state == "Off":
            if self.start_charging(battery_level, f"start threshold {self.charge_start_target}% reached"):
                charger_state = "On"

        if charger_state == "On" and battery_level >= self.charge_stop_target:
            if self.stop_charging(battery_level, f"stop target {self.charge_stop_target}% reached"):
                return

        self.log_charge_status(battery_level, charger_state)

    def handle_charger_backup(self):
        if self.charger_device_idx <= 0:
            return

        charger_state, info = self.read_charger_switch()
        if charger_state == "On":
            self.log("Tablet unreachable; charger switch is already On")
            return

        if charger_state != "Off":
            self.log("Tablet unreachable; charger backup skipped because switch state is unknown")
            return

        off_age = self.charger_off_age_seconds(info)
        if off_age is None:
            self.log("Tablet unreachable; charger backup skipped because off age is unknown")
            return

        if off_age >= CHARGE_BACKUP_DELAY_SECONDS:
            Domoticz.Log(
                f"Tablet unreachable and charger switch ID {self.charger_device_idx} "
                f"has been Off for {off_age / 3600:.1f} hours; backup switches it On"
            )
            self.set_charger_switch("On", "Backup charging")
        else:
            self.log(
                f"Tablet unreachable; charger switch ID {self.charger_device_idx} "
                f"has been Off for {off_age / 3600:.1f} hours"
            )

    # ---------------------------
    # Commands
    # ---------------------------
    def onCommand(self, Unit, Command, Level, Color):
        if self._stop_event.is_set():
            return
        try:
            if Unit == UNIT_SCREEN:
                cmd = "screenOn" if Command == "On" else "screenOff"
                result = self.api_call(cmd)
                self.log(f"Screen command sent: {cmd}")
                if result is not None:
                    if UNIT_SCREEN in Devices:
                        Devices[UNIT_SCREEN].Update(nValue=1 if Command == "On" else 0, sValue=Command)
                else:
                    Domoticz.Error("Failed to set screen state on Fully Kiosk device")
            elif Unit == UNIT_SCREENSAVER:
                cmd = "startScreensaver" if Command == "On" else "stopScreensaver"
                result = self.api_call(cmd)
                self.log(f"Screensaver command sent: {cmd}")
                if result is not None:
                    if UNIT_SCREENSAVER in Devices:
                        Devices[UNIT_SCREENSAVER].Update(nValue=1 if Command == "On" else 0, sValue=Command)
                else:
                    Domoticz.Error("Failed to set screensaver state on Fully Kiosk device")
            elif Unit == UNIT_MOTION:
                enabled = Command == "On"
                result = self.api_call("setConfig", {"key":"motionDetectionEnabled","value":"true" if enabled else "false"})
                self.log(f"Motion sensor command sent: {enabled}")
                if result is not None:
                    if UNIT_MOTION in Devices:
                        Devices[UNIT_MOTION].Update(nValue=1 if enabled else 0, sValue=Command)
                else:
                    Domoticz.Error("Failed to set motion sensor state on Fully Kiosk device")
            elif Unit == UNIT_LOADURL:
                # Use the start URL from the last poll; only ask the tablet
                # when no poll has delivered one yet.
                start_url = self.start_url
                if not start_url:
                    info = self.api_call("getDeviceInfo", {"type":"json"})
                    start_url = info.get("startUrl", "") if info else ""
                if not start_url:
                    Domoticz.Error("Load Start URL failed: no start URL received from Fully Kiosk")
                elif self.api_call("loadUrl", {"url": start_url}) is not None:
                    Domoticz.Log(f"Load Start URL command sent: {start_url}")
                else:
                    Domoticz.Error("Load Start URL failed on Fully Kiosk device")
            elif Unit == UNIT_BRIGHTNESS and Command in ("Set Level", "On", "Off"):
                if Command == "On":
                    level = self.last_brightness
                elif Command == "Off":
                    level = 0
                else:
                    level = max(0, min(100, int(Level)))
                value = _percent_to_fully_brightness(level)
                result = self.api_call("setScreenBrightness", {"value": str(value)})
                if result is not None:
                    if level > 0:
                        self.last_brightness = level
                    if UNIT_BRIGHTNESS in Devices:
                        # Off keeps the last level in sValue, like a Domoticz dimmer.
                        Devices[UNIT_BRIGHTNESS].Update(
                            nValue=2 if level > 0 else 0,
                            sValue=str(level if level > 0 else self.last_brightness),
                        )
                else:
                    Domoticz.Error("Failed to set brightness on Fully Kiosk device")
                self.log(f"Set brightness to: {level}% ({value}/255)")
        except Exception as e:
            Domoticz.Error(f"Error handling command: {e}")

    # ---------------------------
    # Heartbeat
    # ---------------------------
    def onHeartbeat(self):
        if self._stop_event.is_set():
            return

        # Process any fetch cycle(s) the background worker finished since the
        # last tick - main/callback thread, safe here to touch Devices[...].
        while True:
            try:
                bundle = self._result_queue.get_nowait()
            except queue.Empty:
                break
            self._processHeartbeatResult(bundle)

        now = time.time()
        if now - self.last_full_refresh < self.full_refresh_interval:
            return
        self.last_full_refresh = now

        self._triggerHeartbeatFetch()

    def _triggerHeartbeatFetch(self):
        """Starts the background worker for one refresh cycle. Runs on the
        main thread; only starts a thread and returns immediately."""
        with self._fetch_lock:
            if self._stop_event.is_set():
                return
            if self._fetch_in_progress:
                self.log("Fetch already in progress, skipping this heartbeat trigger.")
                return
            self._fetch_in_progress = True

        self._fetch_thread = threading.Thread(
            target=self._fetchHeartbeatWorker, name="FullyKiosk-Fetch", daemon=True
        )
        self._fetch_thread.start()

    def _fetchHeartbeatWorker(self):
        """Runs on a background thread. Does the Fully Kiosk query and (if
        needed) the charge-control logic - handle_charge_control()/
        handle_charger_backup() only talk to Domoticz's own HTTP API, never
        to this plugin's Devices[...] dict, so they're safe to run here.
        Devices[...] updates happen in _processHeartbeatResult(), on the main
        thread, afterwards."""
        bundle = {}
        try:
            info = self.api_call("getDeviceInfo", {"type":"json"})
            if isinstance(info, dict) and "raw" in info:
                # HTTP 2xx but no JSON (e.g. an HTML page): no device info.
                bundle["raw_reply"] = True
                info = None
            bundle["info"] = info
            if self._stop_event.is_set():
                return
            if not info:
                if not self.last_reply_rejected and "raw_reply" not in bundle:
                    self.handle_charger_backup()
            else:
                battery_level = self._battery_level_from_info(info)
                if battery_level is None:
                    bundle["battery_error"] = info.get("batteryLevel")
                bundle["battery_level"] = battery_level
                if battery_level is not None:
                    self.handle_charge_control(battery_level)
        except Exception as e:
            bundle["error"] = str(e)
        finally:
            self._result_queue.put(bundle)
            with self._fetch_lock:
                self._fetch_in_progress = False

    def _processHeartbeatResult(self, bundle):
        """Devices[...]-touching part of one refresh cycle, given the raw data
        already fetched by _fetchHeartbeatWorker(). Safe to call from the main
        thread only."""
        if "error" in bundle:
            Domoticz.Error(f"Heartbeat error: {bundle['error']}")
            return

        info = bundle.get("info")
        if not info:
            if bundle.get("raw_reply"):
                if not self.raw_reply_logged:
                    Domoticz.Error("Fully Kiosk sent no JSON device info; check the Remote Admin settings and Fully version.")
                    self.raw_reply_logged = True
            else:
                self.log("No data from Fully Kiosk received.")
            return
        self.raw_reply_logged = False

        if "battery_error" in bundle:
            Domoticz.Error(f"Invalid battery level received from Fully Kiosk: {bundle['battery_error']}")
        battery_level = bundle.get("battery_level")

        # Screen
        if UNIT_SCREEN in Devices:
            screen_on = info.get("screenOn", False)
            self._update_switch(UNIT_SCREEN, 1 if screen_on else 0, "On" if screen_on else "Off")
            self.log(f"Screen: {screen_on}")

        # Screensaver
        if UNIT_SCREENSAVER in Devices:
            screensaver_on = info.get("isInScreensaver", False)
            self._update_switch(UNIT_SCREENSAVER, 1 if screensaver_on else 0, "On" if screensaver_on else "Off")
            self.log(f"Screensaver: {screensaver_on}")

        self.start_url = info.get("startUrl", "") or self.start_url

        if not self.startup_battery_logged and battery_level is not None:
            Domoticz.Log(f"Current battery level: {battery_level}%")
            self.startup_battery_logged = True

        # Battery
        if UNIT_BATTERY in Devices and battery_level is not None:
            Devices[UNIT_BATTERY].Update(nValue=battery_level, sValue=str(battery_level))
            self.log(f"Battery: {battery_level}%")

        # Charging
        if UNIT_CHARGING in Devices:
            charging = info.get("isPlugged", False)
            self._update_switch(UNIT_CHARGING, 1 if charging else 0, "On" if charging else "Off")
            self.log(f"Charging: {charging}")

        # Motion
        if UNIT_MOTION in Devices:
            motion_on = info.get("motionDetectionEnabled", info.get("motionDetectorStarted", False))
            self._update_switch(UNIT_MOTION, 1 if motion_on else 0, "On" if motion_on else "Off")
            self.log(f"Motion: {motion_on}")

        # Brightness (Fully reports 0-255, the Domoticz dimmer is 0-100)
        if UNIT_BRIGHTNESS in Devices and info.get("screenBrightness") is not None:
            try:
                brightness = _fully_brightness_to_percent(info.get("screenBrightness"))
            except (TypeError, ValueError):
                self.log(f"Invalid screenBrightness: {info.get('screenBrightness')}")
            else:
                if brightness > 0:
                    self.last_brightness = brightness
                self._update_switch(
                    UNIT_BRIGHTNESS,
                    2 if brightness > 0 else 0,
                    str(brightness if brightness > 0 else self.last_brightness),
                )
                self.log(f"Brightness: {brightness}%")

    def onStop(self):
        # Stop new workers first, then give a running one a bounded chance to
        # finish, so it does not call Domoticz.* after the plugin is unloaded.
        self._stop_event.set()
        thread = self._fetch_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=WORKER_STOP_TIMEOUT)
            if thread.is_alive():
                Domoticz.Error("Fetch worker did not stop within the shutdown timeout.")
        self._fetch_thread = None
        # Never wait without a limit for a worker still stuck in a request.
        for lock, session in ((self._http_lock, self.http), (self._domoticz_lock, self.domoticz_http)):
            if lock.acquire(timeout=2):
                try:
                    session.close()
                except Exception:
                    pass
                finally:
                    lock.release()
        Domoticz.Log("Plugin stopped")


# ---------------------------
# Globale plugin instantie
# ---------------------------
_plugin = BasePlugin()

def onStart():
    _plugin.onStart()

def onStop():
    _plugin.onStop()

def onHeartbeat():
    _plugin.onHeartbeat()

def onCommand(Unit, Command, Level, Color):
    _plugin.onCommand(Unit, Command, Level, Color)
