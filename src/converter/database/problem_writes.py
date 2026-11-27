"""Schema-v2 problem write operations (hub, per-type tables, satellites, and batch upserts)."""

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb

from ..utils.exceptions import DatabaseError
from .schema_ddl import DELETE_TYPE_ROW_TEMPLATE, TYPE_TABLES, resolve_storage_type, validate_hub_type


def insert_hub(conn: Any, data: dict[str, Any], hub_type: str | None = None) -> int:
  """Insert the hub row and return its generated id."""
  if hub_type is None:
    hub_type = validate_hub_type(problem_type=data.get("type"))
  result = conn.execute(
    "INSERT INTO problems (name, type) VALUES (?, ?) RETURNING id",
    [data.get("name"), hub_type],
  ).fetchone()
  if not result:
    raise DatabaseError(message="Failed to insert hub row", operation="insert_problem")
  return int(result[0])


def insert_tsp(conn: Any, problem_id: int, data: dict[str, Any]) -> None:
  """Insert the ``tsp_problems`` row for an already-inserted hub id."""
  conn.execute(
    """
            INSERT INTO tsp_problems
                (problem_id, dimension, comment, edge_weight_type, edge_weight_format,
                tsplib_name, coords, display_coords)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
    [
      problem_id,
      data.get("dimension"),
      data.get("comment"),
      data.get("edge_weight_type"),
      data.get("edge_weight_format"),
      data.get("tsplib_name"),
      data.get("coords"),
      data.get("display_coords"),
    ],
  )


def insert_atsp(conn: Any, problem_id: int, data: dict[str, Any]) -> None:
  """Insert the ``atsp_problems`` row for an already-inserted hub id."""
  conn.execute(
    """
            INSERT INTO atsp_problems (problem_id, dimension, comment, tsplib_name)
            VALUES (?, ?, ?, ?)
            """,
    [problem_id, data.get("dimension"), data.get("comment"), data.get("tsplib_name")],
  )


def insert_cvrp(conn: Any, problem_id: int, data: dict[str, Any]) -> None:
  """Insert the ``cvrp_problems`` row for an already-inserted hub id."""
  demands: list[Any] = data.get("demands") or []
  depots: list[Any] = data.get("depots") or []
  dimension: Any | None = data.get("dimension")
  if dimension is not None and len(demands) != int(dimension):
    raise DatabaseError(
      message=f"demands length {len(demands)} != dimension {dimension}",
      operation="insert_problem",
    )
  max_distance_raw: Any | None = data.get("max_distance")
  vehicles_raw: Any | None = data.get("vehicles")
  service_time_raw: Any | None = data.get("service_time")
  conn.execute(
    """
            INSERT INTO cvrp_problems
                (problem_id, dimension, capacity, comment, edge_weight_type,
                  edge_weight_format, tsplib_name, coords, display_coords,
                  max_distance, vehicles, service_time, demands, depots)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
    [
      problem_id,
      dimension,
      data.get("capacity"),
      data.get("comment"),
      data.get("edge_weight_type"),
      data.get("edge_weight_format"),
      data.get("tsplib_name"),
      data.get("coords"),
      data.get("display_coords"),
      float(max_distance_raw) if max_distance_raw is not None else None,
      int(vehicles_raw) if vehicles_raw is not None else None,
      float(service_time_raw) if service_time_raw is not None else None,
      demands,
      depots,
    ],
  )


def insert_hcp(conn: Any, problem_id: int, data: dict[str, Any]) -> None:
  """Insert the ``hcp_problems`` row for an already-inserted hub id."""
  adjacency: Any | None = data.get("adjacency")
  if adjacency is None:
    adjacency = data.get("edges")
  conn.execute(
    """
            INSERT INTO hcp_problems (problem_id, dimension, adjacency, comment, tsplib_name)
            VALUES (?, ?, ?, ?, ?)
            """,
    [problem_id, data.get("dimension"), adjacency, data.get("comment"), data.get("tsplib_name")],
  )


