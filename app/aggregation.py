"""Incremental aggregation cache for the donor -> project donation ledger.

The donation detail is the source of truth and is never rewritten by a
revocation (a revocation only stamps ``revoked_at``).  Every donation insert
and every revocation appends one row to ``agg_changes`` at the grain of a
``(donor_id, project_id)`` combination.

The materialised tables ``agg_combo_totals`` and ``agg_project_weights`` are
the reusable aggregation:

* the first refresh after a ledger is opened (or after the cache is empty)
  scans the whole round of currently-active donation detail once and builds
  every combo total and project weight;
* every later refresh consumes only change-log rows past the persisted
  checkpoint and re-reads the donation detail of exactly the affected
  donor-project combinations, then recomputes only their projects' weights;
* the checkpoint and the materialised tables live in SQLite, so a process
  restart reuses the existing aggregation instead of scanning again.

All arithmetic stays arbitrary-precision integer (amounts are decimal TEXT in
the ledger; this module sums ``int(amount)`` in Python) and the weight rule is
the one in :mod:`app.matching`.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from . import matching

READY_KEY = "agg_ready"
CHECKPOINT_KEY = "agg_checkpoint"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_setting(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def _set_setting(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def record_change(
    conn, donor_id: int, project_id: int, kind: str, amount: int | str | None = None
) -> int:
    """Record that a donor-project combination gained a donation or revocation.

    Must be called inside the same write transaction as the ledger mutation so
    the change marker and the mutation commit atomically.
    """
    if kind not in ("donation", "revocation"):
        raise ValueError(f"unknown aggregation change kind: {kind!r}")
    cur = conn.execute(
        "INSERT INTO agg_changes(donor_id, project_id, kind, amount, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            donor_id,
            project_id,
            kind,
            None if amount is None else str(amount),
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


# --------------------------------------------------------------------------- #
# Read-only helpers / oracles
# --------------------------------------------------------------------------- #


def scan_active_combo_totals(conn) -> dict[tuple[int, int], int]:
    """Full scan of active donation detail -> {(project_id, donor_id): total}."""
    totals: dict[tuple[int, int], int] = {}
    rows = conn.execute(
        "SELECT project_id, donor_id, amount FROM donations "
        "WHERE revoked_at IS NULL"
    ).fetchall()
    for row in rows:
        key = (int(row["project_id"]), int(row["donor_id"]))
        totals[key] = totals.get(key, 0) + int(row["amount"])
    return totals


def weights_from_combo_totals(
    combo_totals: dict[tuple[int, int], int], project_ids: list[int] | None = None
) -> dict[int, int]:
    """Compute project weights from ``{(project, donor): summed amount}``."""
    by_project: dict[int, dict[int, int]] = {}
    for (project_id, donor_id), total in combo_totals.items():
        by_project.setdefault(project_id, {})[donor_id] = total
    if project_ids is None:
        wanted = set(by_project)
    else:
        wanted = set(project_ids)
    return {
        pid: matching.project_weight(by_project.get(pid, {})) for pid in wanted
    }


def weights_for_projects(conn, project_ids: list[int]) -> dict[int, int]:
    """Read persisted project weights, defaulting unknown projects to zero."""
    if not project_ids:
        return {}
    placeholders = ",".join("?" for _ in project_ids)
    rows = conn.execute(
        f"SELECT project_id, weight FROM agg_project_weights "
        f"WHERE project_id IN ({placeholders})",
        list(project_ids),
    ).fetchall()
    stored = {int(row["project_id"]): int(row["weight"]) for row in rows}
    return {pid: stored.get(pid, 0) for pid in project_ids}


def all_cached_weights(conn) -> dict[int, int]:
    rows = conn.execute("SELECT project_id, weight FROM agg_project_weights").fetchall()
    return {int(row["project_id"]): int(row["weight"]) for row in rows}


def stats(conn) -> dict[str, Any]:
    """Observability snapshot of the aggregation cache and its run history."""
    ready = _get_setting(conn, READY_KEY) == "1"
    checkpoint = int(_get_setting(conn, CHECKPOINT_KEY) or "0")
    changes_total = int(
        conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM agg_changes").fetchone()["m"]
    )
    combo_count = int(
        conn.execute("SELECT COUNT(*) AS c FROM agg_combo_totals").fetchone()["c"]
    )
    weight_count = int(
        conn.execute("SELECT COUNT(*) AS c FROM agg_project_weights").fetchone()["c"]
    )
    run_rows = conn.execute(
        "SELECT id, kind, changes_applied, combos_reread, detail_rows_reread, "
        "combos, duration_ms, created_at FROM agg_runs ORDER BY id DESC LIMIT 10"
    ).fetchall()
    runs = [
        {
            "id": row["id"],
            "kind": row["kind"],
            "changes_applied": row["changes_applied"],
            "combos_reread": row["combos_reread"],
            "detail_rows_reread": row["detail_rows_reread"],
            "combos": json.loads(row["combos"] or "[]"),
            "duration_ms": row["duration_ms"],
            "created_at": row["created_at"],
        }
        for row in run_rows
    ]
    full_scans = int(
        conn.execute("SELECT COUNT(*) AS c FROM agg_runs WHERE kind = 'full'").fetchone()["c"]
    )
    incremental_runs = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM agg_runs WHERE kind = 'incremental'"
        ).fetchone()["c"]
    )
    return {
        "ready": ready,
        "checkpoint": checkpoint,
        "changes_total": changes_total,
        "changes_pending": max(0, changes_total - checkpoint),
        "combo_count": combo_count,
        "project_weight_count": weight_count,
        "full_scans": full_scans,
        "incremental_runs": incremental_runs,
        "last_run": runs[0] if runs else None,
        "runs": runs,
    }


# --------------------------------------------------------------------------- #
# Cache maintenance
# --------------------------------------------------------------------------- #


def _upsert_combo(conn, project_id: int, donor_id: int, total: int) -> None:
    conn.execute(
        "INSERT INTO agg_combo_totals(project_id, donor_id, total, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(project_id, donor_id) DO UPDATE SET "
        "total = excluded.total, updated_at = excluded.updated_at",
        (project_id, donor_id, str(total), now_iso()),
    )


def _delete_combo(conn, project_id: int, donor_id: int) -> None:
    conn.execute(
        "DELETE FROM agg_combo_totals WHERE project_id = ? AND donor_id = ?",
        (project_id, donor_id),
    )


def _recompute_project_weight(conn, project_id: int) -> int:
    rows = conn.execute(
        "SELECT donor_id, total FROM agg_combo_totals WHERE project_id = ?",
        (project_id,),
    ).fetchall()
    totals = {int(row["donor_id"]): int(row["total"]) for row in rows}
    weight = matching.project_weight(totals)
    conn.execute(
        "INSERT INTO agg_project_weights(project_id, weight, donor_count, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(project_id) DO UPDATE SET weight = excluded.weight, "
        "donor_count = excluded.donor_count, updated_at = excluded.updated_at",
        (project_id, str(weight), len(totals), now_iso()),
    )
    return weight


def _record_run(
    conn,
    kind: str,
    changes_applied: int,
    combos: list[tuple[int, int]],
    detail_rows_reread: int,
    duration_ms: int,
) -> int:
    combo_labels = [f"{pid}:{did}" for pid, did in sorted(combos)]
    cur = conn.execute(
        "INSERT INTO agg_runs(kind, changes_applied, combos_reread, "
        "detail_rows_reread, combos, duration_ms, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            kind,
            changes_applied,
            len(combo_labels),
            detail_rows_reread,
            json.dumps(combo_labels),
            duration_ms,
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def refresh(conn) -> dict[str, Any]:
    """Bring the persisted aggregation up to date with the donation ledger.

    Runs inside the caller's write transaction.  Returns a machine-readable
    description of the refresh (also persisted as an ``agg_runs`` row when work
    was done).  The caller must commit the surrounding transaction for the
    cache updates and checkpoint to become durable.
    """
    started = time.perf_counter()
    checkpoint = int(_get_setting(conn, CHECKPOINT_KEY) or "0")
    ready = _get_setting(conn, READY_KEY) == "1"
    max_change = int(
        conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM agg_changes").fetchone()["m"]
    )

    if not ready:
        # Bootstrap: one scan of the entire round's active detail.  This also
        # is the path that makes a ledger written by the previous version
        # directly reusable (its donations predate the change log).
        combo_totals = scan_active_combo_totals(conn)
        detail_rows = conn.execute(
            "SELECT COUNT(*) AS c FROM donations WHERE revoked_at IS NULL"
        ).fetchone()["c"]

        conn.execute("DELETE FROM agg_combo_totals")
        conn.execute("DELETE FROM agg_project_weights")
        for (project_id, donor_id), total in sorted(combo_totals.items()):
            _upsert_combo(conn, project_id, donor_id, total)
        projects = sorted({pid for pid, _ in combo_totals})
        for project_id in projects:
            _recompute_project_weight(conn, project_id)

        _set_setting(conn, READY_KEY, "1")
        _set_setting(conn, CHECKPOINT_KEY, str(max_change))
        duration_ms = int((time.perf_counter() - started) * 1000)
        run_id = _record_run(
            conn,
            "full",
            changes_applied=max_change,
            combos=list(combo_totals.keys()),
            detail_rows_reread=int(detail_rows),
            duration_ms=duration_ms,
        )
        return {
            "run_id": run_id,
            "kind": "full",
            "checkpoint": max_change,
            "changes_applied": int(max_change),
            "combos_reread": len(combo_totals),
            "detail_rows_reread": int(detail_rows),
            "combos": [f"{pid}:{did}" for pid, did in sorted(combo_totals)],
            "duration_ms": duration_ms,
        }

    changes = conn.execute(
        "SELECT id, donor_id, project_id FROM agg_changes WHERE id > ? ORDER BY id",
        (checkpoint,),
    ).fetchall()
    if not changes:
        return {
            "run_id": None,
            "kind": "idle",
            "checkpoint": checkpoint,
            "changes_applied": 0,
            "combos_reread": 0,
            "detail_rows_reread": 0,
            "combos": [],
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }

    dirty_combos: set[tuple[int, int]] = set()
    for change in changes:
        dirty_combos.add((int(change["project_id"]), int(change["donor_id"])))

    detail_rows_reread = 0
    affected_projects: set[int] = set()
    for project_id, donor_id in sorted(dirty_combos):
        # Re-read only this donor-project combination's detail rows (including
        # the stamped revocation row, so the scope is exactly the changed
        # combination).  Active amounts are summed in Python for exact ints.
        rows = conn.execute(
            "SELECT amount, revoked_at FROM donations "
            "WHERE project_id = ? AND donor_id = ?",
            (project_id, donor_id),
        ).fetchall()
        detail_rows_reread += len(rows)
        total = 0
        for row in rows:
            if row["revoked_at"] is None:
                total += int(row["amount"])
        if total > 0:
            _upsert_combo(conn, project_id, donor_id, total)
        else:
            # Every donation of this combination has been revoked.
            _delete_combo(conn, project_id, donor_id)
        affected_projects.add(project_id)

    for project_id in sorted(affected_projects):
        _recompute_project_weight(conn, project_id)

    _set_setting(conn, CHECKPOINT_KEY, str(max_change))
    duration_ms = int((time.perf_counter() - started) * 1000)
    run_id = _record_run(
        conn,
        "incremental",
        changes_applied=len(changes),
        combos=list(dirty_combos),
        detail_rows_reread=detail_rows_reread,
        duration_ms=duration_ms,
    )
    return {
        "run_id": run_id,
        "kind": "incremental",
        "checkpoint": max_change,
        "changes_applied": len(changes),
        "combos_reread": len(dirty_combos),
        "detail_rows_reread": detail_rows_reread,
        "combos": [f"{pid}:{did}" for pid, did in sorted(dirty_combos)],
        "duration_ms": duration_ms,
    }
