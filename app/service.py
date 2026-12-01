"""Domain services for donations, publications, claims and revocations."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import aggregation, matching
from .db import connect

VERSION_1 = 1


class DomainError(Exception):
    """A business-rule failure that maps to an HTTP error response."""

    def __init__(self, code: str, message: str, status: int = 409) -> None:
        self.code = code
        self.message = message
        self.status = status
        super().__init__(message)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _i(value: str | int | None) -> int | None:
    return None if value is None else int(value)


@contextmanager
def write_txn(conn) -> Iterator[Any]:
    """Serialise a mutation with an immediate write lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def _set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# --------------------------------------------------------------------------- #
# Creation endpoints
# --------------------------------------------------------------------------- #


def create_donor(conn, name: str) -> dict[str, Any]:
    name = name.strip()
    if not name:
        raise DomainError("invalid_name", "donor name must not be blank", 422)
    with write_txn(conn):
        cur = conn.execute(
            "INSERT INTO donors(name, created_at) VALUES (?, ?)", (name, now_iso())
        )
        donor_id = cur.lastrowid
    return {"id": donor_id, "name": name}


def create_project(conn, name: str) -> dict[str, Any]:
    name = name.strip()
    if not name:
        raise DomainError("invalid_name", "project name must not be blank", 422)
    with write_txn(conn):
        cur = conn.execute(
            "INSERT INTO projects(name, created_at) VALUES (?, ?)", (name, now_iso())
        )
        project_id = cur.lastrowid
    return {"id": project_id, "name": name, "suspended": False}


def create_donation(conn, donor_id: int, project_id: int, amount: int) -> dict[str, Any]:
    if amount <= 0:
        raise DomainError("invalid_amount", "amount must be a positive integer", 422)
    with write_txn(conn):
        if conn.execute("SELECT 1 FROM donors WHERE id = ?", (donor_id,)).fetchone() is None:
            raise DomainError("donor_not_found", f"donor {donor_id} does not exist", 404)
        if conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
            raise DomainError("project_not_found", f"project {project_id} does not exist", 404)
        created = now_iso()
        cur = conn.execute(
            "INSERT INTO donations(donor_id, project_id, amount, created_at) "
            "VALUES (?, ?, ?, ?)",
            (donor_id, project_id, str(amount), created),
        )
        donation_id = cur.lastrowid
        # Mark the (donor, project) combination dirty for the next aggregation.
        aggregation.record_change(
            conn, donor_id, project_id, "donation", amount
        )
    return {
        "id": donation_id,
        "donor_id": donor_id,
        "project_id": project_id,
        "amount": amount,
        "created_at": created,
        "revoked": False,
    }


def set_budget(conn, amount: int) -> dict[str, Any]:
    if amount < 0:
        raise DomainError("invalid_budget", "budget must be a non-negative integer", 422)
    with write_txn(conn):
        if _get_setting(conn, "budget") is not None:
            raise DomainError("budget_already_set", "budget has already been set")
        _set_setting(conn, "budget", str(amount))
    return {"budget": amount}


# --------------------------------------------------------------------------- #
# Weight / publication computation
# --------------------------------------------------------------------------- #


def active_weights(conn, project_ids: list[int] | None = None) -> dict[int, int]:
    """Post-revocation weights computed by a FULL scan of active donations.

    This is the reference oracle kept for audits and tests.  The publish hot
    path no longer calls it: it uses the persisted incremental cache built by
    :mod:`app.aggregation` (first refresh full-scans, later refreshes only
    re-read changed donor-project combinations).

    Donations of the same donor to the same project are summed first, then
    converted to floor(sqrt(total * 10^6)); the weight is the sum of products
    over unordered pairs of distinct donors.
    """
    rows = conn.execute(
        "SELECT project_id, donor_id, amount FROM donations "
        "WHERE revoked_at IS NULL"
    ).fetchall()
    totals: dict[int, dict[int, int]] = {}
    for row in rows:
        if project_ids is not None and row["project_id"] not in project_ids:
            continue
        project = totals.setdefault(row["project_id"], {})
        project[row["donor_id"]] = project.get(row["donor_id"], 0) + int(row["amount"])
    weights = {pid: matching.project_weight(totals[pid]) for pid in totals}
    if project_ids is not None:
        for pid in project_ids:
            weights.setdefault(pid, 0)
    return weights


