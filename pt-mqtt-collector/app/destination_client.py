"""Destination MQTT client connecting to the Home Mosquitto broker over Tailscale."""

import logging

import paho.mqtt.client as mqtt

logger = logging.getLogger("pt_collector.destination")


def _build_paho_client(client_id: str) -> mqtt.Client:
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


class DestinationMqttClient:
    """Publishes forwarded PT messages and collector status to Home Mosquitto."""

    def __init__(
        self,
        host: str,
        port: int,
        client_id: str,
        username: str = "",
        password: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self._connected = False

        self._client = _build_paho_client(client_id)
        if username:
            self._client.username_pw_set(username, password)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        logger.info("Connecting to destination MQTT broker %s:%s", self.host, self.port)
        self._client.connect_async(self.host, self.port, keepalive=60)
        self._client.loop_start()

    def stop(self) -> None:
        self._connected = False
        try:
            self._client.disconnect()
        except Exception:
            pass
        try:
            self._client.loop_stop()
        except Exception:
            pass

    def publish(self, topic: str, payload: bytes, qos: int = 1, retain: bool = False) -> bool:
        """Publish to Home broker and confirm acceptance/PUBACK for QoS 1."""
        if not self._connected:
            return False
        try:
            info = self._client.publish(topic, payload=payload, qos=qos, retain=retain)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                return False
            if qos > 0:
                info.wait_for_publish(timeout=5.0)
                return bool(info.is_published())
            return True
        except Exception as exc:
            logger.warning("Failed publishing to %s: %s", topic, exc)
            return False

    def _on_connect(self, client, userdata, flags, rc, *args) -> None:
        code = getattr(rc, "value", rc)
        if code == 0:
            self._connected = True
            logger.info("Connected to destination MQTT broker %s:%s", self.host, self.port)
        else:
            self._connected = False
            logger.warning("Destination MQTT connection failed with code=%s", rc)

    def _on_disconnect(self, client, userdata, *args) -> None:
        self._connected = False
        logger.warning("Disconnected from destination MQTT broker %s:%s; reconnecting...", self.host, self.port)
