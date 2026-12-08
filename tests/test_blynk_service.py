import json
import unittest
from unittest.mock import patch

from app.services.blynk_service import BlynkError, BlynkService


class FakeResponse:
    status = 200

    def __init__(self, value):
        self.value = value.encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.value


class BlynkServiceTests(unittest.TestCase):
    def service(self):
        env = {
            "BLYNK_AUTH_TOKEN": "test token",
            "BLYNK_TEMPERATURE_PIN": "V0",
            "BLYNK_HUMIDITY_PIN": "V1",
            "BLYNK_LIGHT_PIN": "V2",
            "BLYNK_LED1_PIN": "V3",
            "BLYNK_LED2_PIN": "V4",
            "BLYNK_LED3_PIN": "V5",
            "BLYNK_LED4_PIN": "V6",
        }
        return BlynkService(env)

    @patch("app.services.blynk_service.urlopen")
    def test_missing_optional_sensor_pins_return_partial_data(self, open_url):
        service = self.service()
        service.sensor_pins["temperature"] = ""
        service.sensor_pins["humidity"] = ""
        open_url.return_value = FakeResponse("101")
        values = service.get_sensor_data()
        self.assertIsNone(values["temperature"])
        self.assertIsNone(values["humidity"])
        self.assertEqual(values["light"], 101.0)
        self.assertIsInstance(values["timestamp"], __import__("datetime").datetime)
        self.assertEqual(open_url.call_count, 1)

    @patch("app.services.blynk_service.urlopen", return_value=FakeResponse("1.0"))
    def test_float_numeric_one_is_led_on(self, _open_url):
        self.assertEqual(self.service().normalize_led_state(1.0), "ON")
        self.assertEqual(self.service().normalize_led_state(0.0), "OFF")

    def test_missing_led_pins_return_unavailable_states(self):
        service = self.service()
        service.led_pins = {led_id: "" for led_id in service.LED_IDS}
        self.assertEqual(service.get_led_status(), {led_id: "UNAVAILABLE" for led_id in service.LED_IDS})

    @patch("app.services.blynk_service.urlopen")
    def test_reads_mapped_sensor_datastreams_without_leaking_token(self, open_url):
        open_url.side_effect = [FakeResponse(json.dumps([22.5])), FakeResponse("55"), FakeResponse("101")]
        service = self.service()
        values = service.get_sensor_data()
        self.assertEqual((values["temperature"], values["humidity"], values["light"]), (22.5, 55.0, 101.0))
        requests = [call.args[0].full_url for call in open_url.call_args_list]
        self.assertTrue(all("test+token" in url and "V0" in url for url in requests[:1]))
        self.assertNotIn("test token", requests[0])

    @patch("app.services.blynk_service.urlopen", return_value=FakeResponse("OK"))
    def test_writes_control_value_and_does_not_claim_hardware_confirmation(self, open_url):
        result = self.service().send_led_command("LED1", "ON")
        self.assertIn("V3=1", open_url.call_args.args[0].full_url)
        self.assertEqual(result["status"], "success")
        self.assertIn("unconfirmed", result["message"])

    @patch("app.services.blynk_service.urlopen", return_value=FakeResponse("invalid"))
    def test_rejects_non_numeric_sensor_values(self, _open_url):
        data = self.service().get_sensor_data()
        self.assertIsNone(data['light'])
        self.assertIn('light', data['errors'])

    def test_rejects_non_https_endpoint(self):
        with self.assertRaises(ValueError):
            BlynkService({"BLYNK_SERVER": "http://blynk.example", "BLYNK_AUTH_TOKEN": "token"})

    def test_missing_auth_token_fails_closed(self):
        service = BlynkService({})
        with self.assertRaises(BlynkError):
            service.get_pin("V0")


if __name__ == "__main__":
    unittest.main()
