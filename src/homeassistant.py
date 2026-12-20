import os
import re
import logging
import json
import threading
import paho.mqtt.client as mqtt
from typing import TYPE_CHECKING, Union
from config import env_port

if TYPE_CHECKING:
    from petkit_device import DeviceSnapshot, PetkitDevice

DeviceData = Union["PetkitDevice", "DeviceSnapshot"]

_VALID_DEVICE_ID = re.compile(r"\A[A-Za-z0-9_.-]+\Z")

BROKER_HOST = os.getenv("MQTT_HOST") or None
BROKER_PORT = env_port("MQTT_PORT", 1883) if BROKER_HOST else 1883
BROKER_USER = os.getenv("MQTT_USER") or None
BROKER_PASS = os.getenv("MQTT_PASS")
CLIENT_ID = os.getenv("MQTT_CLIENT_ID") or "petkit"

TOPIC_AVAILABLE = "petkit/available"
MESSAGE_ONLINE = "online"
MESSAGE_OFFLINE = "offline"


def event_type_string(device: DeviceData):
    if device.error is not None:
        return f'Error: {device.error}'
    if device.event_type == 9:
        return 'Weighing'
    if device.event_type == 10:
        return 'Visit'
    if device.event_type == 3:
        return 'Cleaning'
    return 'Ready'


def clean_type_string(device: DeviceData):
    if device.clean_type == 3:
        return 'Manually'
    return 'Automatically'


def state_topic(device_id: str):
    return f"petkit/{device_id}/status/state"


def mqtt_device_data(device: DeviceData, sensor_id: str):
    return {
        "availability_topic": TOPIC_AVAILABLE,
        "unique_id": f"{device.device_id}_{sensor_id}",
        "default_entity_id": f"{device.device_id}_{sensor_id}",
        "state_topic": state_topic(device.device_id),
        "value_template": "{{ value_json." + sensor_id + " }}",
        "device": {
            "name": f"Petkit {device.type}",
            "manufacturer": "Petkit",
            "model": "Pura Max",
            "identifiers": [f"petkit_{device.device_id}"],
            "sw_version": device.firmware
        }
    }


