"""Batched solution write/deduplication/cost backfill and solution read queries."""

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypedDict

import duckdb

from ..core.contracts import FailedSolution, ProblemRef, SkippedSolution, SolutionBatchResult, SolutionPayload
from ..core.solutions import compute_canonical_solution_cost
from ..utils.exceptions import DatabaseError
from ..utils.worker_functions import calculate_checksum
from .schema_ddl import resolve_storage_type, validate_hub_type


class _LinkedProblemGeometry(TypedDict):
  problem_type: str
  matrix: list[list[int]] | None
  edge_weight_type: str | None
  coords: list[list[float]] | None
  depots: list[int] | None


class _PreparedSolutionWrite(TypedDict):
  source_file: str
  problem_id: int | None
  kind: str
  quality: str
  checksum: str | None
  stated_cost: float | None
  cost: float | None
  routes: list[list[int]]
  existing_id: int | None


def _prefetch_linked_geometry(
  conn: Any,
  linked_ids: list[int],
) -> dict[int, _LinkedProblemGeometry]:
  """Bulk-load hub types, matrices, coordinates, and depots for linked problems in 4 SQL round-trips."""
  if not linked_ids:
    return {}

  placeholders = ", ".join("?" for _ in linked_ids)
  # Only '?' placeholders come from `placeholders`; `linked_ids` carries int parameters.
  hub_rows: list[tuple[Any, ...]] = conn.execute(
    f"SELECT id, type FROM problems WHERE id IN ({placeholders})",  # noqa: S608
    linked_ids,
  ).fetchall()

  meta_map: dict[int, _LinkedProblemGeometry] = {}
  for pid_raw, raw_type in hub_rows:
    pid = int(pid_raw)
    hub_type = validate_hub_type(problem_type=raw_type)
    storage = resolve_storage_type(problem_type=hub_type)
    meta_map[pid] = _LinkedProblemGeometry(
      problem_type=hub_type,
      matrix=None,
      edge_weight_type="EXPLICIT" if storage in ("ATSP", "SOP") else None,
      coords=None,
      depots=None,
    )

  for pid_raw, matrix in conn.execute(
    f"SELECT problem_id, matrix FROM edge_weight_matrices WHERE problem_id IN ({placeholders})",  # noqa: S608
    linked_ids,
  ).fetchall():
    entry = meta_map.get(int(pid_raw))
    if entry is not None:
      entry["matrix"] = matrix

  for pid_raw, ewt, coords in conn.execute(
    f"SELECT problem_id, edge_weight_type, coords FROM tsp_problems WHERE problem_id IN ({placeholders})",  # noqa: S608
    linked_ids,
  ).fetchall():
    entry = meta_map.get(int(pid_raw))
    if entry is not None:
      entry["edge_weight_type"] = ewt
      entry["coords"] = coords

  for pid_raw, ewt, coords, depots in conn.execute(
    f"SELECT problem_id, edge_weight_type, coords, depots FROM cvrp_problems WHERE problem_id IN ({placeholders})",  # noqa: S608
    linked_ids,
  ).fetchall():
    entry = meta_map.get(int(pid_raw))
    if entry is not None:
      entry["edge_weight_type"] = ewt
      entry["coords"] = coords
      entry["depots"] = depots

  return meta_map


def compute_linked_solution_cost(
  conn: Any,
  *,
  problem_id: int,
  kind: str,
  routes: Sequence[Sequence[int]],
  logger: logging.Logger,
) -> float | None:
  """Compute canonical TSPLIB95 cost for a solution linked to ``problem_id``."""
  geometry_map = _prefetch_linked_geometry(conn, [problem_id])
  geometry = geometry_map.get(problem_id)
  if geometry is None:
    raise DatabaseError(message=f"Linked problem {problem_id} not found", operation="insert_solutions")
  depots = geometry["depots"]
  depot: int = int(depots[0]) if depots else 0
  return compute_canonical_solution_cost(
    routes,
    kind=kind,
    problem_type=geometry["problem_type"],
    depot=depot,
    matrix=geometry["matrix"],
    coords=geometry["coords"],
    edge_weight_type=geometry["edge_weight_type"],
    logger=logger,
  )


def _apply_single_solution_write(conn: Any, row: _PreparedSolutionWrite) -> None:
  """Insert or update one prepared solution row inside caller's active transaction."""
  if row["existing_id"] is None:
    conn.execute(
      """
      INSERT INTO solutions
          (problem_id, kind, quality, source_file, checksum, stated_cost, cost, routes)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?)
      """,
      [
        row["problem_id"],
        row["kind"],
        row["quality"],
        row["source_file"],
        row["checksum"],
        row["stated_cost"],
        row["cost"],
        row["routes"],
      ],
    )
  else:
    conn.execute(
      """
      UPDATE solutions
      SET problem_id = ?, kind = ?, quality = ?, checksum = ?,
          stated_cost = ?, cost = ?, routes = ?
      WHERE id = ?
      """,
      [
        row["problem_id"],
        row["kind"],
        row["quality"],
        row["checksum"],
        row["stated_cost"],
        row["cost"],
        row["routes"],
        row["existing_id"],
      ],
    )
  if row["problem_id"] is not None:
    conn.execute(
      "UPDATE problems SET has_solution = TRUE, updated_at = now() WHERE id = ?",
      [row["problem_id"]],
    )


