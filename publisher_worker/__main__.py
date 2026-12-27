"""Entrypoint explícito; las unidades se instalan inicialmente deshabilitadas."""

import json
import os
import time
from pathlib import Path

from .adapters.base import HTTPTransport
from .adapters.facebook import FacebookAdapter
from .adapters.instagram import InstagramAdapter
from .adapters.tiktok import TikTokAdapter
from .adapters.x import XAdapter
from .client import WorkerClient, run_once
from .gate import Gate
from .outbox import Outbox


def main():
    if os.environ.get("EIKON_PUBLISHER_ENABLED") != "1":
        print(json.dumps({"state": "disabled"}))
        return
    transport, client = None, None
    try:
        tenant = int(os.environ["EIKON_PUBLISHER_TENANT"])
        token = Path(os.environ["EIKON_PUBLISHER_TOKEN_FILE"]).read_text().strip()
        graph = os.environ["EIKON_PUBLISHER_GRAPH_VERSION"]
        client = WorkerClient(os.environ["EIKON_PUBLISHER_ORIGIN"], token, tenant_id=tenant)
        box = Outbox(os.environ["EIKON_PUBLISHER_OUTBOX"], tenant_id=tenant)
        gate = Gate.from_environment(tenant, os.environ["EIKON_PUBLISHER_OUTBOX"], token)
        warning = None
        if gate:
            started = int(time.time())
            decision = gate.decide(box, started)
            warning = {"schedule_warning": decision.warning} if decision.warning else {}
            if not decision.call:
                print(json.dumps({"state": "waiting"} | warning))
                return
        transport = HTTPTransport()
        adapters = {
            "facebook": FacebookAdapter(transport, graph_version=graph),
            "instagram": InstagramAdapter(transport, graph_version=graph),
            "x": XAdapter(transport),
            "tiktok": TikTokAdapter(transport),
        }
        result = run_once(client, box, adapters, lambda: int(time.time()))
        if gate and result["state"] not in {"failed", "busy"}:
            gate.succeeded(started)
        # Sin URLs, tokens, cuerpos ni respuestas del proveedor en stdout.
        summary = {"state": result["state"], "processed": len(result["results"])}
        summary |= warning or {}
        if result["state"] == "failed":
            summary["reason"] = result["reason"]
            summary["http_status"] = result.get("http_status")
        print(json.dumps(summary))
        if result["state"] == "failed":
            raise SystemExit(1)
    except Exception:
        print(json.dumps({"state": "held", "reason": "worker_configuration_or_transport"}))
        raise SystemExit(1) from None
    finally:
        if client:
            client.close()
        if transport:
            transport.close()


if __name__ == "__main__":
    main()
