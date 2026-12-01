"""API demo for the incremental matching-publication recalculation.

This script drives a live ledger over HTTP and tells the story the
incremental aggregation was built for:

* v1 is computed from a FULL scan of the whole round's donation detail;
* finance revokes a donation -> the project is suspended and the round is
  "recalculating" (``pending_revocations > 0``, the old v1 stays open);
* DURING that recalculation window the script (a) adds a brand-new donation
  to the suspended project (补捐) and (b) claims another, still-unpaid
  project against the original open version (领款);
* the next publication refreshes only the changed donor-project combinations
  (asserted via ``POST /publications`` response ``aggregation`` and
  ``GET /aggregation/stats``) and splits the *effective* unspent budget among
  the projects that have never received a receipt, with the same integer
  rules;
* a second correction round repeats the pattern with a different project.

Every allocation/weight below was derived from ``app.matching`` and is
asserted exactly, so the script doubles as an end-to-end regression check
inside Docker Compose (service ``demo-recalc``).

Usage:  python -m app.demo_recalc [--base URL]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BUDGET = 1_000_000

# project name -> [(donor name, amount), ...]; ids are assigned by the server
# in creation order and mapped through the responses.
DONATIONS = {
    "p1": [("d1", 100), ("d2", 200)],
    "p2": [("d2", 100), ("d3", 100)],
    "p3": [("d3", 50), ("d1", 30), ("d4", 80)],   # d1:30 revoked in round 1
    "p4": [("d4", 60), ("d3", 90)],
    "p5": [("d2", 40), ("d5", 120)],              # claims v1 during round 1
    "p6": [("d1", 70), ("d4", 25), ("d3", 15)],   # d3:15 revoked in round 2
    "p7": [("d5", 30), ("d6", 90), ("d1", 10)],   # claims v2 during round 2
    "p8": [("d6", 45), ("d3", 60)],
}
SEED_DONOR_NAMES = ["d1", "d2", "d3", "d4", "d5", "d6"]
SEED_ROW_COUNT = sum(len(entries) for entries in DONATIONS.values())  # 19
SEED_COMBO_COUNT = SEED_ROW_COUNT  # every seeded row is a distinct combo

V1_EXPECTED = {
    "p1": 181325,
    "p2": 128218,
    "p3": 193554,
    "p4": 94200,
    "p5": 88820,
    "p6": 119990,
    "p7": 127279,
    "p8": 66614,
}
V1_WEIGHTS = {
    "p1": 141420000,
    "p2": 100000000,
    "p3": 150957179,
    "p4": 73469070,
    "p5": 69273096,
    "p6": 93583152,
    "p7": 99267828,
    "p8": 51953460,
}

V2_AVAILABLE = 601637
V2_EXPECTED = {"p3": 286695, "p4": 72700, "p6": 92603, "p7": 98229, "p8": 51410}
V2_WEIGHTS = {
    "p3": 289727154,  # d1:30 revoked; new d7:200 added to p3
    "p4": 73469070,
    "p6": 93583152,
    "p7": 99267828,
    "p8": 51953460,
}
V2_ORDER = ["p3", "p4", "p6", "p7", "p8"]

V3_AVAILABLE = 144013
V3_EXPECTED = {"p6": 104278, "p8": 39735}
V3_WEIGHTS = {"p6": 136340986, "p8": 51953460}
V3_ORDER = ["p6", "p8"]


class RecalcDemo:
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
            print(f"  !! ASSERT FAIL {label}: expected {expected!r}, got {actual!r}")

    def alloc_map(self, pub: dict) -> dict[int, int]:
        return {a["project_id"]: a["amount"] for a in pub["allocations"]}

    def weight_map(self, pub: dict) -> dict[int, int]:
        return {a["project_id"]: a["weight"] for a in pub["allocations"]}

    def run(self) -> int:
        status, body = self.call("GET", "/health")
        self.show("GET /health", status, body)
        if status != 200:
            print("ledger not reachable")
            return 1

        donors: dict[str, int] = {}
        for name in SEED_DONOR_NAMES:
            status, body = self.call("POST", "/donors", {"name": name})
            self.show(f"POST /donors {name}", status, body)
            if status != 201:
                print("donor creation failed (is this ledger already seeded?)")
                return 1
            donors[name] = body["id"]

        projects: dict[str, int] = {}
        for name in DONATIONS:
            status, body = self.call("POST", "/projects", {"name": name})
            self.show(f"POST /projects {name}", status, body)
            if status != 201:
                print("project creation failed (is this ledger already seeded?)")
                return 1
            projects[name] = body["id"]

        donation_ids: dict[str, list[int]] = {}
        for project_name, entries in DONATIONS.items():
            donation_ids[project_name] = []
            pid = projects[project_name]
            for donor_name, amount in entries:
                status, body = self.call(
                    "POST",
                    "/donations",
                    {"donor_id": donors[donor_name], "project_id": pid, "amount": amount},
                )
                donation_ids[project_name].append(body["id"])
                self.show(
                    f"POST /donations {donor_name}->{project_name} {amount}",
                    status,
                    body,
                )
                if status != 201:
                    print("donation creation failed")
                    return 1

        status, body = self.call("POST", "/budget", {"amount": BUDGET})
        self.show("POST /budget", status, body)
        if status != 201:
            print(
                "\nBudget is already set, so this recalc ledger has been used before.\n"
                "Reset it: docker compose down -v ledger-recalc-data"
            )
            return 1

        # ------------------------------------------------------------------ v1
        status, pub1 = self.call("POST", "/publications")
        self.show("POST /publications (v1, full aggregation)", status, pub1)
        self.expect("v1 status", status, 201)
        self.expect("v1 version", pub1["version"], 1)
        v1_amounts = {name: self.alloc_map(pub1).get(pid) for name, pid in projects.items()}
        self.expect("v1 allocations", v1_amounts, V1_EXPECTED)
        v1_weights = {name: self.weight_map(pub1).get(pid) for name, pid in projects.items()}
        self.expect("v1 weights", v1_weights, V1_WEIGHTS)
        self.expect("v1 allocated", pub1["allocated"], BUDGET)
        self.expect("v1 retained", pub1["retained"], 0)
        agg1 = pub1.get("aggregation", {})
        self.expect("v1 aggregation kind", agg1.get("kind"), "full")
        self.expect("v1 combos scanned", agg1.get("combos_reread"), SEED_COMBO_COUNT)
        self.expect("v1 detail rows scanned", agg1.get("detail_rows_reread"), SEED_ROW_COUNT)

        status, stats = self.call("GET", "/aggregation/stats")
        self.show("GET /aggregation/stats (after v1)", status, stats)
        self.expect("stats ready", stats.get("ready"), True)
        self.expect("stats checkpoint", stats.get("checkpoint"), SEED_ROW_COUNT)
        self.expect("stats pending", stats.get("changes_pending"), 0)
        self.expect("stats combo count", stats.get("combo_count"), SEED_COMBO_COUNT)
        self.expect("stats full scans", stats.get("full_scans"), 1)

        # p1 and p2 claim v1 before the first correction.
        receipts: dict[str, str] = {}
        for name in ("p1", "p2"):
            pid = projects[name]
            status, body = self.call(
                "POST", f"/projects/{pid}/claim", {"version": pub1["version"]}
            )
            self.show(f"POST /projects/{name}/claim v1", status, body)
            self.expect(f"claim {name} status", status, 201)
            receipts[name] = body["id"]

        # ------------------------------------------------- round 1 recalc window
        rev1_id = donation_ids["p3"][1]  # d1 -> p3, amount 30
        status, body = self.call("POST", f"/donations/{rev1_id}/revoke")
        self.show(f"POST /donations/{rev1_id}/revoke (d1->p3 30)", status, body)
        self.expect("revoke1 status", status, 200)
        self.expect("revoke1 active", body["recalculation"]["active"], True)
        self.expect(
            "revoke1 suspended project",
            body["recalculation"]["suspended_project_id"],
            projects["p3"],
        )

        status, finance = self.call("GET", "/finance")
        self.show("GET /finance (round 1 recalculating)", status, finance)
        self.expect("open stays v1", finance["open_version"], 1)
        self.expect("suspended == [p3]", finance["suspended_projects"], [projects["p3"]])

        # The suspended project cannot claim while paused.
        status, body = self.call(
            "POST", f"/projects/{projects['p3']}/claim", {"version": 1}
        )
        self.show("POST /projects/p3/claim v1 (suspended, rejected)", status, body)
        self.expect("p3 paused", (status, body.get("error")), (409, "project_suspended"))

        # --- 补捐 during recalculation: a brand-new donor d7 funds p3 ---
        status, d7 = self.call("POST", "/donors", {"name": "d7"})
        self.show("POST /donors d7 (new donor mid-recalc)", status, d7)
        self.expect("d7 created", status, 201)
        donors["d7"] = d7["id"]

        status, body = self.call(
            "POST",
            "/donations",
            {"donor_id": donors["d7"], "project_id": projects["p3"], "amount": 200},
        )
        self.show("POST /donations d7->p3 200 (补捐 mid-recalc)", status, body)
        self.expect("mid-recalc donation status", status, 201)

        # --- 领款 during recalculation: p5 still claims the original v1 ---
        status, body = self.call(
            "POST", f"/projects/{projects['p5']}/claim", {"version": 1}
        )
        self.show("POST /projects/p5/claim v1 (领款 mid-recalc)", status, body)
        self.expect("p5 window claim status", status, 201)
        receipts["p5"] = body["id"]
        self.expect("p5 window claim amount", body["amount"], V1_EXPECTED["p5"])

        # ------------------------------------------------------------------ v2
        status, pub2 = self.call("POST", "/publications")
        self.show("POST /publications (v2, incremental)", status, pub2)
        self.expect("v2 status", status, 201)
        self.expect("v2 version", pub2["version"], 2)
        self.expect("v2 available", pub2["available"], V2_AVAILABLE)
        self.expect("v2 retained", pub2["retained"], 0)
        v2_amounts = {a["project_id"]: a["amount"] for a in pub2["allocations"]}
        self.expect(
            "v2 allocations",
            {name: v2_amounts[projects[name]] for name in V2_EXPECTED},
            V2_EXPECTED,
        )
        v2_weights = {a["project_id"]: a["weight"] for a in pub2["allocations"]}
        self.expect(
            "v2 weights",
            {name: v2_weights[projects[name]] for name in V2_WEIGHTS},
            V2_WEIGHTS,
        )
        self.expect(
            "v2 eligible order",
            [a["project_id"] for a in pub2["allocations"]],
            [projects[n] for n in V2_ORDER],
        )
        agg2 = pub2.get("aggregation", {})
        self.expect("v2 aggregation kind", agg2.get("kind"), "incremental")
        self.expect("v2 changes applied", agg2.get("changes_applied"), 2)
        self.expect("v2 combos reread", agg2.get("combos_reread"), 2)
        self.expect("v2 detail rows reread", agg2.get("detail_rows_reread"), 2)
        self.expect(
            "v2 changed combos",
            sorted(agg2.get("combos", [])),
            sorted([f"{projects['p3']}:{donors['d1']}", f"{projects['p3']}:{donors['d7']}"]),
        )
        self.expect("p3 unsuspended after v2", self.call("GET", f"/projects/{projects['p3']}")[1]["suspended"], False)

        # p3 and p4 claim their v2 shares now.
        for name in ("p3", "p4"):
            status, body = self.call(
                "POST", f"/projects/{projects[name]}/claim", {"version": 2}
            )
            self.show(f"POST /projects/{name}/claim v2", status, body)
            self.expect(f"claim {name} v2 status", status, 201)
            receipts[name] = body["id"]

        # ------------------------------------------------- round 2 recalc window
        rev2_id = donation_ids["p6"][2]  # d3 -> p6, amount 15
        status, body = self.call("POST", f"/donations/{rev2_id}/revoke")
        self.show(f"POST /donations/{rev2_id}/revoke (d3->p6 15)", status, body)
        self.expect("revoke2 status", status, 200)
        self.expect(
            "revoke2 suspended project",
            body["recalculation"]["suspended_project_id"],
            projects["p6"],
        )

        status, finance = self.call("GET", "/finance")
        self.show("GET /finance (round 2 recalculating)", status, finance)
        self.expect("open stays v2", finance["open_version"], 2)
        self.expect("suspended == [p6]", finance["suspended_projects"], [projects["p6"]])

        status, body = self.call(
            "POST", f"/projects/{projects['p6']}/claim", {"version": 2}
        )
        self.show("POST /projects/p6/claim v2 (suspended, rejected)", status, body)
        self.expect("p6 paused", (status, body.get("error")), (409, "project_suspended"))

        # --- 补捐 during round 2: existing donor d2 adds 50 to p6 ---
        status, body = self.call(
            "POST",
            "/donations",
            {"donor_id": donors["d2"], "project_id": projects["p6"], "amount": 50},
        )
        self.show("POST /donations d2->p6 50 (补捐 mid-recalc)", status, body)
        self.expect("round2 donation status", status, 201)

        # --- 领款 during round 2: p7 claims the current open v2 ---
        status, body = self.call(
            "POST", f"/projects/{projects['p7']}/claim", {"version": 2}
        )
        self.show("POST /projects/p7/claim v2 (领款 mid-recalc)", status, body)
        self.expect("p7 window claim status", status, 201)
        self.expect("p7 window claim amount", body["amount"], V2_EXPECTED["p7"])
        receipts["p7"] = body["id"]

        # ------------------------------------------------------------------ v3
        status, pub3 = self.call("POST", "/publications")
        self.show("POST /publications (v3, incremental)", status, pub3)
        self.expect("v3 status", status, 201)
        self.expect("v3 version", pub3["version"], 3)
        self.expect("v3 available", pub3["available"], V3_AVAILABLE)
        self.expect("v3 retained", pub3["retained"], 0)
        v3_amounts = {a["project_id"]: a["amount"] for a in pub3["allocations"]}
        self.expect(
            "v3 allocations",
            {name: v3_amounts[projects[name]] for name in V3_EXPECTED},
            V3_EXPECTED,
        )
        v3_weights = {a["project_id"]: a["weight"] for a in pub3["allocations"]}
        self.expect(
            "v3 weights",
            {name: v3_weights[projects[name]] for name in V3_WEIGHTS},
            V3_WEIGHTS,
        )
        self.expect(
            "v3 eligible order",
            [a["project_id"] for a in pub3["allocations"]],
            [projects[n] for n in V3_ORDER],
        )
        agg3 = pub3.get("aggregation", {})
        self.expect("v3 aggregation kind", agg3.get("kind"), "incremental")
        self.expect("v3 changes applied", agg3.get("changes_applied"), 2)
        self.expect("v3 combos reread", agg3.get("combos_reread"), 2)
        self.expect("v3 detail rows reread", agg3.get("detail_rows_reread"), 2)
        self.expect(
            "v3 changed combos",
            sorted(agg3.get("combos", [])),
            sorted([f"{projects['p6']}:{donors['d3']}", f"{projects['p6']}:{donors['d2']}"]),
        )

        for name in ("p6", "p8"):
            status, body = self.call(
                "POST", f"/projects/{projects[name]}/claim", {"version": 3}
            )
            self.show(f"POST /projects/{name}/claim v3", status, body)
            self.expect(f"claim {name} v3 status", status, 201)
            receipts[name] = body["id"]

        # Replay an original-version claim: same receipt, 200 + replayed.
        status, body = self.call(
            "POST", f"/projects/{projects['p1']}/claim", {"version": 1}
        )
        self.show("POST /projects/p1/claim v1 (replay)", status, body)
        self.expect("p1 replay status", status, 200)
        self.expect("p1 replay id", body["id"], receipts["p1"])
        self.expect("p1 replay flag", body["replayed"], True)

        status, body = self.call(
            "POST", f"/projects/{projects['p7']}/claim", {"version": 2}
        )
        self.show("POST /projects/p7/claim v2 (replay)", status, body)
        self.expect("p7 replay status", status, 200)
        self.expect("p7 replay id", body["id"], receipts["p7"])
        self.expect("p7 replay flag", body["replayed"], True)

        # p6 carrying the closed v2 after v3 is a stale request.
        status, body = self.call(
            "POST", f"/projects/{projects['p6']}/claim", {"version": 2}
        )
        self.show("POST /projects/p6/claim v2 (now stale)", status, body)
        self.expect("p6 stale status", status, 409)
        self.expect("p6 stale error", body.get("error"), "stale_version")

        status, stats = self.call("GET", "/aggregation/stats")
        self.show("GET /aggregation/stats (final)", status, stats)
        self.expect("final full scans", stats.get("full_scans"), 1)
        self.expect("final incremental runs", stats.get("incremental_runs"), 2)
        self.expect("final checkpoint", stats.get("checkpoint"), SEED_ROW_COUNT + 4)
        self.expect("final pending", stats.get("changes_pending"), 0)
        self.expect("final run count", len(stats.get("runs", [])), 3)

        status, finance = self.call("GET", "/finance")
        self.show("GET /finance (final)", status, finance)
        self.expect("all budget paid", finance["paid"], BUDGET)
        self.expect("nothing unspent", finance["unspent"], 0)
        self.expect("recalculation finished", finance["recalculation_active"], False)
        self.expect("no suspended", finance["suspended_projects"], [])
        self.expect("open version is v3", finance["open_version"], 3)

        if self.failures:
            print("\nDEMO RECALC ASSERTIONS FAILED:")
            for failure in self.failures:
                print(f"  - {failure}")
            return 1
        print(
            "\nDEMO RECALC OK: incremental aggregation (full -> 2 combo-scoped "
            "refreshes), mid-recalc donation + claims all accounted, "
            "budget fully settled."
        )
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base", default=os.environ.get("DEMO_BASE", "http://127.0.0.1:8000")
    )
    args = parser.parse_args()
    sys.exit(RecalcDemo(args.base).run())