def _paid_total(conn) -> int:
    total = 0
    for row in conn.execute("SELECT amount FROM receipts"):
        total += int(row["amount"])
    return total


def _eligible_projects(conn, version: int) -> list[int]:
    if version == VERSION_1:
        return [row["id"] for row in conn.execute("SELECT id FROM projects ORDER BY id")]
    return [
        row["id"]
        for row in conn.execute(
            "SELECT id FROM projects "
            "WHERE id NOT IN (SELECT project_id FROM receipts) ORDER BY id"
        )
    ]


def publish(conn) -> dict[str, Any]:
    """Publish the next allocation version.

    Version 1 spends the full budget across every project. Later versions
    require a pending revocation, spend only what has not been paid out yet,
    and allocate only to projects that have never received a receipt.

    The donation weights come from the persisted incremental aggregation: the
    cache is refreshed inside this same ``BEGIN IMMEDIATE`` transaction, so
    the allocation is computed from the effective donations, receipts and
    budget at the moment the new version takes effect.  Any failure before the
    commit rolls the whole transaction back -- the previous open publication
    and every ``suspended`` flag are preserved.
    """
    with write_txn(conn):
        budget_raw = _get_setting(conn, "budget")
        if budget_raw is None:
            raise DomainError("budget_not_set", "set a matching budget first")
        budget = int(budget_raw)

        last = conn.execute(
            "SELECT MAX(version) AS v FROM publications"
        ).fetchone()["v"]
        next_version = 1 if last is None else int(last) + 1

        pending = int(_get_setting(conn, "pending_recalc") or "0")
        if next_version > 1 and pending == 0:
            raise DomainError(
                "no_recalculation_pending",
                "a new publication requires at least one revoked donation",
            )

        available = budget - _paid_total(conn)
        if available < 0:
            raise DomainError("ledger_inconsistent", "paid receipts exceed budget", 500)

        eligible = _eligible_projects(conn, next_version)

        # Refresh the materialised aggregation (full scan on first use / for an
        # old ledger; combo-scoped incremental refresh afterwards) and read the
        # weights from the cache.  Everything below is in the same write
        # transaction, so mutations that committed before this publish is
        # serialised are all visible and no concurrent writer can slip in.
        try:
            agg_info = aggregation.refresh(conn)
            weights = aggregation.weights_for_projects(conn, eligible)
            allocations, retained = matching.allocate(weights, available)
        except DomainError:
            raise
        except Exception as exc:  # noqa: BLE001 - recalc must not half-apply
            raise DomainError(
                "recalculation_failed",
                f"recalculation did not take effect; previous publication and "
                f"suspended state kept: {exc}",
                status=500,
            ) from exc
        total_weight = sum(weights.values())

        created = now_iso()
        if last is not None:
            conn.execute(
                "UPDATE publications SET status = 'closed' WHERE status = 'open'"
            )
        conn.execute(
            "INSERT INTO publications(version, available, total_weight, allocated, "
            "retained, status, created_at) VALUES (?, ?, ?, ?, ?, 'open', ?)",
            (
                next_version,
                str(available),
                str(total_weight),
                str(sum(allocations.values())),
                str(retained),
                created,
            ),
        )
        for pid in eligible:
            conn.execute(
                "INSERT INTO allocations(version, project_id, weight, amount) "
                "VALUES (?, ?, ?, ?)",
                (
                    next_version,
                    pid,
                    str(weights.get(pid, 0)),
                    str(allocations.get(pid, 0)),
                ),
            )

        conn.execute("UPDATE projects SET suspended = 0")
        _set_setting(conn, "pending_recalc", "0")

    body = get_publication(conn, next_version)
    body["aggregation"] = agg_info
    return body


def aggregation_stats(conn) -> dict[str, Any]:
    """Incremental-aggregation cache state and recent refresh runs."""
    return aggregation.stats(conn)


# --------------------------------------------------------------------------- #
# Finance actions
# --------------------------------------------------------------------------- #


