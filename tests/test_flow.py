"""Tests for matching arithmetic and the full claim/recalculation workflow."""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app import matching
from app.main import app


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    os.unlink(path)
    main_module.DB_PATH = path
    with TestClient(app) as c:
        yield c
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(path + suffix)
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------- #
# Pure arithmetic
# --------------------------------------------------------------------------- #


def test_donor_value_rounds_down():
    assert matching.donor_value(1) == 1000
    assert matching.donor_value(4) == 2000
    assert matching.donor_value(170) == 13038  # sqrt(170,000,000) = 13038.4...


def test_single_donor_has_zero_weight():
    assert matching.project_weight({"a": 100}) == 0


def test_pairwise_weight():
    # 120 -> 10954, 50 -> 7071; values are never squared, only cross-multiplied.
    assert matching.project_weight({"a": 120, "b": 50}) == 10954 * 7071


def test_floor_then_remainder_topup():
    weights = {
        1: 92191698,
        2: 28280928,
        3: 258517000,
        4: 26453292,
        5: 42419365,
    }
    alloc, retained = matching.allocate(weights, 1_000_000)
    assert sum(alloc.values()) + retained == 1_000_000
    assert retained == 0
    # Every allocation is within one token of its exact share.
    total = sum(weights.values())
    for pid, amount in alloc.items():
        exact = weights[pid] / total * 1_000_000
        assert abs(amount - exact) <= 1


def test_zero_weight_retains_budget():
    assert matching.allocate({}, 500) == ({}, 500)
    assert matching.allocate({1: 0, 2: 0}, 500) == ({}, 500)


def test_tie_breaks_by_project_number():
    # Equal weights and equal remainders: the lower project id is topped up.
    alloc, retained = matching.allocate({7: 5, 3: 5}, 1)
    assert alloc == {3: 1, 7: 0}
    assert retained == 0


# --------------------------------------------------------------------------- #
# End-to-end workflow
# --------------------------------------------------------------------------- #

DEMO = {
    # project: [(donor, amount), ...]
    "p1": [("d1", 120), ("d1", 50), ("d2", 50)],  # d1 total 170 before sqrt
    "p2": [("d2", 80), ("d3", 10)],
    "p3": [("d3", 40), ("d1", 20), ("d4", 70)],  # the 20 is revoked later
    "p4": [("d4", 10), ("d3", 70)],
    "p5": [("d2", 60), ("d4", 30)],
    "p6": [("d2", 90), ("d4", 15), ("d3", 5)],
    "p7": [("d3", 30), ("d4", 60), ("d1", 10)],
}


def _seed(client):
    donors = {
        name: client.post("/donors", json={"name": name}).json()["id"]
        for name in ("d1", "d2", "d3", "d4")
    }
    projects = {
        name: client.post("/projects", json={"name": name}).json()["id"]
        for name in DEMO
    }
    ids: dict[str, list[int]] = {}
    for project_name, entries in DEMO.items():
        pid = projects[project_name]
        ids[project_name] = []
        for donor_name, amount in entries:
            donor_id = donors[donor_name]
            ids[project_name].append(
                client.post(
                    "/donations",
                    json={"donor_id": donor_id, "project_id": pid, "amount": amount},
                ).json()["id"]
            )
    client.post("/budget", json={"amount": 1_000_000})
    return projects, ids


def test_full_flow_pause_and_recalculate(client):
    projects, donation_ids = _seed(client)
    p1, p2, p3, p4, p5, p6, p7 = (projects[n] for n in DEMO)

    pub1 = client.post("/publications").json()
    assert pub1["version"] == 1
    assert pub1["allocated"] == 1_000_000
    amounts = {a["project_id"]: a["amount"] for a in pub1["allocations"]}
    assert amounts == {
        p1: 200954,
        p2: 61645,
        p3: 258517,
        p4: 57661,
        p5: 92463,
        p6: 145167,
        p7: 183593,
    }

    # p1, p2, p4 and p5 are paid before any revocation.
    for pid in (p1, p2, p4, p5):
        resp = client.post(f"/projects/{pid}/claim", json={"version": 1})
        assert resp.status_code == 201, resp.text

    # Finance revokes the single 20-token donation from d1 to p3.
    revoked_donation = donation_ids["p3"][1]
    revocation = client.post(f"/donations/{revoked_donation}/revoke")
    assert revocation.status_code == 200
    assert revocation.json()["recalculation"]["active"] is True

    finance = client.get("/finance").json()
    assert finance["recalculation_active"] is True
    assert finance["open_version"] == 1
    assert finance["suspended_projects"] == [p3]
    assert client.get(f"/projects/{p3}").json()["suspended"] is True

    # p3 is paused while its weight is recomputed.
    blocked = client.post(f"/projects/{p3}/claim", json={"version": 1})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "project_suspended"

    # Other projects keep claiming normally against the original publication.
    p6_claim = client.post(f"/projects/{p6}/claim", json={"version": 1})
    assert p6_claim.status_code == 201

    # New publication: only unspent budget, only never-paid projects, new weights.
    pub2 = client.post("/publications").json()
    assert pub2["version"] == 2
    assert pub2["available"] == 442110
    assert [a["project_id"] for a in pub2["allocations"]] == [p3, p7]
    assert pub2["allocations"][0]["weight"] == 52906584
    assert pub2["allocations"][1]["weight"] == 84227329
    assert pub2["allocations"][0]["amount"] == 170567
    assert pub2["allocations"][1]["amount"] == 271543
    assert pub2["retained"] == 0
    assert pub2["allocated"] == pub2["available"]
    assert client.get(f"/projects/{p3}").json()["suspended"] is False

    assert client.post(f"/projects/{p3}/claim", json={"version": 2}).status_code == 201
    assert client.post(f"/projects/{p7}/claim", json={"version": 2}).status_code == 201

    # Every token of the budget is accounted for.
    finance = client.get("/finance").json()
    assert finance["paid"] == 1_000_000
    assert finance["unspent"] == 0
    assert finance["recalculation_active"] is False


