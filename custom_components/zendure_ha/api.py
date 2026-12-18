"""Zendure Integration api."""

from __future__ import annotations

import binascii
import hashlib
import json
import logging
import secrets
import traceback
from base64 import b64decode
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from paho.mqtt import client as mqtt_client
from paho.mqtt import enums as mqtt_enums

from .const import (
    CONF_APPTOKEN,
    CONF_HAKEY,
    CONF_MQTTLOG,
    CONF_MQTTPORT,
    CONF_MQTTPSW,
    CONF_MQTTSERVER,
    CONF_MQTTUSER,
    CONF_WIFIPSW,
    CONF_WIFISSID,
    DOMAIN,
    ConnectionMode,
)
from .device import ZendureDevice
from .devices.ace1500 import ACE1500
from .devices.aio2400 import AIO2400
from .devices.hub1200 import Hub1200
from .devices.hub2000 import Hub2000
from .devices.hyper2000 import Hyper2000
from .devices.solarflow800 import SolarFlow800, SolarFlow800Plus, SolarFlow800Pro
from .devices.solarflow1600 import SolarFlow1600
from .devices.solarflow2400 import SolarFlow2400AC, SolarFlow2400ACPlus, SolarFlow2400Pro
from .devices.solarflow4000 import SolarFlow3000Mix, SolarFlow3600Mix, SolarFlow4000AC_Plus
from .devices.superbasev4600 import SuperBaseV4600
from .devices.superbasev6400 import SuperBaseV6400

_LOGGER = logging.getLogger(__name__)

ZENDURE_MANAGER_STORAGE_VERSION = 1
ZENDURE_DEVICES = "devices"
API_HTTP_SUCCESS_CODE = 200


class ApiError(Exception):
    """A Zendure API/setup failure with a translation key for the config flow."""

    def __init__(self, key: str, detail: str = "") -> None:
        """Initialize ApiError with error key and detail."""
        super().__init__(key, detail)
        self.key = key
        self.detail = detail


