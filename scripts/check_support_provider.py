"""Exercise both support questions against a running local API with a configured provider."""

import argparse
import json
from pathlib import Path

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "actors", type=Path, help="Private actors.json from the README order example"
    )
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    actors = json.loads(args.actors.read_text())
    order_id = json.loads(Path(f"{args.actors}.order").read_text())["id"]
    headers = {"Authorization": "Bearer " + actors["customers"][0]["token"]}
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}", headers=headers, timeout=65
    ) as client:
        for question, expected in [
            ("Where is my order?", {"tracking_eta", "delay_evidence"}),
            ("Why is it late?", {"delay_evidence"}),
        ]:
            result = (
                client.post(
                    "/api/support/ask",
                    json={"order_id": order_id, "question": question},
                )
                .raise_for_status()
                .json()
            )
            if result["mode"] != "model":
                raise SystemExit(
                    "Fallback detected. Check provider configuration and API logs."
                )
            if not expected.intersection(result["tools"]):
                raise SystemExit("Missing required tool.")
            order = client.get(f"/api/orders/{order_id}").raise_for_status().json()
            if result["order_id"] != order_id or any(
                result[key] != order[key]
                for key in ("status", "rider_id", "payment_status")
            ):
                raise SystemExit("Order state differs. Rerun on a stable order.")
            print(question, result["mode"], result["tools"], result["answer"])


if __name__ == "__main__":
    main()