class HomeAssistant:
    def __init__(self):
        self.__lock = threading.Lock()
        self.__publish_lock = threading.Lock()
        self.__mqttc = None
        self.__connected = False
        self.__stopping = False
        self.__published_discovery: dict[str, tuple] = {}
        self.__last_devices: dict[str, DeviceData] = {}

    def __publish(self, client, topic: str, payload: str, retain: bool = True) -> bool:
        try:
            info = client.publish(topic, payload=payload, retain=retain)
        except ValueError as exc:
            logging.warning("Invalid MQTT topic %r: %s", topic, exc)
            return False
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            logging.warning("Failed to publish MQTT message to %s (rc=%s)", topic, info.rc)
            return False
        return True

    def __publish_sensors_config(self, client, device: DeviceData, force: bool = False):
        sig = (device.type, device.firmware)
        if not force and self.__published_discovery.get(device.device_id) == sig:
            return

        logging.debug("Publish info to MQTT")

        ok = all([
            self.__publish(client, f"homeassistant/sensor/{device.device_id}/poop_count/config", json.dumps({
                "name": "Poop count",
                "icon": "mdi:emoticon-poop",
                "state_class": "total"
            } | mqtt_device_data(device, 'poop_count')), retain=True),
            self.__publish(client, f"homeassistant/sensor/{device.device_id}/event_type/config", json.dumps({
                "name": "Status",
                "icon": "mdi:check-circle-outline"
            } | mqtt_device_data(device, 'event_type')), retain=True),
            self.__publish(client, f"homeassistant/sensor/{device.device_id}/clean_type/config", json.dumps({
                "name": "Last cleaning",
                "icon": "mdi:broom"
            } | mqtt_device_data(device, 'clean_type')), retain=True),
            self.__publish(client, f"homeassistant/sensor/{device.device_id}/pet_weight/config", json.dumps({
                "name": "Pet weight",
                "icon": "mdi:cat",
                "state_class": "measurement",
                "device_class": "weight",
                "unit_of_measurement": "kg"
            } | mqtt_device_data(device, 'pet_weight')), retain=True),
        ])
        if ok:
            self.__published_discovery[device.device_id] = sig

    def __publish_sensors_data(self, client, device: DeviceData):
        logging.debug("Publish sensors to MQTT")

        self.__publish(client, state_topic(device.device_id), json.dumps({
            "poop_count": device.used_times,
            "event_type": event_type_string(device),
            "clean_type": clean_type_string(device),
            "pet_weight": device.pet_weight
        }), retain=True)

    def __on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logging.error("MQTT connection rejected: %s", reason_code)
            with self.__lock:
                self.__connected = False
            return

        with self.__publish_lock:
            with self.__lock:
                if self.__stopping or client is not self.__mqttc:
                    return
                self.__connected = True
                self.__published_discovery.clear()
                cached = list(self.__last_devices.values())

            logging.info("Connected to MQTT server")
            self.__publish(client, TOPIC_AVAILABLE, MESSAGE_ONLINE, retain=True)
            for device in cached:
                self.__publish_sensors_config(client, device, force=True)
                self.__publish_sensors_data(client, device)

    def __on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        with self.__lock:
            if client is self.__mqttc:
                self.__connected = False
        logging.debug("Disconnected from MQTT with reason code %s", reason_code)

    def __start_mqtt(self):
        logging.debug("Creating new MQTT instance")
        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=CLIENT_ID,
            clean_session=False,
            protocol=mqtt.MQTTv311,
            transport="tcp",
        )
        if BROKER_USER is not None:
            client.username_pw_set(BROKER_USER, BROKER_PASS)
        client.will_set(TOPIC_AVAILABLE, payload=MESSAGE_OFFLINE, qos=0, retain=True)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.on_connect = self.__on_connect
        client.on_disconnect = self.__on_disconnect

        logging.debug("Connecting to broker %s:%s asynchronously", BROKER_HOST, BROKER_PORT)
        self.__stopping = False
        self.__mqttc = client
        client.connect_async(BROKER_HOST, port=BROKER_PORT, keepalive=30)
        client.loop_start()

    def start(self):
        if BROKER_HOST is None:
            return
        with self.__lock:
            if self.__mqttc is None and not self.__stopping:
                self.__start_mqtt()

    def stop(self):
        offline_info = None
        with self.__publish_lock:
            with self.__lock:
                self.__stopping = True
                client = self.__mqttc
                connected = self.__connected
                self.__mqttc = None
                self.__connected = False
                self.__published_discovery.clear()

            if client is not None and connected:
                try:
                    offline_info = client.publish(TOPIC_AVAILABLE, MESSAGE_OFFLINE, retain=True)
                except Exception as exc:
                    logging.debug("Failed to publish offline availability on shutdown: %s", exc)

        if client is not None:
            if offline_info is not None:
                try:
                    offline_info.wait_for_publish(timeout=2.0)
                except Exception as exc:
                    logging.debug("Timed out waiting for offline publish on shutdown: %s", exc)
            try:
                client.disconnect()
            except Exception as exc:
                logging.debug("MQTT disconnect error on shutdown: %s", exc)
            client.loop_stop()

    def process_device_data(self, device: DeviceData):
        if not isinstance(device.device_id, str) or not _VALID_DEVICE_ID.fullmatch(device.device_id):
            logging.warning("Ignoring telemetry with invalid device_id: %r", device.device_id)
            return

        with self.__publish_lock:
            with self.__lock:
                prev = self.__last_devices.get(device.device_id)
                prev_ver = getattr(prev, "version", 0)
                cur_ver = getattr(device, "version", 0)
                if prev is not None and cur_ver and cur_ver <= prev_ver:
                    return
                self.__last_devices[device.device_id] = device
                client = self.__mqttc
                connected = self.__connected and not self.__stopping

            if client is None or not connected:
                return

            self.__publish_sensors_config(client, device)
            self.__publish_sensors_data(client, device)