def insert_solutions(
  db_path: Path,
  solutions: Sequence[SolutionPayload],
  logger: logging.Logger,
) -> SolutionBatchResult:
  """Insert or update parsed solutions using bulk prefetch and a single batch transaction.

  Eliminates per-row ``SELECT`` / ``COMMIT`` round-trips while preserving:
  - ``(problem_id, checksum)`` deduplication (both against DB rows and within the same batch),
  - topology-aware canonical TSPLIB95 cost calculation (``OVRP`` open vs closed VRP/TSP),
  - orphan preservation (``problem_id=None`` keeps ``cost=None`` and preserves ``stated_cost``),
  - isolated per-row fallback if a batch commit encounters a row-level DB error.
  """
  successful: list[str] = []
  skipped: list[SkippedSolution] = []
  failed: list[FailedSolution] = []

  if not solutions:
    return SolutionBatchResult(
      successful=successful,
      skipped=skipped,
      failed=failed,
      total_inserted=0,
      total_skipped=0,
      total_failed=0,
    )

  with duckdb.connect(database=str(db_path)) as conn:
    linked_ids = sorted({int(p["problem_id"]) for p in solutions if p["problem_id"] is not None})
    geometry_map = _prefetch_linked_geometry(conn, linked_ids)

    dup_rows = conn.execute(
      "SELECT problem_id, checksum, source_file FROM solutions "
      "WHERE problem_id IS NOT NULL AND checksum IS NOT NULL"
    ).fetchall()
    dup_map: dict[tuple[int, str], str] = {(int(r[0]), str(r[1])): str(r[2]) for r in dup_rows}

    existing_rows = conn.execute("SELECT source_file, id FROM solutions").fetchall()
    source_to_id: dict[str, int] = {str(r[0]): int(r[1]) for r in existing_rows}

    prepared: list[_PreparedSolutionWrite] = []
    for payload in solutions:
      source_file = str(payload["source_file"])
      problem_id: int | None = payload["problem_id"]
      kind = str(payload["kind"])
      quality = str(payload["quality"])
      stated_cost: float | None = payload.get("stated_cost")
      routes: list[list[int]] = payload["routes"]

      checksum: str | None = payload.get("checksum")
      if checksum is None and source_file and Path(source_file).is_file():
        checksum = calculate_checksum(source_file)

      if problem_id is not None and problem_id not in geometry_map:
        err = f"Linked problem {problem_id} not found"
        failed.append(FailedSolution(source_file=source_file, error=err))
        logger.error("Failed to insert solution %s: %s", source_file, err)
        continue

      if problem_id is not None and checksum is not None:
        existing_sf = dup_map.get((problem_id, checksum))
        if existing_sf is not None and existing_sf != source_file:
          skipped.append(
            SkippedSolution(
              source_file=source_file,
              reason="duplicate (problem_id, checksum)",
              existing_source_file=existing_sf,
            )
          )
          continue
        dup_map[(problem_id, checksum)] = source_file

      cost: float | None = None
      if problem_id is not None:
        geom = geometry_map[problem_id]
        depots = geom["depots"]
        depot = int(depots[0]) if depots else 0
        cost = compute_canonical_solution_cost(
          routes,
          kind=kind,
          problem_type=geom["problem_type"],
          depot=depot,
          matrix=geom["matrix"],
          coords=geom["coords"],
          edge_weight_type=geom["edge_weight_type"],
          logger=logger,
        )

      prepared.append(
        _PreparedSolutionWrite(
          source_file=source_file,
          problem_id=problem_id,
          kind=kind,
          quality=quality,
          checksum=checksum,
          stated_cost=stated_cost,
          cost=cost,
          routes=routes,
          existing_id=source_to_id.get(source_file),
        )
      )

    if prepared:
      inserts = [row for row in prepared if row["existing_id"] is None]
      updates = [row for row in prepared if row["existing_id"] is not None]
      flag_ids = sorted({row["problem_id"] for row in prepared if row["problem_id"] is not None})

      conn.execute("BEGIN TRANSACTION")
      try:
        if inserts:
          conn.executemany(
            """
            INSERT INTO solutions
                (problem_id, kind, quality, source_file, checksum, stated_cost, cost, routes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
              [
                r["problem_id"],
                r["kind"],
                r["quality"],
                r["source_file"],
                r["checksum"],
                r["stated_cost"],
                r["cost"],
                r["routes"],
              ]
              for r in inserts
            ],
          )
        if updates:
          conn.executemany(
            """
            UPDATE solutions
            SET problem_id = ?, kind = ?, quality = ?, checksum = ?,
                stated_cost = ?, cost = ?, routes = ?
            WHERE id = ?
            """,
            [
              [
                r["problem_id"],
                r["kind"],
                r["quality"],
                r["checksum"],
                r["stated_cost"],
                r["cost"],
                r["routes"],
                r["existing_id"],
              ]
              for r in updates
            ],
          )
        if flag_ids:
          flag_placeholders = ", ".join("?" for _ in flag_ids)
          conn.execute(
            f"UPDATE problems SET has_solution = TRUE, updated_at = now() WHERE id IN ({flag_placeholders})",  # noqa: S608
            flag_ids,
          )
        conn.execute("COMMIT")
        successful.extend(row["source_file"] for row in prepared)
      except Exception:
        try:
          conn.execute("ROLLBACK")
        except Exception as rollback_error:  # pragma: no cover - connection gone
          logger.error("Batch rollback failed during insert_solutions: %s", rollback_error)
        for row in prepared:
          conn.execute("BEGIN TRANSACTION")
          try:
            _apply_single_solution_write(conn, row)
            conn.execute("COMMIT")
            successful.append(row["source_file"])
          except Exception as exc:
            try:
              conn.execute("ROLLBACK")
            except Exception as row_rb_error:  # pragma: no cover - connection gone
              logger.error("Rollback failed for solution %s: %s", row["source_file"], row_rb_error)
            failed.append(FailedSolution(source_file=row["source_file"], error=str(exc)))
            logger.error("Failed to insert solution %s: %s", row["source_file"], exc)

  return SolutionBatchResult(
    successful=successful,
    skipped=skipped,
    failed=failed,
    total_inserted=len(successful),
    total_skipped=len(skipped),
    total_failed=len(failed),
  )


def load_solutions(db_path: Path, problem_id: int) -> list[dict[str, Any]]:
  """Return all stored solution rows for ``problem_id``, ordered by ``id``."""
  with duckdb.connect(database=str(db_path)) as conn:
    rows: list[tuple[Any, ...]] = conn.execute(
      query=(
        "SELECT kind, quality, source_file, checksum, stated_cost, cost, routes, created_at "
        "FROM solutions WHERE problem_id = ? ORDER BY id"
      ),
      parameters=[problem_id],
    ).fetchall()
  return [
    {
      "kind": row[0],
      "quality": row[1],
      "source_file": row[2],
      "checksum": row[3],
      "stated_cost": row[4],
      "cost": row[5],
      "routes": row[6],
      "created_at": row[7],
    }
    for row in rows
  ]


def load_solution_context(db_path: Path) -> tuple[dict[str, int], dict[str, list[ProblemRef]]]:
  """Return ``(path_to_problem_id, problems_by_stem)`` for solution linking."""
  path_to_problem_id: dict[str, int] = {}
  problems_by_stem: dict[str, list[ProblemRef]] = {}
  seen_ids_per_stem: dict[str, set[int]] = {}

  with duckdb.connect(database=str(db_path)) as conn:
    ft_rows: list[tuple[Any, ...]] = conn.execute(
      "SELECT file_path, problem_id FROM file_tracking WHERE problem_id IS NOT NULL"
    ).fetchall()
    for raw_path, pid in ft_rows:
      pid_int = int(pid)
      path_str = str(raw_path)
      path_to_problem_id[path_str] = pid_int
      path_to_problem_id[str(Path(path_str).resolve())] = pid_int

    prob_rows: list[tuple[Any, ...]] = conn.execute(
      "SELECT p.id, p.name, p.type, ft.file_path "
      "FROM problems p LEFT JOIN file_tracking ft ON ft.problem_id = p.id"
    ).fetchall()
    for pid, name, ptype, raw_path in prob_rows:
      pid_int = int(pid)
      ref = ProblemRef(id=pid_int, name=str(name), type=str(ptype))
      stems = {str(name).lower()}
      if raw_path:
        stems.add(Path(str(raw_path)).stem.lower())
      for stem in stems:
        seen = seen_ids_per_stem.setdefault(stem, set())
        if pid_int not in seen:
          seen.add(pid_int)
          problems_by_stem.setdefault(stem, []).append(ref)

  return path_to_problem_id, problems_by_stem


def load_solutions_for_export(db_path: Path) -> dict[int, list[dict[str, Any]]]:
  """Return all linked solutions grouped by ``problem_id`` for JSON export."""
  grouped: dict[int, list[dict[str, Any]]] = {}
  with duckdb.connect(database=str(db_path)) as conn:
    rows: list[tuple[Any, ...]] = conn.execute(
      "SELECT problem_id, kind, quality, cost, stated_cost, routes "
      "FROM solutions WHERE problem_id IS NOT NULL ORDER BY id"
    ).fetchall()
  for pid, kind, quality, cost, stated_cost, routes in rows:
    grouped.setdefault(int(pid), []).append(
      {
        "kind": kind,
        "quality": quality,
        "cost": cost,
        "stated_cost": stated_cost,
        "routes": routes,
      }
    )
  return grouped
