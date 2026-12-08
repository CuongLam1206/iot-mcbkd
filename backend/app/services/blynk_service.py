import json
import math
import os
import threading
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.core.logger_config import logger


class BlynkError(RuntimeError):
    """Raised when Blynk cannot serve or accept a datastream operation."""


class BlynkService:
    """Small server-side client for Blynk's External HTTP API."""

    LED_IDS = ("LED1", "LED2", "LED3", "LED4")
    SENSOR_FIELDS = ("temperature", "humidity", "light")

    def __init__(self, environ=None):
        env = environ if environ is not None else os.environ
        self.server = env.get("BLYNK_SERVER", "https://blynk.cloud").rstrip("/")
        self.token = env.get("BLYNK_AUTH_TOKEN", "").strip()
        self.timeout = float(env.get("BLYNK_TIMEOUT_SECONDS", "5"))
        self.sensor_pins = {
            field: env.get(f"BLYNK_{field.upper()}_PIN", "").strip()
            for field in self.SENSOR_FIELDS
        }
        self.led_pins = {
            led_id: env.get(f"BLYNK_{led_id}_PIN", "").strip()
            for led_id in self.LED_IDS
        }
        self._validate_server()

    def _validate_server(self):
        from urllib.parse import urlsplit

        parsed = urlsplit(self.server)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("BLYNK_SERVER must be an HTTPS URL without embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("BLYNK_SERVER must not contain a query or fragment")

    @property
    def configured(self):
        return bool(self.token)

    def _request(self, operation, params):
        if not self.token:
            raise BlynkError("Blynk is selected but BLYNK_AUTH_TOKEN is not configured")
        query = urlencode({"token": self.token, **params})
        if operation == 'get':
            query = urlencode({'token': self.token}) + '&' + urlencode({next(iter(params)): ''}).rstrip('=')
        request = Request(f"{self.server}/external/api/{operation}?{query}", method="GET")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8").strip()
                if response.status < 200 or response.status >= 300:
                    raise BlynkError(f"Blynk returned HTTP {response.status}")
                return body
        except HTTPError as exc:
            raise BlynkError(f"Blynk returned HTTP {exc.code}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BlynkError("Could not reach Blynk") from exc

    def get_pin(self, pin):
        body = self._request("get", {pin: ""})
        if not body:
            raise BlynkError(f"Blynk returned an empty value for {pin}")
        # Blynk returns a scalar for single-value datastreams, often as JSON text.
        try:
            value = json.loads(body)
        except json.JSONDecodeError:
            value = body
        if isinstance(value, list):
            if len(value) != 1:
                raise BlynkError(f"Expected a single value from {pin}")
            value = value[0]
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, (str, int, float)):
            raise BlynkError(f"Blynk returned an invalid value for {pin}")
        return value

    def get_sensor_data(self):
        sensor_data = {}
        errors = {}
        for field, pin in self.sensor_pins.items():
            if not pin:
                sensor_data[field] = None
                continue
            try:
                value = float(self.get_pin(pin))
                if not math.isfinite(value):
                    raise BlynkError(f"Blynk returned a non-finite {field} value")
                sensor_data[field] = value
            except (TypeError, ValueError, BlynkError) as exc:
                sensor_data[field] = None
                errors[field] = str(exc) if isinstance(exc, BlynkError) else f"Blynk returned a non-numeric {field} value"
        if errors:
            sensor_data['errors'] = errors
        sensor_data["timestamp"] = datetime.now().astimezone()
        return sensor_data

    @staticmethod
    def normalize_led_state(value):
        state = str(value).strip().upper()
        if state in ("1", "1.0", "ON", "TRUE"):
            return "ON"
        if state in ("0", "0.0", "OFF", "FALSE"):
            return "OFF"
        raise BlynkError("Blynk returned an invalid LED state")

    def get_led_status(self):
        states = {}
        for led_id, pin in self.led_pins.items():
            if not pin:
                states[led_id] = "UNAVAILABLE"
                continue
            try:
                states[led_id] = self.normalize_led_state(self.get_pin(pin))
            except BlynkError:
                states[led_id] = "UNAVAILABLE"
        return states

    def send_led_command(self, led_id, action):
        led_id = str(led_id).upper()
        action = str(action).upper()
        if led_id not in self.LED_IDS or action not in ("ON", "OFF"):
            raise ValueError("Invalid LED id or action")
        pin = self.led_pins[led_id]
        if not pin:
            raise BlynkError(f"BLYNK_{led_id}_PIN is not configured")
        self._request("update", {pin: "1" if action == "ON" else "0"})
        # A successful cloud write acknowledges receipt only; it is not device confirmation.
        return {"status": "success", "message": "Blynk accepted the update; device state is unconfirmed"}


class BlynkSensorPoller:
    """Persist sensor snapshots at a configurable interval for existing history views."""

    def __init__(self, service, interval_seconds, database_factory):
        self.service = service
        self.interval_seconds = max(5, int(interval_seconds))
        self.database_factory = database_factory
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="blynk-sensor-poller", daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                data = self.service.get_sensor_data()
                db = self.database_factory()
                if not db.insert_sensor_data(data):
                    logger.warning("Blynk sensor snapshot could not be stored")
            except Exception as exc:
                logger.warning("Blynk sensor polling failed: %s", exc)
            self._stop.wait(self.interval_seconds)

    def stop(self):
        self._stop.set()