def insert_sop(conn: Any, problem_id: int, data: dict[str, Any]) -> None:
  """Insert the ``sop_problems`` row for an already-inserted hub id."""
  conn.execute(
    """
            INSERT INTO sop_problems (problem_id, dimension, fixed_edges, comment, tsplib_name)
            VALUES (?, ?, ?, ?, ?)
            """,
    [problem_id, data.get("dimension"), data.get("fixed_edges"), data.get("comment"), data.get("tsplib_name")],
  )


TYPE_WRITERS: dict[str, Callable[[Any, int, dict[str, Any]], None]] = {
  "TSP": insert_tsp,
  "ATSP": insert_atsp,
  "CVRP": insert_cvrp,
  "HCP": insert_hcp,
  "SOP": insert_sop,
}


def insert_batch_satellites(conn: Any, problem_id: int, payload: dict[str, Any]) -> None:
  """Insert a problem's satellite rows (``edge_weight_matrices`` / ``file_tracking``)."""
  edge_weight_data: Any | None = payload.get("edge_weight_data")
  if edge_weight_data and edge_weight_data.get("matrix") is not None:
    conn.execute(
      """
                INSERT INTO edge_weight_matrices
                    (problem_id, matrix_format, is_symmetric, matrix)
                VALUES (?, ?, ?, ?)
                """,
      [
        problem_id,
        edge_weight_data.get("matrix_format"),
        edge_weight_data.get("is_symmetric"),
        edge_weight_data.get("matrix"),
      ],
    )

  file_path: Any | None = payload.get("file_path")
  if file_path:
    conn.execute(
      """
                INSERT INTO file_tracking (file_path, problem_id, checksum, file_size)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (file_path) DO UPDATE SET
                    problem_id = EXCLUDED.problem_id,
                    checksum = EXCLUDED.checksum,
                    last_processed = now(),
                    file_size = EXCLUDED.file_size
                """,
      [file_path, problem_id, payload.get("checksum"), payload.get("file_size")],
    )


def upsert_problem_row(conn: Any, payload: dict[str, Any], hub_type: str) -> int:
  """Write hub + type-table + satellite rows for one problem inside caller's transaction."""
  storage_type: str = resolve_storage_type(problem_type=hub_type)
  inserter = TYPE_WRITERS[storage_type]
  table: str = TYPE_TABLES[storage_type]
  existing: tuple[Any, ...] | None = conn.execute(
    "SELECT id FROM problems WHERE name = ? AND type = ?",
    [payload.get("name"), hub_type],
  ).fetchone()

  if existing is None:
    problem_id: int = insert_hub(conn, data=payload, hub_type=hub_type)
  else:
    problem_id = int(existing[0])
    conn.execute("UPDATE problems SET updated_at = now() WHERE id = ?", [problem_id])
    conn.execute(DELETE_TYPE_ROW_TEMPLATE.replace("{table}", table), [problem_id])
    conn.execute("DELETE FROM edge_weight_matrices WHERE problem_id = ?", [problem_id])

  inserter(conn, problem_id, payload)
  insert_batch_satellites(conn, problem_id, payload=payload)
  return problem_id


def insert_problem(db_path: Path, problem_data: dict[str, Any]) -> int:
  """Insert or update one problem in the v2 schema atomically."""
  hub_type: str = validate_hub_type(problem_type=problem_data.get("type"))
  with duckdb.connect(database=str(db_path)) as conn:
    conn.execute(query="BEGIN TRANSACTION")
    try:
      problem_id: int = upsert_problem_row(conn, payload=problem_data, hub_type=hub_type)
      conn.execute(query="COMMIT")
    except Exception:
      conn.execute(query="ROLLBACK")
      raise
  return problem_id


def build_batch_problem_payload(result: dict[str, Any]) -> dict[str, Any]:
  """Build the merged v2 problem payload + satellites from a worker result."""
  problem_data = result.get("problem_data", {})
  file_path: Any | None = result.get("file_path")
  return {
    "name": problem_data.get("name"),
    "type": problem_data.get("type"),
    "comment": problem_data.get("comment"),
    "dimension": problem_data.get("dimension"),
    "capacity": problem_data.get("capacity"),
    "max_distance": problem_data.get("max_distance"),
    "vehicles": problem_data.get("vehicles"),
    "service_time": problem_data.get("service_time"),
    "edge_weight_type": problem_data.get("edge_weight_type"),
    "edge_weight_format": problem_data.get("edge_weight_format"),
    "tsplib_name": None,
    "coords": result.get("coords"),
    "display_coords": result.get("display_coords"),
    "demands": result.get("demands", []),
    "depots": result.get("depots", []),
    "adjacency": result.get("edges"),
    "fixed_edges": result.get("fixed_edges"),
    "edge_weight_data": result.get("edge_weight_data"),
    "file_path": file_path,
    "checksum": result.get("checksum"),
    "file_size": (Path(file_path).stat().st_size if file_path and Path(file_path).exists() else 0),
    "file_stem": Path(file_path).stem if file_path else None,
  }