def revoke_donation(conn, donation_id: int) -> dict[str, Any]:
    """Revoke one donation of a project that has never been paid."""
    with write_txn(conn):
        donation = conn.execute(
            "SELECT * FROM donations WHERE id = ?", (donation_id,)
        ).fetchone()
        if donation is None:
            raise DomainError(
                "donation_not_found", f"donation {donation_id} does not exist", 404
            )
        if donation["revoked_at"] is not None:
            raise DomainError("already_revoked", "this donation is already revoked")
        if conn.execute(
            "SELECT 1 FROM receipts WHERE project_id = ?", (donation["project_id"],)
        ).fetchone() is not None:
            raise DomainError(
                "project_already_paid",
                "a project can only have a donation revoked before it claims",
            )

        created = now_iso()
        conn.execute(
            "UPDATE donations SET revoked_at = ? WHERE id = ?", (created, donation_id)
        )
        conn.execute(
            "UPDATE projects SET suspended = 1 WHERE id = ?", (donation["project_id"],)
        )
        # The revoked (donor, project) combination must be re-read by the next
        # incremental aggregation.
        aggregation.record_change(
            conn,
            donation["donor_id"],
            donation["project_id"],
            "revocation",
            donation["amount"],
        )
        pending = int(_get_setting(conn, "pending_recalc") or "0") + 1
        _set_setting(conn, "pending_recalc", str(pending))

        open_version = conn.execute(
            "SELECT version FROM publications WHERE status = 'open' "
            "ORDER BY version DESC LIMIT 1"
        ).fetchone()

    return {
        "donation": {
            "id": donation["id"],
            "donor_id": donation["donor_id"],
            "project_id": donation["project_id"],
            "amount": _i(donation["amount"]),
            "revoked": True,
            "revoked_at": created,
        },
        "recalculation": {
            "active": True,
            "suspended_project_id": donation["project_id"],
            "open_version": None if open_version is None else open_version["version"],
            "note": "suspended project cannot claim until the next publication",
        },
    }


# --------------------------------------------------------------------------- #
# Reads and claims
# --------------------------------------------------------------------------- #


def _latest_publication(conn):
    return conn.execute(
        "SELECT * FROM publications ORDER BY version DESC LIMIT 1"
    ).fetchone()


def _open_publication(conn):
    return conn.execute(
        "SELECT * FROM publications WHERE status = 'open' "
        "ORDER BY version DESC LIMIT 1"
    ).fetchone()


def _project_receipt(conn, project_id: int):
    return conn.execute(
        "SELECT * FROM receipts WHERE project_id = ? ORDER BY created_at DESC LIMIT 1",
        (project_id,),
    ).fetchone()


def project_allocation(conn, project_id: int) -> dict[str, Any]:
    project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project is None:
        raise DomainError(
            "project_not_found", f"project {project_id} does not exist", 404
        )

    receipt = _project_receipt(conn, project_id)
    if receipt is not None:
        return {
            "project_id": project_id,
            "project_name": project["name"],
            "suspended": bool(project["suspended"]),
            "version": receipt["version"],
            "weight": None,
            "amount": _i(receipt["amount"]),
            "claimed": True,
            "receipt_id": receipt["id"],
            "claimable": False,
            "recalculation_pending": False,
        }

    latest = _latest_publication(conn)
    if latest is None:
        return {
            "project_id": project_id,
            "project_name": project["name"],
            "suspended": bool(project["suspended"]),
            "version": None,
            "weight": None,
            "amount": 0,
            "claimed": False,
            "receipt_id": None,
            "claimable": False,
            "recalculation_pending": False,
        }

    allocation = conn.execute(
        "SELECT * FROM allocations WHERE version = ? AND project_id = ?",
        (latest["version"], project_id),
    ).fetchone()
    amount = 0 if allocation is None else _i(allocation["amount"])
    weight = None if allocation is None else _i(allocation["weight"])
    pending = int(_get_setting(conn, "pending_recalc") or "0")
    claimable = (
        latest["status"] == "open"
        and not project["suspended"]
        and amount > 0
    )
    return {
        "project_id": project_id,
        "project_name": project["name"],
        "suspended": bool(project["suspended"]),
        "version": latest["version"],
        "weight": weight,
        "amount": amount,
        "claimed": False,
        "receipt_id": None,
        "claimable": claimable,
        "recalculation_pending": pending > 0,
    }


def list_projects(conn) -> list[dict[str, Any]]:
    ids = [row["id"] for row in conn.execute("SELECT id FROM projects ORDER BY id")]
    return [project_allocation(conn, pid) for pid in ids]


