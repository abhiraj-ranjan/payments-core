"""A tiny "merchant server" for trying webhooks locally. It verifies each
webhook's signature and prints the event.

  WEBHOOK_SECRET=whsec_... python scripts/webhook_receiver.py     # listens on :4000

Register it first:
  curl -X POST localhost:3000/v1/webhook_endpoints \\
    -H 'content-type: application/json' -d '{"url":"http://localhost:4000/webhooks"}'
and copy the "secret" from the response into WEBHOOK_SECRET.

Set FAIL_FIRST=2 to answer 500 to the first 2 deliveries and watch the retries.
"""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from payments_core.webhooks.signature import (  # noqa: E402
    SIGNATURE_HEADER,
    SignatureVerificationError,
    verify_webhook_signature,
)

SECRET = os.environ.get("WEBHOOK_SECRET")
if not SECRET:
    sys.exit("Set WEBHOOK_SECRET to the secret returned when you created the webhook endpoint.")
PORT = int(os.environ.get("RECEIVER_PORT", "4000"))
state: dict[str, Any] = {"fail_first": int(os.environ.get("FAIL_FIRST", "0")), "seen": set()}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("content-length", 0))).decode()
        try:
            verify_webhook_signature(body, self.headers.get(SIGNATURE_HEADER), SECRET or "")
        except SignatureVerificationError as err:
            print(f"REJECTED: {err}", flush=True)
            self.send_response(400)
            self.end_headers()
            return
        event = json.loads(body)
        if state["fail_first"] > 0:
            state["fail_first"] -= 1
            print(f"(pretending to be down) 500 for {event['id']} {event['type']}", flush=True)
            self.send_response(500)
            self.end_headers()
            return
        # At-least-once delivery: the same event may arrive twice. De-duplicate by id.
        duplicate = event["id"] in state["seen"]
        state["seen"].add(event["id"])
        label = "DUPLICATE (ignored)" if duplicate else "OK"
        print(f"{label} {event['id']} {event['type']} {event['data']['object'].get('id')}", flush=True)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


if __name__ == "__main__":
    print(f"webhook receiver listening on http://localhost:{PORT}/webhooks", flush=True)
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
