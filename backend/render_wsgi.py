"""Single-process Render web service, including its sensor ingestion loop."""
from main import create_app, start_mqtt_receiver
from app.core.config import CONTROL_MODE, BLYNK_SENSOR_POLL_SECONDS
import threading

app = create_app()
if CONTROL_MODE == 'blynk':
    from app.api.v1.sensors import db
    from app.services.blynk_service import BlynkSensorPoller
    poller = BlynkSensorPoller(app.extensions['blynk'], BLYNK_SENSOR_POLL_SECONDS, lambda: db)
    poller.start()
else:
    threading.Thread(target=start_mqtt_receiver, daemon=True, name='mqtt-receiver').start()
