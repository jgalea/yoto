"""What the player is doing right now. Yoto only gives this over MQTT, by asking the player itself."""
import json
import os
import secrets
import threading

import paho.mqtt.client as mqtt

from . import api

BROKER = os.environ.get("YOTO_BROKER", "aqrphjqbp3u2z-ats.iot.eu-west-2.amazonaws.com")


def status(device_id, timeout=6):
    """The player's own status, or None when it doesn't answer."""
    if not BROKER:
        return None
    answer, arrived = {}, threading.Event()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, f"DASH{device_id}{secrets.token_hex(3)}", transport="websockets")
    client.username_pw_set(f"{device_id}?x-amz-customauthorizer-name=PublicJWTAuthorizer", api.access_token())
    client.tls_set()

    def connected(c, _, flags, reason, properties):
        if reason.is_failure:
            arrived.set()
        else:
            c.subscribe(f"device/{device_id}/data/status")

    def message(c, _, m):
        try:
            answer.update(json.loads(m.payload)["status"])
        except (ValueError, KeyError, TypeError):
            return
        arrived.set()

    client.on_connect = connected
    client.on_subscribe = lambda c, *a: c.publish(f"device/{device_id}/command/status/request", "")
    client.on_message = message
    try:
        client.connect(BROKER, 443, keepalive=30)
    except OSError:
        return None
    client.loop_start()
    arrived.wait(timeout)
    client.disconnect()
    client.loop_stop()
    return answer or None
