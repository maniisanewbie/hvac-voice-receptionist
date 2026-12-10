"""Sign fixture traffic with a generated key that is never used outside tests."""

import base64
import json
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_KEY = Ed25519PrivateKey.generate()
PUBLIC_KEY = base64.b64encode(_KEY.public_key().public_bytes_raw()).decode()


def headers(body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signature = _KEY.sign(timestamp.encode() + b"|" + body)
    return {
        "Content-Type": "application/json",
        "telnyx-timestamp": timestamp,
        "telnyx-signature-ed25519": base64.b64encode(signature).decode(),
    }


def call_event(client, payload):
    body = json.dumps(payload).encode()
    return client.post("/webhooks/telnyx", content=body, headers=headers(body))
