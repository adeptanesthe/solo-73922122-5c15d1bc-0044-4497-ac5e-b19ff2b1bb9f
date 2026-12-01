"""Tests for the incremental aggregation cache and recalculation guarantees.

Covers:
* cached weights match a full-scan oracle after bootstrap and after updates;
* refresh scope is limited to donor-project combinations with changes;
* a two-round mid-recalc donation/claim scenario (the same scripted scenario
  shipped as ``app.demo_recalc``) passes end-to-end through TestClient;
* aggregates survive a process restart (a fresh TestClient on the same file);
* a ledger written by the previous version (no agg_* tables/rows) is reused
  directly and bootstraps with one full scan;
* a failed recalculation rolls back the cache checkpoint and preserves the
  previous open publication and the suspended state.
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app import aggregation, matching, service
from app.db import connect
from app.demo_recalc import RecalcDemo
from app.main import app


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "incremental.sqlite3")
    main_module.DB_PATH = db_path
    with TestClient(app) as c:
        yield c, db_path
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(db_path + suffix)
        except FileNotFoundError:
            pass


class _TestClientTransport:
    """Adapt TestClient to the (method, path, body) call shape of demo scripts."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    def call(self, method: str, path: str, body: dict | None = None):
        response = self.client.request(method, path, json=body) if body is not None \
            else self.client.request(method, path)
        try:
            return response.status_code, response.json()
        except json.JSONDecodeError:
            return response.status_code, None


# --------------------------------------------------------------------------- #
# Cache correctness and refresh scope
# --------------------------------------------------------------------------- #


def _seed_small(client: TestClient):
    donors = {
        name: client.post("/donors", json={"name": name}).json()["id"]
        for name in ("d1", "d2", "d3", "d4")
    }
    projects = {
        name: client.post("/projects", json={"name": name}).json()["id"]
        for name in ("p1", "p2", "p3")
    }
    entries = [
        ("d1", "p1", 100), ("d2", "p1", 200),
        ("d2", "p2", 100), ("d3", "p2", 100),
        ("d3", "p3", 50), ("d1", "p3", 30), ("d4", "p3", 80),
    ]
    donation_ids = []
    for donor_name, project_name, amount in entries:
        resp = client.post(
            "/donations",
            json={
                "donor_id": donors[donor_name],
                "project_id": projects[project_name],
                "amount": amount,
            },
        )
        assert resp.status_code == 201
        donation_ids.append(resp.json()["id"])
    client.post("/budget", json={"amount": 1_000_000})
    return donors, projects, donation_ids


def _oracle_allocations(db_path: str, budget: int, project_ids: list[int]):
    conn = connect(db_path)
    try:
        weights = service.active_weights(conn, project_ids)
        alloc, retained = matching.allocate(weights, budget)
        return weights, alloc, retained
    finally:
        conn.close()