def disambiguate_names(collected: list[dict[str, Any]]) -> None:
  """Apply batch name -> file-stem disambiguation in place for same-type name collisions."""
  name_type_counts: dict[tuple[Any, Any], int] = {}
  for payload in collected:
    key: tuple[Any, Any] = (payload["name"], payload["type"])
    name_type_counts[key] = name_type_counts.get(key, 0) + 1
  for payload in collected:
    key = (payload["name"], payload["type"])
    if name_type_counts[key] > 1 and payload.get("file_stem") and payload["file_stem"] != payload["name"]:
      payload["tsplib_name"] = payload["name"]
      payload["name"] = payload["file_stem"]


def insert_problems_batch(
  db_path: Path,
  problem_results: list[dict[str, Any]],
  logger: logging.Logger,
) -> dict[str, Any]:
  """Insert or update multiple problems, isolating failures per problem."""
  batch_start = time.time()
  successful: list[str] = []
  failed: list[dict[str, str]] = []

  if not problem_results:
    return {"successful": successful, "failed": failed, "total_inserted": 0, "total_failed": 0}

  collected: list[dict[str, Any]] = []
  collect_start: float = time.time()
  for result in problem_results:
    try:
      if result.get("role") == "solution":
        sol_name: str = str(result.get("file_path") or "unknown")
        failed.append({"name": sol_name, "error": "solution payload must be inserted via insert_solutions"})
        logger.error("Solution payload passed to insert_problems_batch: %s", sol_name)
        continue
      if not result.get("problem_data"):
        skipped_name: str = str(result.get("file_path") or "unknown")
        failed.append({"name": skipped_name, "error": "missing problem_data"})
        logger.error("Worker result without problem_data: %s", skipped_name)
        continue
      collected.append(build_batch_problem_payload(result))
    except Exception as e:
      problem_name = result.get("problem_data", {}).get("name", "unknown")
      failed.append({"name": problem_name, "error": f"Data collection failed: {e}"})
      logger.error("Failed to collect data for %s: %s", problem_name, e)
  collect_time: float = time.time() - collect_start
  logger.info("Data collection: %d problems in %.2fs", len(collected), collect_time)

  disambiguate_names(collected)

  if not collected:
    return {"successful": successful, "failed": failed, "total_inserted": 0, "total_failed": len(failed)}

  insert_start = time.time()
  with duckdb.connect(database=str(db_path)) as conn:
    for payload in collected:
      payload_name: str = str(payload.get("name"))
      conn.execute(query="BEGIN TRANSACTION")
      try:
        hub_type: str = validate_hub_type(problem_type=payload.get("type"))
        upsert_problem_row(conn, payload=payload, hub_type=hub_type)
        conn.execute(query="COMMIT")
        successful.append(payload_name)
      except Exception as e:
        try:
          conn.execute(query="ROLLBACK")
        except Exception as rollback_error:  # pragma: no cover - connection gone
          logger.error("Rollback failed for %s: %s", payload_name, rollback_error)
        failed.append({"name": payload_name, "error": str(e)})
        logger.error("Failed to insert %s: %s", payload_name, e)

  insert_time = time.time() - insert_start
  batch_total = time.time() - batch_start
  logger.info("Batch insert complete: %d successful, %d failed", len(successful), len(failed))
  logger.info("Timing breakdown: Collect=%.2fs, Insert=%.2fs, Total=%.2fs", collect_time, insert_time, batch_total)

  return {
    "successful": successful,
    "failed": failed,
    "total_inserted": len(successful),
    "total_failed": len(failed),
  }