def list_publications(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM publications ORDER BY version").fetchall()
    return [_publication_body(conn, row) for row in rows]


def get_publication(conn, version: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM publications WHERE version = ?", (version,)
    ).fetchone()
    if row is None:
        raise DomainError(
            "publication_not_found", f"publication version {version} does not exist", 404
        )
    return _publication_body(conn, row)


def _publication_body(conn, row) -> dict[str, Any]:
    allocations = conn.execute(
        "SELECT a.project_id, p.name AS project_name, a.weight, a.amount "
        "FROM allocations a JOIN projects p ON p.id = a.project_id "
        "WHERE a.version = ? ORDER BY a.project_id",
        (row["version"],),
    ).fetchall()
    return {
        "version": row["version"],
        "status": row["status"],
        "created_at": row["created_at"],
        "available": _i(row["available"]),
        "total_weight": _i(row["total_weight"]),
        "allocated": _i(row["allocated"]),
        "retained": _i(row["retained"]),
        "allocations": [
            {
                "project_id": a["project_id"],
                "project_name": a["project_name"],
                "weight": _i(a["weight"]),
                "amount": _i(a["amount"]),
            }
            for a in allocations
        ],
    }


def claim(conn, project_id: int, version: int) -> tuple[dict[str, Any], bool]:
    """Pay a project its allocation for a version.

    Returns (receipt, replayed). An exact replay of a completed claim returns
    the stored receipt. Any other request that does not point at the current
    open publication is refused.
    """
    with write_txn(conn):
        existing = conn.execute(
            "SELECT * FROM receipts WHERE project_id = ? AND version = ?",
            (project_id, version),
        ).fetchone()
        if existing is not None:
            return _receipt_body(existing), True

        project = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            raise DomainError(
                "project_not_found", f"project {project_id} does not exist", 404
            )

        open_pub = _open_publication(conn)
        if open_pub is None or open_pub["version"] != version:
            raise DomainError(
                "stale_version",
                "this allocation version is closed or does not exist",
            )
        if project["suspended"]:
            raise DomainError(
                "project_suspended",
                "project claims are paused while its allocation is recalculated",
            )

        allocation = conn.execute(
            "SELECT * FROM allocations WHERE version = ? AND project_id = ?",
            (version, project_id),
        ).fetchone()
        if allocation is None or _i(allocation["amount"]) <= 0:
            raise DomainError(
                "no_positive_allocation",
                "this project has no positive matching amount in this version",
            )

        receipt_id = uuid.uuid4().hex
        created = now_iso()
        conn.execute(
            "INSERT INTO receipts(id, project_id, version, amount, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (receipt_id, project_id, version, allocation["amount"], created),
        )
        row = conn.execute(
            "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
        ).fetchone()
    return _receipt_body(row), False


def _receipt_body(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "version": row["version"],
        "amount": _i(row["amount"]),
        "created_at": row["created_at"],
    }


def get_receipt(conn, receipt_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM receipts WHERE id = ?", (receipt_id,)
    ).fetchone()
    if row is None:
        raise DomainError(
            "receipt_not_found", f"receipt {receipt_id} does not exist", 404
        )
    return _receipt_body(row)


def finance_state(conn) -> dict[str, Any]:
    budget_raw = _get_setting(conn, "budget")
    budget = None if budget_raw is None else int(budget_raw)
    paid = _paid_total(conn)
    latest = _latest_publication(conn)
    open_pub = _open_publication(conn)
    pending = int(_get_setting(conn, "pending_recalc") or "0")
    suspended = [
        row["id"]
        for row in conn.execute("SELECT id FROM projects WHERE suspended = 1 ORDER BY id")
    ]
    agg = aggregation.stats(conn)
    return {
        "budget": budget,
        "paid": paid,
        "unspent": None if budget is None else budget - paid,
        "open_version": None if open_pub is None else open_pub["version"],
        "latest_version": None if latest is None else latest["version"],
        "pending_revocations": pending,
        "recalculation_active": pending > 0,
        "suspended_projects": suspended,
        "aggregation": {
            "ready": agg["ready"],
            "checkpoint": agg["checkpoint"],
            "changes_pending": agg["changes_pending"],
            "combo_count": agg["combo_count"],
            "project_weight_count": agg["project_weight_count"],
            "full_scans": agg["full_scans"],
            "incremental_runs": agg["incremental_runs"],
            "last_run": agg["last_run"],
        },
    }


def list_donors(conn) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT id, name, created_at FROM donors ORDER BY id"
        ).fetchall()
    ]