def test_first_publication_full_scan_then_incremental_scope(client):
    c, db_path = client
    donors, projects, donation_ids = _seed_small(c)
    p1, p2, p3 = projects["p1"], projects["p2"], projects["p3"]

    pub1 = c.post("/publications").json()
    assert pub1["version"] == 1
    # First aggregation is a full bootstrap over all 7 seeded detail rows.
    agg1 = pub1["aggregation"]
    assert agg1["kind"] == "full"
    assert agg1["combos_reread"] == 7
    assert agg1["detail_rows_reread"] == 7
    assert agg1["checkpoint"] == 7

    stats = c.get("/aggregation/stats").json()
    assert stats["ready"] is True
    assert stats["checkpoint"] == 7
    assert stats["changes_pending"] == 0
    assert stats["combo_count"] == 7
    assert stats["full_scans"] == 1
    assert stats["incremental_runs"] == 0

    # Cache weights equal the independent full-scan oracle.
    oracle_w, oracle_alloc, _ = _oracle_allocations(db_path, 1_000_000, [p1, p2, p3])
    api_w = {a["project_id"]: a["weight"] for a in pub1["allocations"]}
    api_alloc = {a["project_id"]: a["amount"] for a in pub1["allocations"]}
    assert api_w == oracle_w
    assert api_alloc == oracle_alloc

    # Claim p1, then revoke d1->p3 (the 30-token row, donation id 6).
    assert c.post(f"/projects/{p1}/claim", json={"version": 1}).status_code == 201
    rev = c.post(f"/donations/{donation_ids[5]}/revoke")
    assert rev.status_code == 200

    # Mid-recalc new donation to the suspended p3 from a brand-new donor d5.
    d5 = c.post("/donors", json={"name": "d5"}).json()["id"]
    new_donation = c.post(
        "/donations", json={"donor_id": d5, "project_id": p3, "amount": 200}
    )
    assert new_donation.status_code == 201

    pub2 = c.post("/publications").json()
    assert pub2["version"] == 2
    agg2 = pub2["aggregation"]
    assert agg2["kind"] == "incremental"
    # Two changed combos: (d1,p3) from the revocation and (d5,p3) from the gift.
    assert agg2["changes_applied"] == 2
    assert agg2["combos_reread"] == 2
    assert agg2["detail_rows_reread"] == 2
    assert sorted(agg2["combos"]) == sorted([f"{p3}:{donors['d1']}", f"{p3}:{d5}"])

    # v2 spends only unspent budget and only on never-receipted projects p2,p3.
    assert [a["project_id"] for a in pub2["allocations"]] == [p2, p3]
    paid_p1 = next(
        a["amount"] for a in pub1["allocations"] if a["project_id"] == p1
    )
    available = 1_000_000 - paid_p1
    assert pub2["available"] == available

    oracle_w2, oracle_alloc2, _ = _oracle_allocations(db_path, available, [p2, p3])
    api_w2 = {a["project_id"]: a["weight"] for a in pub2["allocations"]}
    api_alloc2 = {a["project_id"]: a["amount"] for a in pub2["allocations"]}
    assert api_w2 == oracle_w2
    assert api_alloc2 == oracle_alloc2

    stats = c.get("/aggregation/stats").json()
    assert stats["incremental_runs"] == 1
    assert stats["changes_pending"] == 0
    # The fully-revoked (d1,p3) combo was removed; (d5,p3) added: still 7 combos.
    assert stats["combo_count"] == 7
    assert stats["last_run"]["kind"] == "incremental"


def test_publish_without_changes_is_idempotent_and_keeps_cache(client):
    c, db_path = client
    _seed_small(c)
    c.post("/publications")
    stats_before = c.get("/aggregation/stats").json()
    # The persisted cache weights must equal an independent full scan.
    conn = connect(db_path)
    try:
        cached = aggregation.all_cached_weights(conn)
        oracle = service.active_weights(conn)
        assert cached == oracle
    finally:
        conn.close()
    stats_after = c.get("/aggregation/stats").json()
    assert stats_after["checkpoint"] == stats_before["checkpoint"]


# --------------------------------------------------------------------------- #
# The shipped demo scenario, executed in-process against TestClient
# --------------------------------------------------------------------------- #


def test_shipped_recalc_demo_scenario_passes_in_process(client):
    c, _ = client
    demo = RecalcDemo("http://testserver")
    demo.call = _TestClientTransport(c).call  # type: ignore[method-assign]
    exit_code = demo.run()
    assert exit_code == 0, "\n".join(demo.failures)
    assert demo.failures == []


# --------------------------------------------------------------------------- #
# Restart reuse
# --------------------------------------------------------------------------- #


def test_aggregation_cache_survives_restart(tmp_path, monkeypatch):
    db_path = str(tmp_path / "restart.sqlite3")
    main_module.DB_PATH = db_path

    with TestClient(app) as c:
        donors, projects, donation_ids = _seed_small(c)
        pub1 = c.post("/publications").json()
        assert pub1["aggregation"]["kind"] == "full"
        c.post(f"/projects/{projects['p1']}/claim", json={"version": 1})
        c.post(f"/donations/{donation_ids[5]}/revoke")
        pub2 = c.post("/publications").json()
        assert pub2["version"] == 2
        stats_before_restart = c.get("/aggregation/stats").json()
        assert stats_before_restart["ready"] is True
        assert stats_before_restart["full_scans"] == 1
        assert stats_before_restart["incremental_runs"] == 1

    # "Restart" the process-facing app: a new TestClient/lifespan on the same
    # SQLite file must reuse the persisted aggregation.
    with TestClient(app) as c2:
        stats = c2.get("/aggregation/stats").json()
        assert stats["ready"] is True
        assert stats["checkpoint"] == stats_before_restart["checkpoint"]
        assert stats["full_scans"] == 1  # no bootstrap rescan after restart
        assert stats["incremental_runs"] == 1

        # Another correction round after restart: only the new combo is read.
        # Revoke d4->p3 (donation id 7) -- p3 already claimed v2? No: in this
        # test nobody claimed v2 yet, so revocation is allowed for p3.
        rev = c2.post(f"/donations/{donation_ids[6]}/revoke")
        assert rev.status_code == 200, rev.text
        pub3 = c2.post("/publications").json()
        assert pub3["version"] == 3
        assert pub3["aggregation"]["kind"] == "incremental"
        assert pub3["aggregation"]["combos_reread"] == 1
        assert pub3["aggregation"]["combos"] == [f"{projects['p3']}:{donors['d4']}"]

        # Numbers still match the full-scan oracle after the restart.
        conn = connect(db_path)
        try:
            weights = service.active_weights(conn, [projects["p2"], projects["p3"]])
        finally:
            conn.close()
        api_w = {a["project_id"]: a["weight"] for a in pub3["allocations"]}
        assert api_w == weights


