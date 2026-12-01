"""Scripted synthetic demo for the matching-fund ledger.

Runs the whole scenario against a live service using only the standard
library. Every expected value is asserted so the script doubles as an
end-to-end check inside Docker Compose.

Usage:  python -m app.demo_client [--base URL]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BUDGET = 1_000_000

DONATIONS = {
    # project: [(donor, amount), ...]
    "p1": [("d1", 120), ("d1", 50), ("d2", 50)],
    "p2": [("d2", 80), ("d3", 10)],
    "p3": [("d3", 40), ("d1", 20), ("d4", 70)],  # the 20 is revoked later
    "p4": [("d4", 10), ("d3", 70)],
    "p5": [("d2", 60), ("d4", 30)],
    "p6": [("d2", 90), ("d4", 15), ("d3", 5)],
    "p7": [("d3", 30), ("d4", 60), ("d1", 10)],
}

V1_EXPECTED = {1: 200954, 2: 61645, 3: 258517, 4: 57661, 5: 92463, 6: 145167, 7: 183593}
V1_CLAIMED = (1, 2, 4, 5)
V2_EXPECTED = {3: 170567, 7: 271543}


class Demo:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.failures: list[str] = []

    def call(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def show(self, label: str, status: int, body) -> None:
        print(f"\n$ {label}  ->  HTTP {status}")
        print(json.dumps(body, indent=2, ensure_ascii=False))

    def expect(self, label: str, actual, expected) -> None:
        if actual != expected:
            self.failures.append(f"{label}: expected {expected!r}, got {actual!r}")

    def run(self) -> int:
        status, body = self.call("GET", "/health")
        self.show("GET /health", status, body)

        donors = {}
        for name in ("d1", "d2", "d3", "d4"):
            status, body = self.call("POST", "/donors", {"name": name})
            self.show(f"POST /donors {name}", status, body)
            donors[name] = body["id"]

        projects = {}
        for name in DONATIONS:
            status, body = self.call("POST", "/projects", {"name": name})
            self.show(f"POST /projects {name}", status, body)
            projects[name] = body["id"]

        donation_ids = {}
        for project_name, entries in DONATIONS.items():
            donation_ids[project_name] = []
            for donor_name, amount in entries:
                status, body = self.call(
                    "POST",
                    "/donations",
                    {
                        "donor_id": donors[donor_name],
                        "project_id": projects[project_name],
                        "amount": amount,
                    },
                )
                donation_ids[project_name].append(body["id"])
                self.show(
                    f"POST /donations {donor_name}->{project_name} {amount}", status, body
                )

        status, body = self.call("POST", "/budget", {"amount": BUDGET})
        self.show("POST /budget", status, body)
        if status != 201:
            print(
                "\nBudget is already set, so this ledger has been used before.\n"
                "Reset the demo volume first: docker compose down -v"
            )
            return 1

        status, pub1 = self.call("POST", "/publications")
        self.show("POST /publications (v1)", status, pub1)
        v1 = {a["project_id"]: a["amount"] for a in pub1["allocations"]}
        self.expect("v1 allocation", v1, V1_EXPECTED)

        receipts = {}
        for name in ("p1", "p2", "p4", "p5"):
            pid = projects[name]
            status, body = self.call(
                "POST", f"/projects/{pid}/claim", {"version": pub1["version"]}
            )
            self.show(f"POST /projects/{name}/claim v1", status, body)
            self.expect(f"claim {name} status", status, 201)
            receipts[name] = body["id"]

        # Finance revokes the 20-token donation from d1 to p3.
        revoked = donation_ids["p3"][1]
        status, body = self.call("POST", f"/donations/{revoked}/revoke")
        self.show(f"POST /donations/{revoked}/revoke (d1->p3 20)", status, body)
        self.expect("revoke status", status, 200)
        self.expect("recalculation active", body["recalculation"]["active"], True)

        status, finance = self.call("GET", "/finance")
        self.show("GET /finance (during recalculation)", status, finance)
        self.expect("open version stays 1", finance["open_version"], 1)
        self.expect("suspended project", finance["suspended_projects"], [projects["p3"]])

        # p3 is paused; p6 is not and still claims against the original v1.
        status, body = self.call("POST", f"/projects/{projects['p3']}/claim", {"version": 1})
        self.show("POST /projects/p3/claim v1 (should be paused)", status, body)
        self.expect("p3 paused", (status, body["error"]), (409, "project_suspended"))

        status, body = self.call("POST", f"/projects/{projects['p6']}/claim", {"version": 1})
        self.show("POST /projects/p6/claim v1 (still allowed)", status, body)
        self.expect("p6 claim status", status, 201)

        status, pub2 = self.call("POST", "/publications")
        self.show("POST /publications (v2)", status, pub2)
        self.expect("v2 available", pub2["available"], 442110)
        self.expect("v2 retained", pub2["retained"], 0)
        self.expect(
            "v2 allocations",
            {a["project_id"]: a["amount"] for a in pub2["allocations"]},
            V2_EXPECTED,
        )
        self.expect(
            "v2 eligible projects",
            [a["project_id"] for a in pub2["allocations"]],
            [projects["p3"], projects["p7"]],
        )

        for name in ("p3", "p7"):
            pid = projects[name]
            status, body = self.call(
                "POST", f"/projects/{pid}/claim", {"version": pub2["version"]}
            )
            self.show(f"POST /projects/{name}/claim v2", status, body)
            self.expect(f"claim {name} v2 status", status, 201)

        # Replaying a completed claim with its original version returns it.
        status, body = self.call(
            "POST", f"/projects/{projects['p1']}/claim", {"version": 1}
        )
        self.show("POST /projects/p1/claim v1 (replay)", status, body)
        self.expect("replay status", status, 200)
        self.expect("replay id", body["id"], receipts["p1"])
        self.expect("replay flag", body["replayed"], True)

        # An unpaid project carrying a closed version is refused.
        status, body = self.call(
            "POST", f"/projects/{projects['p3']}/claim", {"version": 1}
        )
        self.show("POST /projects/p3/claim v1 (now stale)", status, body)
        self.expect("stale status", status, 409)
        self.expect("stale error", body["error"], "stale_version")

        status, finance = self.call("GET", "/finance")
        self.show("GET /finance (final)", status, finance)
        self.expect("all budget paid", finance["paid"], BUDGET)
        self.expect("nothing unspent", finance["unspent"], 0)
        self.expect("recalculation finished", finance["recalculation_active"], False)

        if self.failures:
            print("\nDEMO ASSERTIONS FAILED:")
            for failure in self.failures:
                print(f"  - {failure}")
            return 1
        print("\nDEMO OK: all assertions passed.")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base", default=os.environ.get("DEMO_BASE", "http://127.0.0.1:8000")
    )
    args = parser.parse_args()
    sys.exit(Demo(args.base).run())
