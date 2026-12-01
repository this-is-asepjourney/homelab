"""Source MQTT client connecting to the PT factory broker (10.109.25.97)."""

import logging
from typing import Callable, List

import paho.mqtt.client as mqtt

logger = logging.getLogger("pt_collector.source")


def _build_paho_client(client_id: str) -> mqtt.Client:
    try:
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
    except AttributeError:
        return mqtt.Client(client_id=client_id)


class SourceMqttClient:
    """Subscribes to PT MQTT topics with automatic reconnect and resubscription."""

    def __init__(
        self,
        host: str,
        port: int,
        client_id: str,
        subscriptions: List[str],
        qos: int = 1,
        username: str = "",
        password: str = "",
        on_message_cb: Callable[[str, bytes, int, bool], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.client_id = client_id
        self.subscriptions = list(subscriptions)
        self.qos = qos
        self.on_message_cb = on_message_cb
        self._connected = False

        self._client = _build_paho_client(client_id)
        if username:
            self._client.username_pw_set(username, password)
        self._client.reconnect_delay_set(min_delay=1, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        logger.info("Connecting to source MQTT broker %s:%s", self.host, self.port)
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

    def _on_connect(self, client, userdata, flags, rc, *args) -> None:
        code = getattr(rc, "value", rc)
        if code == 0:
            self._connected = True
            logger.info("Connected to source MQTT broker %s:%s", self.host, self.port)
            for topic in self.subscriptions:
                client.subscribe(topic, qos=self.qos)
                logger.info("Subscribed source topic: %s (qos=%s)", topic, self.qos)
        else:
            self._connected = False
            logger.warning("Source MQTT connection failed with code=%s", rc)

    def _on_disconnect(self, client, userdata, *args) -> None:
        self._connected = False
        logger.warning("Disconnected from source MQTT broker %s:%s; reconnecting...", self.host, self.port)

    def _on_message(self, client, userdata, msg: mqtt.MQTTMessage) -> None:
        if self.on_message_cb:
            self.on_message_cb(
                msg.topic,
                bytes(msg.payload or b""),
                int(msg.qos),
                bool(msg.retain),
            )