class Api:
    """Zendure API class."""

    createdevice: dict[str, Callable[[HomeAssistant, str, str, Any], ZendureDevice]] = {
        "ace 1500": ACE1500,
        "aio 2400": AIO2400,
        "solarflow aio zy": AIO2400,
        "hub 1200": Hub1200,
        "solarflow2.0": Hub1200,
        "hub 2000": Hub2000,
        "solarflow hub 2000": Hub2000,
        "hyper 2000": Hyper2000,
        "hyper2000_3.0": Hyper2000,
        "solarflow 800": SolarFlow800,
        "solarflow 800 pro": SolarFlow800Pro,
        "solarflow 800 pro2": SolarFlow800Pro,
        "solarflow 800 plus": SolarFlow800Plus,
        "solarflow 1600 ac+": SolarFlow1600,
        "solarflow 2400 ac": SolarFlow2400AC,
        "solarflow 2400 ac+": SolarFlow2400ACPlus,
        "solarflow 2400 pro": SolarFlow2400Pro,
        "solarflow 3000 mix ac+": SolarFlow3000Mix,
        "solarflow3000mixac+": SolarFlow3000Mix,
        "solarflow 3600 max": SolarFlow3600Mix,
        "solarflow3600max": SolarFlow3600Mix,
        "solarflow 3680 mix ac+": SolarFlow3600Mix,
        "solarflow3680mixac+": SolarFlow3600Mix,
        "solarflow 3680 mix pro": SolarFlow3600Mix,
        "solarflow3680mixpro": SolarFlow3600Mix,
        "solarflow 4000 ac+": SolarFlow4000AC_Plus,
        "solarflow4000ac+": SolarFlow4000AC_Plus,
        "solarflow 4000 mix ac+": SolarFlow3600Mix,
        "solarflow4000mixac+": SolarFlow3600Mix,
        "solarflow 4000 mix pro": SolarFlow3600Mix,
        "solarflow4000mixpro": SolarFlow3600Mix,
        "superbase v6400": SuperBaseV6400,
        "superbase v4600": SuperBaseV4600,
    }
    mqttCloud = mqtt_client.Client(userdata="cloud")
    mqttLocal = mqtt_client.Client(userdata="local")
    mqttLogging: bool = False
    devices: dict[str, ZendureDevice] = {}
    cloudServer: str = ""
    cloudPort: str = ""
    localServer: str = ""
    localPort: str = ""
    localUser: str = ""
    localPassword: str = ""
    wifipsw: str = ""
    wifissid: str = ""
    cloudUser: str = ""
    cloudPassword: str = ""
    instance: Api | None = None
    cloudConnecting: bool = False

    def Init(self, data: Mapping[str, Any], mqtt: Mapping[str, Any]) -> None:
        """Initialize Zendure Api."""
        Api.instance = self
        Api.mqttLogging = data.get(CONF_MQTTLOG, False)
        Api.mqttCloud.__init__(
            mqtt_enums.CallbackAPIVersion.VERSION2,
            mqtt["clientId"],
            False,
            "cloud",
            mqtt_enums.MQTTProtocolVersion.MQTTv31,
        )
        url = mqtt["url"]
        Api.cloudServer, Api.cloudPort = url.rsplit(":", 1) if ":" in url else (url, "1883")
        Api.cloudUser = mqtt["username"]
        Api.cloudPassword = mqtt["password"]

        # Get wifi settings
        Api.wifissid = data.get(CONF_WIFISSID, "")
        Api.wifipsw = data.get(CONF_WIFIPSW, "")

        # Get local Mqtt settings
        Api.localServer = data.get(CONF_MQTTSERVER, "")
        Api.localPort = data.get(CONF_MQTTPORT, 1883)
        Api.localUser = data.get(CONF_MQTTUSER, "")
        Api.localPassword = data.get(CONF_MQTTPSW, "")
        if Api.localServer != "":
            clientId = Api.localUser + str(secrets.randbelow(10000))
            self.mqttLocal.__init__(
                mqtt_enums.CallbackAPIVersion.VERSION2,
                clientId,
                True,
                "local",
                mqtt_enums.MQTTProtocolVersion.MQTTv31,
            )
            self.mqttInit(self.mqttLocal, Api.localServer, Api.localPort, Api.localUser, Api.localPassword)

        # Only keep cloud MQTT connected when at least one device is in cloud mode.
        Api.update_cloud_mqtt_state()

    @classmethod
    def has_cloud_devices(cls) -> bool:
        """Check if any configured device currently uses cloud mode."""
        return any(device.connection.value == ConnectionMode.CLOUD for device in cls.devices.values())

    @classmethod
    def update_cloud_mqtt_state(cls) -> None:
        """Connect/disconnect cloud MQTT client based on active device modes."""
        if cls.has_cloud_devices():
            if not cls.mqttCloud.is_connected() and not cls.cloudConnecting and cls.instance is not None:
                cls.instance.mqttInit(cls.mqttCloud, cls.cloudServer, cls.cloudPort, cls.cloudUser, cls.cloudPassword)
        elif cls.mqttCloud.is_connected():
            cls.mqttCloud.disconnect()

    @staticmethod
    async def Connect(hass: HomeAssistant, data: dict[str, Any], reload: bool) -> dict[str, Any] | None:
        """Connect to the Zendure API."""
        try:
            devices = await Api.ApiHA(hass, data)
        except ApiError:
            # During a coordinator reload we must not surface the error; fall back to
            # the last-known device list from storage. The config flow (reload=False)
            # wants the specific ApiError so it can show a precise message.
            if not reload:
                raise
            _LOGGER.error("Failed to connect to Zendure API")
            devices = None

        # Open the storage
        if reload:
            store = Store(hass, ZENDURE_MANAGER_STORAGE_VERSION, f"{DOMAIN}.storage")
            if devices is None or len(devices) == 0:
                # load configuration from storage
                if (storage := await store.async_load()) and isinstance(storage, dict):
                    devices = storage.get(ZENDURE_DEVICES, {})
            else:
                # Save configuration to storage
                await store.async_save({ZENDURE_DEVICES: devices})

        return devices

    @staticmethod
    async def ApiHA(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any] | None:
        session = async_get_clientsession(hass)

        if (token := data.get(CONF_APPTOKEN)) is None or len(token) <= 1:
            err_key = "malformed_token"
            raise ApiError(err_key)
        try:
            base64_url = b64decode(str(token)).decode("utf-8")
            api_url, appKey = base64_url.rsplit(".", 1)
        except (binascii.Error, UnicodeDecodeError, ValueError) as err:
            _LOGGER.error("Malformed Zendure token: %s", err)
            err_key = "malformed_token"
            raise ApiError(err_key) from err

        try:
            body = {
                "appKey": appKey,
            }

            # Prepare signature parameters
            timestamp = int(datetime.now().timestamp())
            nonce = str(secrets.randbelow(90000) + 10000)

            # Merge all parameters to be signed and sort by key in ascending order
            sign_params = {
                **body,
                "timestamp": timestamp,
                "nonce": nonce,
            }

            # Construct signature string
            body_str = "".join(f"{k}{v}" for k, v in sorted(sign_params.items()))

            # Calculate signature
            sign_str = f"{CONF_HAKEY}{body_str}{CONF_HAKEY}"
            sha1 = hashlib.sha1()  # noqa: S324
            sha1.update(sign_str.encode("utf-8"))
            sign = sha1.hexdigest().upper()

            # Build request headers
            headers = {
                "Content-Type": "application/json",
                "timestamp": str(timestamp),
                "nonce": nonce,
                "clientid": "zenHa",
                "sign": sign,
            }

            result = await session.post(url=f"{api_url}/api/ha/deviceList", json=body, headers=headers)
            data = await result.json()
        except ApiError:
            raise
        except Exception as e:
            _LOGGER.error("Unable to reach Zendure API %s!", e)
            _LOGGER.error(traceback.format_exc())
            err_key = "cannot_connect"
            raise ApiError(err_key, str(e)) from e

        if data.get("code") != API_HTTP_SUCCESS_CODE or not data.get("success", False):
            msg = str(data.get("msg", "")) or f"code {data.get('code')}"
            _LOGGER.error("Zendure API rejected the request: %s", data)
            err_key = "api_rejected"
            raise ApiError(err_key, msg)
        if (result := data.get("data")) is None:
            _LOGGER.error("Zendure API returned no data: %s", data)
            err_key = "api_rejected"
            raise ApiError(err_key, "no data returned")
        if len(result.get("deviceList", [])) == 0:
            _LOGGER.error("Zendure API does not reply any devices: %s", data)
            err_key = "no_devices"
            raise ApiError(err_key)
        if len(result.get("mqtt", {})) == 0:
            _LOGGER.error("Zendure API does not reply any mqtt info: %s", data)
            err_key = "no_mqtt"
            raise ApiError(err_key)
        return dict(result)

    def mqttInit(self, client: mqtt_client.Client, srv: str, port: str, user: str, psw: str) -> None:
        try:
            if client == self.mqttCloud:
                Api.cloudConnecting = True
            client.on_connect = self.mqttConnect
            client.on_disconnect = self.mqttDisconnect
            client.on_message = (
                self.mqttMsgCloud
                if client == self.mqttCloud
                else self.mqttMsgLocal
                if client == self.mqttLocal
                else self.mqttMsgDevice
            )
            client.suppress_exceptions = True
            client.username_pw_set(user, psw)
            client.connect(srv, int(port))
            client.loop_start()
        except Exception as e:
            if client == self.mqttCloud:
                Api.cloudConnecting = False
            _LOGGER.error("Unable to connect to Zendure %s!", e)

    def mqttConnect(self, client: Any, userdata: Any, _flags: Any, rc: Any, _props: Any) -> None:
        _LOGGER.info("Client %s connected to MQTT broker, return code: %s", userdata, rc)
        if client == self.mqttCloud:
            Api.cloudConnecting = False
        if userdata == "zendure":
            for device in self.devices.values():
                if client == device.zendure:
                    client.subscribe(f"iot/{device.prodkey}/{device.deviceId}/#")
                    Api.mqttCloud.unsubscribe(f"/{device.prodkey}/{device.deviceId}/#")
                    Api.mqttCloud.unsubscribe(f"iot/{device.prodkey}/{device.deviceId}/#")
        elif userdata == "local":
            for device in self.devices.values():
                if device.connection.value == ConnectionMode.ZENSDK_WITH_LOCAL_MQTT:
                    client.subscribe(f"Zendure/+/{device.deviceId}/+")
                    client.subscribe(f"Zendure/+/{device.snNumber}/+")
                else:
                    client.subscribe(f"/{device.prodkey}/{device.deviceId}/#")
                    client.subscribe(f"iot/{device.prodkey}/{device.deviceId}/#")
        else:
            for device in self.devices.values():
                if device.connection.value == ConnectionMode.CLOUD:
                    client.subscribe(f"/{device.prodkey}/{device.deviceId}/#")
                    client.subscribe(f"iot/{device.prodkey}/{device.deviceId}/#")

    def mqttDisconnect(self, _client: Any, userdata: Any, _flags: Any, rc: Any, _props: Any) -> None:
        if userdata == "cloud":
            Api.cloudConnecting = False
        _LOGGER.info("Client %s disconnected to MQTT broker, return code: %s", userdata, rc)

    def mqttMsgCloud(self, client: Any, _userdata: Any, msg: Any) -> None:
        if msg.payload is None or not msg.payload:
            return
        try:
            topics = msg.topic.split("/", 3)

            # Validate topic format before accessing indices
            if len(topics) < 4:  # noqa: PLR2004
                _LOGGER.warning("Invalid MQTT topic format: %s (expected 4 segments)", msg.topic)
                return

            deviceId = topics[2]

            if (device := self.devices.get(deviceId, None)) is not None:
                try:
                    payload = json.loads(msg.payload.decode())
                except json.JSONDecodeError as err:
                    _LOGGER.error("Failed to decode JSON from device %s: %s", deviceId, err)
                    return
                except UnicodeDecodeError as err:
                    _LOGGER.error("Failed to decode payload encoding from device %s: %s", deviceId, err)
                    return

                if "isHA" in payload:
                    return

                if self.mqttLogging:
                    _LOGGER.info(
                        "Topic: %s => %s",
                        msg.topic.replace(device.deviceId, device.name).replace(device.snNumber, "snxxx"),
                        payload,
                    )

                if device.mqttMessage(topics[3], payload) and device.mqtt != client:
                    device.mqtt = client
                    device.setStatus()

        except Exception:
            _LOGGER.exception("Unexpected error in MQTT cloud message handler")

    def mqttMsgLocal(self, client: Any, _userdata: Any, msg: Any) -> None:
        if msg.payload is None or not msg.payload or len(self.devices) == 0:
            return
        try:
            topics = msg.topic.split("/")
            if topics[0] == "Zendure" and len(topics) >= 4:  # noqa: PLR2004
                self._handleLocalMqttMessage(client, msg, topics)
                return

            topics = msg.topic.split("/", 3)

            # Validate topic format before accessing indices
            if len(topics) < 4:  # noqa: PLR2004
                _LOGGER.warning("Invalid local MQTT topic format: %s (expected 4 segments)", msg.topic)
                return

            deviceId = topics[2]

            if (device := self.devices.get(deviceId, None)) is not None:
                try:
                    payload = json.loads(msg.payload.decode())
                except json.JSONDecodeError as err:
                    _LOGGER.error("Failed to decode JSON from local device %s: %s", deviceId, err)
                    return
                except UnicodeDecodeError as err:
                    _LOGGER.error("Failed to decode local payload encoding from device %s: %s", deviceId, err)
                    return

                if "isHA" in payload:
                    return

                if self.mqttLogging:
                    _LOGGER.info(
                        "Local topic: %s => %s",
                        msg.topic.replace(device.deviceId, device.name).replace(device.snNumber, "snxxx"),
                        payload,
                    )

                if device.mqttMessage(topics[3], payload):
                    if device.mqtt != client:
                        device.mqtt = client
                        device.setStatus()

                    if device.zendure is not None and device.zendure.is_connected():
                        payload["isHA"] = True
                        device.zendure.publish(msg.topic, json.dumps(payload, default=lambda o: o.__dict__))
            else:
                _LOGGER.debug("Local message from unknown device %s: %s", msg.topic, deviceId)

        except Exception:
            _LOGGER.exception("Unexpected error in MQTT local message handler")

    def _handleLocalMqttMessage(self, client: Any, msg: Any, topics: list[str]) -> None:
        """Handle Zendure-style local MQTT messages."""
        try:
            entity_type = topics[1]
            device_or_battery_id = topics[2]
            entity_name = "/".join(topics[3:])

            try:
                value = msg.payload.decode().strip()
            except UnicodeDecodeError as err:
                _LOGGER.error("Failed to decode Zendure MQTT payload: %s", err)
                return

            if self.mqttLogging:
                _LOGGER.debug("Zendure topic: %s => %s", msg.topic, value)

            device = self.devices.get(device_or_battery_id)
            if device is None:
                for dev in self.devices.values():
                    if dev.snNumber == device_or_battery_id:
                        device = dev
                        break

            if device is not None:
                if device.connection.value == ConnectionMode.ZENSDK_WITH_LOCAL_MQTT:
                    device.hass.add_job(
                        device.handleLocalMqttMessage,  # pyright: ignore[reportAttributeAccessIssue]
                        client,
                        entity_type,
                        entity_name,
                        value,
                    )
                return

            for dev in self.devices.values():
                if device_or_battery_id in dev.batteries:
                    if dev.connection.value == ConnectionMode.ZENSDK_WITH_LOCAL_MQTT:
                        dev.hass.add_job(
                            dev.handleLocalMqttBatteryMessage,  # pyright: ignore[reportAttributeAccessIssue]
                            device_or_battery_id,
                            entity_name,
                            value,
                        )
                    return

            _LOGGER.warning(
                "Unknown Zendure local MQTT message for %s: %s; the device may still be setting up in the integration",
                device_or_battery_id,
                msg.topic,
            )

        except Exception:
            _LOGGER.exception("Unexpected error in Zendure MQTT message handler")

    def mqttMsgDevice(self, _client: Any, _userdata: Any, msg: Any) -> None:
        if msg.payload is None or not msg.payload:
            return
        try:
            topics = msg.topic.split("/", 3)
            deviceId = topics[2]

            if self.devices.get(deviceId, None) is not None and topics[0] == "iot":
                self.mqttLocal.publish(msg.topic, msg.payload)

        except Exception as err:
            _LOGGER.error(err)