def test_idempotent_replay_and_stale_requests(client):
    projects, donation_ids = _seed(client)
    p1, p3, p4 = projects["p1"], projects["p3"], projects["p4"]
    client.post("/publications")
    first = client.post(f"/projects/{p1}/claim", json={"version": 1})
    assert first.status_code == 201
    replay = client.post(f"/projects/{p1}/claim", json={"version": 1})
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["amount"] == first.json()["amount"]

    # A version that never existed is a stale request.
    stale = client.post(f"/projects/{p3}/claim", json={"version": 9})
    assert stale.status_code == 409
    assert stale.json()["error"] == "stale_version"

    # After a revocation, replaying p1's completed claim still returns the
    # original receipt even though p1's weight has changed.
    client.post(f"/donations/{donation_ids['p3'][1]}/revoke")
    again = client.post(f"/projects/{p1}/claim", json={"version": 1})
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["replayed"] is True

    # p4 is still unpaid; it may claim on the original open publication.
    assert client.post(f"/projects/{p4}/claim", json={"version": 1}).status_code == 201


def test_revoke_blocked_after_payment(client):
    projects, donation_ids = _seed(client)
    p1 = projects["p1"]
    client.post("/publications")
    client.post(f"/projects/{p1}/claim", json={"version": 1})
    resp = client.post(f"/donations/{donation_ids['p1'][0]}/revoke")
    assert resp.status_code == 409
    assert resp.json()["error"] == "project_already_paid"


def test_second_publication_spends_unspent_only(client):
    projects, donation_ids = _seed(client)
    p3 = projects["p3"]
    client.post("/publications")
    client.post(f"/donations/{donation_ids['p3'][1]}/revoke")
    pub2 = client.post("/publications").json()
    eligible = {a["project_id"] for a in pub2["allocations"]}
    # Nobody had claimed before v2, so every project is still eligible; the
    # suspended p3 is included with its post-revocation weight.
    assert eligible == set(projects.values())
    # No receipt was issued before v2, so the full budget is still available.
    assert pub2["available"] == 1_000_000
    assert sum(a["amount"] for a in pub2["allocations"]) + pub2["retained"] == 1_000_000
    assert (
        next(a["weight"] for a in pub2["allocations"] if a["project_id"] == projects["p1"])
        == 92191698
    )


def test_zero_weight_publication_retains_budget(client):
    p = client.post("/projects", json={"name": "solo"}).json()["id"]
    d = client.post("/donors", json={"name": "only"}).json()["id"]
    client.post("/donations", json={"donor_id": d, "project_id": p, "amount": 10})
    client.post("/budget", json={"amount": 500})
    pub = client.post("/publications").json()
    assert pub["total_weight"] == 0
    assert pub["allocated"] == 0
    assert pub["retained"] == 500
    assert client.post(f"/projects/{p}/claim", json={"version": 1}).status_code == 409


def test_integer_only_validation(client):
    client.post("/donors", json={"name": "d"})
    client.post("/projects", json={"name": "p"})
    for amount in (1.5, 0, -3):
        resp = client.post(
            "/donations", json={"donor_id": 1, "project_id": 1, "amount": amount}
        )
        assert resp.status_code == 422
    assert client.post("/budget", json={"amount": -1}).status_code == 422
    assert client.post("/budget", json={"amount": 3.2}).status_code == 422


def test_revoke_unknown_donation(client):
    _seed(client)
    resp = client.post("/donations/999999/revoke")
    assert resp.status_code == 404