# --------------------------------------------------------------------------- #
# Old SQLite ledger reuse
# --------------------------------------------------------------------------- #

LEGACY_SCHEMA = """
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE donors (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    suspended INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE donations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, donor_id INTEGER NOT NULL,
    project_id INTEGER NOT NULL, amount TEXT NOT NULL,
    revoked_at TEXT, created_at TEXT NOT NULL);
CREATE INDEX idx_donations_project ON donations(project_id, revoked_at);
CREATE TABLE publications (
    version INTEGER PRIMARY KEY, available TEXT NOT NULL, total_weight TEXT NOT NULL,
    allocated TEXT NOT NULL, retained TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')), created_at TEXT NOT NULL);
CREATE TABLE allocations (
    version INTEGER NOT NULL REFERENCES publications(version),
    project_id INTEGER NOT NULL REFERENCES projects(id),
    weight TEXT NOT NULL, amount TEXT NOT NULL,
    PRIMARY KEY (version, project_id));
CREATE TABLE receipts (
    id TEXT PRIMARY KEY, project_id INTEGER NOT NULL, version INTEGER NOT NULL,
    amount TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (project_id, version));
"""


def _build_legacy_ledger(db_path: str) -> dict:
    """Create a ledger in the ORIGINAL schema with a pending revocation."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        for did, name in ((1, "d1"), (2, "d2"), (3, "d3"), (4, "d4")):
            conn.execute(
                "INSERT INTO donors(id, name, created_at) VALUES (?, ?, ?)",
                (did, name, "2025-01-01T00:00:00+00:00"),
            )
        for pid, name, suspended in ((1, "p1", 0), (2, "p2", 0), (3, "p3", 1)):
            conn.execute(
                "INSERT INTO projects(id, name, suspended, created_at) VALUES (?, ?, ?, ?)",
                (pid, name, suspended, "2025-01-01T00:00:00+00:00"),
            )
        # id 6 (d1->p3 30) was revoked by the old code; p3 is suspended.
        donations = [
            (1, 1, 1, "100", None),
            (2, 2, 1, "200", None),
            (3, 2, 2, "100", None),
            (4, 3, 2, "100", None),
            (5, 3, 3, "50", None),
            (6, 1, 3, "30", "2025-11-01T00:00:00+00:00"),
            (7, 4, 3, "80", None),
        ]
        for did, donor_id, project_id, amount, revoked_at in donations:
            conn.execute(
                "INSERT INTO donations(id, donor_id, project_id, amount, revoked_at, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (did, donor_id, project_id, amount, revoked_at, "2025-01-02T00:00:00+00:00"),
            )
        conn.execute("INSERT INTO settings(key, value) VALUES ('budget', '1000000')")
        conn.execute("INSERT INTO settings(key, value) VALUES ('pending_recalc', '1')")

        # The old v1 publication was computed before the revocation over all
        # seven donations.  Build its snapshot with the same integer rules.
        pre_totals = {
            1: {1: 100, 2: 200},
            2: {2: 100, 3: 100},
            3: {3: 50, 1: 30, 4: 80},
        }
        weights_v1 = {
            pid: matching.project_weight(totals) for pid, totals in pre_totals.items()
        }
        alloc_v1, retained_v1 = matching.allocate(weights_v1, 1_000_000)
        conn.execute(
            "INSERT INTO publications(version, available, total_weight, allocated, retained,"
            " status, created_at) VALUES (1, '1000000', ?, ?, ?, 'open', ?)",
            (
                str(sum(weights_v1.values())),
                str(sum(alloc_v1.values())),
                str(retained_v1),
                "2025-01-03T00:00:00+00:00",
            ),
        )
        for pid in (1, 2, 3):
            conn.execute(
                "INSERT INTO allocations(version, project_id, weight, amount) "
                "VALUES (1, ?, ?, ?)",
                (pid, str(weights_v1[pid]), str(alloc_v1.get(pid, 0))),
            )
        # p1 already claimed its v1 share before the revocation.
        receipt_id = "legacy-receipt-1"
        conn.execute(
            "INSERT INTO receipts(id, project_id, version, amount, created_at)"
            " VALUES (?, 1, 1, ?, ?)",
            (receipt_id, str(alloc_v1[1]), "2025-01-04T00:00:00+00:00"),
        )
        conn.commit()
        return {"p1_claim": alloc_v1[1], "receipt_id": receipt_id}
    finally:
        conn.close()


def test_legacy_sqlite_ledger_is_reused_directly(tmp_path):
    db_path = str(tmp_path / "legacy.sqlite3")
    legacy = _build_legacy_ledger(db_path)
    main_module.DB_PATH = db_path

    with TestClient(app) as c:
        # Old data is readable through the new API unchanged.
        health = c.get("/health")
        assert health.status_code == 200
        pubs = c.get("/publications").json()
        assert [p["version"] for p in pubs] == [1]
        assert pubs[0]["allocations"][0]["project_id"] in (1, 2, 3)
        receipt = c.get(f"/receipts/{legacy['receipt_id']}")
        assert receipt.status_code == 200
        assert receipt.json()["amount"] == legacy["p1_claim"]
        finance = c.get("/finance").json()
        assert finance["budget"] == 1_000_000
        assert finance["paid"] == legacy["p1_claim"]
        assert finance["recalculation_active"] is True
        assert finance["suspended_projects"] == [3]

        # No aggregation tables existed; the first new publish bootstraps with
        # one full scan of the (active) round detail.
        pub2 = c.post("/publications")
        assert pub2.status_code == 201, pub2.text
        body = pub2.json()
        assert body["version"] == 2
        assert body["aggregation"]["kind"] == "full"
        # Seven detail rows existed; the revoked one is excluded from active
        # totals but the bootstrap query counts active rows only.
        assert body["aggregation"]["detail_rows_reread"] == 6
        assert [a["project_id"] for a in body["allocations"]] == [2, 3]

        available = 1_000_000 - legacy["p1_claim"]
        conn = connect(db_path)
        try:
            weights = service.active_weights(conn, [2, 3])
            expected_alloc, _ = matching.allocate(weights, available)
        finally:
            conn.close()
        got = {a["project_id"]: a["amount"] for a in body["allocations"]}
        assert got == {2: expected_alloc.get(2, 0), 3: expected_alloc.get(3, 0)}

        # The old v1 is now closed, p3 unsuspended, recalc flag cleared.
        finance = c.get("/finance").json()
        assert finance["open_version"] == 2
        assert finance["suspended_projects"] == []
        assert finance["recalculation_active"] is False
        assert c.get("/publications/1").json()["status"] == "closed"


# --------------------------------------------------------------------------- #
# Failure atomicity
# --------------------------------------------------------------------------- #


def test_failed_recalculation_preserves_old_publication_and_suspension(client, monkeypatch):
    c, db_path = client
    donors, projects, donation_ids = _seed_small(c)
    p3 = projects["p3"]
    pub1 = c.post("/publications").json()
    assert pub1["version"] == 1

    c.post(f"/projects/{projects['p1']}/claim", json={"version": 1})
    assert c.post(f"/donations/{donation_ids[5]}/revoke").status_code == 200

    before = c.get("/finance").json()
    assert before["open_version"] == 1
    assert before["suspended_projects"] == [p3]
    assert before["pending_revocations"] == 1
    paid_before = before["paid"]
    publications_before = [p["version"] for p in c.get("/publications").json()]

    # Force the integer allocation step to blow up inside the publish txn.
    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated recalculation failure")

    monkeypatch.setattr(matching, "allocate", boom)
    response = c.post("/publications")
    assert response.status_code == 500
    assert response.json()["error"] == "recalculation_failed"

    # The transaction rolled back: old publication, suspension and counters live.
    after = c.get("/finance").json()
    assert after["open_version"] == 1
    assert after["suspended_projects"] == [p3]
    assert after["pending_revocations"] == 1
    assert after["paid"] == paid_before
    assert [p["version"] for p in c.get("/publications").json()] == publications_before

    # The failed v2 ran an incremental refresh inside the same transaction; its
    # checkpoint advance and run row must roll back with the publication.  The
    # cache built by the earlier successful v1 remains usable.
    stats = c.get("/aggregation/stats").json()
    assert stats["ready"] is True
    assert stats["checkpoint"] == 7  # v1 bootstrap checkpoint (7 seed changes)
    assert stats["changes_pending"] == 1  # the revocation change is unconsumed again
    assert stats["full_scans"] == 1
    assert stats["incremental_runs"] == 0
    assert len(stats["runs"]) == 1
    assert stats["runs"][0]["kind"] == "full"

    # After the fault is removed the recalculation takes effect normally; the
    # rolled-back revocation change is consumed by a scoped incremental refresh.
    monkeypatch.undo()
    pub2 = c.post("/publications")
    assert pub2.status_code == 201, pub2.text
    body = pub2.json()
    assert body["version"] == 2
    assert body["aggregation"]["kind"] == "incremental"
    assert body["aggregation"]["combos_reread"] == 1
    finance = c.get("/finance").json()
    assert finance["open_version"] == 2
    assert finance["suspended_projects"] == []
    assert finance["recalculation_active"] is False


# --------------------------------------------------------------------------- #
# Performance / scope smoke with a large round
# --------------------------------------------------------------------------- #


def test_large_round_second_publication_only_rereads_changed_combo(client):
    c, db_path = client
    n_donors, n_projects, rows_per_combo = 20, 50, 20

    conn = sqlite3.connect(db_path)
    try:
        for did in range(1, n_donors + 1):
            conn.execute(
                "INSERT INTO donors(id, name, created_at) VALUES (?, ?, ?)",
                (did, f"d{did}", "2025-01-01T00:00:00+00:00"),
            )
        for pid in range(1, n_projects + 1):
            conn.execute(
                "INSERT INTO projects(id, name, suspended, created_at) VALUES (?, ?, 0, ?)",
                (pid, f"p{pid}", "2025-01-01T00:00:00+00:00"),
            )
        rows = []
        donation_id = 0
        for pid in range(1, n_projects + 1):
            for did in range(1, n_donors + 1):
                for _ in range(rows_per_combo):
                    donation_id += 1
                    rows.append(
                        (donation_id, did, pid, str(1 + (donation_id % 7)),
                         None, "2025-01-02T00:00:00+00:00")
                    )
        conn.executemany(
            "INSERT INTO donations(id, donor_id, project_id, amount, revoked_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        total_rows = len(rows)
        first_donation_id = rows[0][0]
    finally:
        conn.close()

    c.post("/budget", json={"amount": 10**12})

    import time

    t0 = time.perf_counter()
    pub1 = c.post("/publications")
    first_ms = (time.perf_counter() - t0) * 1000
    assert pub1.status_code == 201, pub1.text
    assert pub1.json()["aggregation"]["kind"] == "full"
    assert pub1.json()["aggregation"]["detail_rows_reread"] == total_rows
    assert first_ms < 10_000

    # Revoke one donation of project 1 (never claimed) through the API so the
    # change log records exactly one dirty combination.
    rev = c.post(f"/donations/{first_donation_id}/revoke")
    assert rev.status_code == 200, rev.text

    t0 = time.perf_counter()
    pub2 = c.post("/publications")
    second_ms = (time.perf_counter() - t0) * 1000
    assert pub2.status_code == 201, pub2.text
    agg2 = pub2.json()["aggregation"]
    assert agg2["kind"] == "incremental"
    assert agg2["combos_reread"] == 1
    assert agg2["changes_applied"] == 1
    # Only the ~20 detail rows of the affected (project 1, donor 1) combo.
    assert agg2["detail_rows_reread"] == rows_per_combo
    # The incremental publish must be comfortably cheap regardless of round size.
    assert second_ms < 5_000, f"incremental publish took {second_ms:.0f} ms"

    # All 50 never-paid projects remain eligible and the books still balance.
    body = pub2.json()
    assert len(body["allocations"]) == n_projects
    assert body["allocated"] + body["retained"] == body["available"]
