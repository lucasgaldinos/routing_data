"""Schema-v2 problem read, query, statistics, and metadata export helpers."""

from pathlib import Path
from typing import Any

import duckdb

from ..utils.exceptions import DatabaseError, NotFoundError
from .schema_ddl import (
  DIMENSION_UNION_FRAGMENT,
  LIST_METADATA_TEMPLATE,
  LOAD_COLUMNS_TEMPLATE,
  LOAD_JOIN_TEMPLATE,
  LOAD_METADATA_TEMPLATE,
  PROBLEM_STATS_QUERY,
  QUERY_WRAPPER,
  TYPE_SELECT_FRAGMENT,
  TYPE_TABLES,
  resolve_storage_type,
  validate_hub_type,
)


def row_to_dict(cursor: Any, row: tuple[Any, ...]) -> dict[str, Any]:
  """Zip a DuckDB row with its cursor description into a named-key dict."""
  columns: list[str] = [column[0] for column in cursor.description]
  return dict(zip(columns, row, strict=True))


def load_problem(db_path: Path, name: str, problem_type: str) -> dict[str, Any]:
  """Load a single problem by exact ``(name, type)`` joined to its owning type table."""
  hub_type: str = validate_hub_type(problem_type=problem_type)
  table: str = TYPE_TABLES[resolve_storage_type(problem_type=hub_type)]
  with duckdb.connect(database=str(db_path)) as conn:
    row: tuple[Any, ...] | None = conn.execute(
      query=LOAD_JOIN_TEMPLATE.replace("{table}", table),
      parameters=[name, hub_type],
    ).fetchone()
    if not row:
      raise NotFoundError(message=f"Problem '{name}' of type '{problem_type}' not found", name=name, type=problem_type)
    columns: list[str] = [
      col[0] for col in conn.execute(query=LOAD_COLUMNS_TEMPLATE.replace("{table}", table)).description
    ]
    return dict(zip(columns, row, strict=True))


def load_matrix(db_path: Path, name: str, problem_type: str) -> list[list[int]]:
  """Load the full distance matrix for an EXPLICIT problem as a nested list."""
  hub_type: str = validate_hub_type(problem_type=problem_type)
  with duckdb.connect(database=str(db_path)) as conn:
    row: tuple[Any, ...] | None = conn.execute(
      query="""
                SELECT e.matrix
                FROM edge_weight_matrices e
                JOIN problems p ON p.id = e.problem_id
                WHERE p.name = ? AND p.type = ?
            """,
      parameters=[name, hub_type],
    ).fetchone()
    if not row or row[0] is None:
      raise NotFoundError(
        message=f"Edge weight matrix for '{name}' of type '{problem_type}' not found",
        name=name,
        type=problem_type,
      )
    return [list(inner) for inner in row[0]]


def get_file_info(db_path: Path, file_path: str) -> dict[str, Any] | None:
  """Return stored ``file_tracking`` info for ``file_path``, or ``None``."""
  with duckdb.connect(database=str(db_path)) as conn:
    result: tuple[Any, ...] | None = conn.execute(
      query="""
                SELECT problem_id, checksum, last_processed, file_size
                FROM file_tracking
                WHERE file_path = ?
            """,
      parameters=[file_path],
    ).fetchone()
    if result:
      return {
        "problem_id": result[0],
        "checksum": result[1],
        "last_processed": result[2],
        "file_size": result[3],
      }
    return None


def update_file_tracking(db_path: Path, tracking_info: dict[str, Any]) -> None:
  """Insert or update a ``file_tracking`` row."""
  with duckdb.connect(database=str(db_path)) as conn:
    existing: tuple[Any, ...] | None = conn.execute(
      query="SELECT id FROM file_tracking WHERE file_path = ?",
      parameters=[tracking_info["file_path"]],
    ).fetchone()
    if existing:
      conn.execute(
        query="""
                    UPDATE file_tracking
                    SET problem_id = ?, checksum = ?, last_processed = ?, file_size = ?
                    WHERE file_path = ?
                """,
        parameters=[
          tracking_info["problem_id"],
          tracking_info["checksum"],
          tracking_info["last_processed"],
          tracking_info["file_size"],
          tracking_info["file_path"],
        ],
      )
    else:
      conn.execute(
        query="""
                    INSERT INTO file_tracking
                    (file_path, problem_id, checksum, last_processed, file_size)
                    VALUES (?, ?, ?, ?, ?)
                """,
        parameters=[
          tracking_info["file_path"],
          tracking_info["problem_id"],
          tracking_info["checksum"],
          tracking_info["last_processed"],
          tracking_info["file_size"],
        ],
      )


def get_problem_stats(db_path: Path) -> dict[str, Any]:
  """Return aggregate counts and dimension statistics per stored problem type."""
  with duckdb.connect(database=str(db_path)) as conn:
    dimension_union: str = " UNION ALL ".join(
      DIMENSION_UNION_FRAGMENT.replace("{table}", table) for table in TYPE_TABLES.values()
    )
    type_counts: list[tuple[Any, ...]] = conn.execute(
      query=PROBLEM_STATS_QUERY.replace("{dimension_union}", dimension_union)
    ).fetchall()
    total_row: tuple[Any, ...] | None = conn.execute(query="SELECT COUNT(*) FROM problems").fetchone()
    if total_row is None:
      raise DatabaseError(message="Failed to count problems", operation="get_problem_stats")
    return {
      "total_problems": total_row[0],
      "by_type": [
        {
          "type": row[0],
          "count": row[1],
          "avg_dimension": round(number=row[2], ndigits=2) if row[2] else 0,
          "max_dimension": row[3],
        }
        for row in type_counts
      ],
    }


def query_problems(
  db_path: Path,
  *,
  problem_type: str | None = None,
  min_dimension: int | None = None,
  max_dimension: int | None = None,
  limit: int = 100,
) -> list[dict[str, Any]]:
  """Query problems across all type tables with optional type and dimension filters."""
  selects: list[str] = []
  for ptype in ("TSP", "ATSP", "CVRP", "HCP", "SOP"):
    table: str = TYPE_TABLES[ptype]
    has_weights: bool = ptype in ("TSP", "CVRP")
    capacity_col: str = f"{table}.capacity" if ptype == "CVRP" else "CAST(NULL AS INTEGER)"
    max_distance_col: str = f"{table}.max_distance" if ptype == "CVRP" else "CAST(NULL AS DOUBLE)"
    vehicles_col: str = f"{table}.vehicles" if ptype == "CVRP" else "CAST(NULL AS INTEGER)"
    service_time_col: str = f"{table}.service_time" if ptype == "CVRP" else "CAST(NULL AS DOUBLE)"
    ewt_col: str = f"{table}.edge_weight_type" if has_weights else "CAST(NULL AS VARCHAR)"
    ewf_col: str = f"{table}.edge_weight_format" if has_weights else "CAST(NULL AS VARCHAR)"
    selects.append(
      TYPE_SELECT_FRAGMENT.replace("{table}", table)
      .replace("{capacity_col}", capacity_col)
      .replace("{max_distance_col}", max_distance_col)
      .replace("{vehicles_col}", vehicles_col)
      .replace("{service_time_col}", service_time_col)
      .replace("{ewt_col}", ewt_col)
      .replace("{ewf_col}", ewf_col)
    )

  type_union: str = " UNION ALL ".join(selects)
  query = QUERY_WRAPPER.replace("{type_union}", type_union)
  params: list[Any] = []

  if problem_type:
    query += " AND q.type = ?"
    params.append(validate_hub_type(problem_type=problem_type))
  if min_dimension is not None:
    query += " AND q.dimension >= ?"
    params.append(min_dimension)
  if max_dimension is not None:
    query += " AND q.dimension <= ?"
    params.append(max_dimension)

  query += " ORDER BY q.name LIMIT ?"
  params.append(limit)

  with duckdb.connect(str(db_path)) as conn:
    results: list[tuple[Any, ...]] = conn.execute(query, parameters=params).fetchall()
    return [
      {
        "id": row[0],
        "name": row[1],
        "type": row[2],
        "comment": row[3],
        "dimension": row[4],
        "capacity": row[5],
        "max_distance": row[6],
        "vehicles": row[7],
        "service_time": row[8],
        "edge_weight_type": row[9],
        "edge_weight_format": row[10],
      }
      for row in results
    ]


def export_problem(db_path: Path, problem_id: int) -> dict[str, Any]:
  """Export complete problem row by ``problem_id`` against schema v2."""
  with duckdb.connect(database=str(db_path)) as conn:
    row: tuple[Any, ...] | None = conn.execute(
      query="SELECT name, type FROM problems WHERE id = ?", parameters=[problem_id]
    ).fetchone()
  if not row:
    raise DatabaseError(message=f"Problem {problem_id} not found", operation="export_problem")
  exported: dict[str, Any] = load_problem(db_path, name=str(row[0]), problem_type=str(row[1]))
  exported["id"] = problem_id
  return exported


def list_problem_metadata(db_path: Path, problem_type: str) -> list[dict[str, Any]]:
  """List every stored problem of ``problem_type`` with its type-table row."""
  hub_type: str = validate_hub_type(problem_type=problem_type)
  table: str = TYPE_TABLES[resolve_storage_type(problem_type=hub_type)]
  query = LIST_METADATA_TEMPLATE.replace("{table}", table)
  with duckdb.connect(database=str(db_path)) as conn:
    cursor = conn.execute(query, parameters=[hub_type])
    rows: list[tuple[Any, ...]] = cursor.fetchall()
    result: list[dict[str, Any]] = [row_to_dict(cursor, row) for row in rows]
  for item in result:
    item["edge_type"] = item.get("edge_weight_type") or ("EXPLICIT" if hub_type == "ATSP" else None)
  return result


def load_problem_metadata(db_path: Path, problem_id: int) -> dict[str, Any]:
  """Load one problem's full metadata (hub + type-table + file_tracking)."""
  with duckdb.connect(database=str(db_path)) as conn:
    hub: tuple[Any, ...] | None = conn.execute(
      query="SELECT name, type FROM problems WHERE id = ?", parameters=[problem_id]
    ).fetchone()
    if hub is None:
      raise NotFoundError(message=f"Problem {problem_id} not found", name=str(problem_id))
    hub_type: str = validate_hub_type(problem_type=hub[1])
    table: str = TYPE_TABLES[resolve_storage_type(problem_type=hub_type)]
    cursor = conn.execute(
      LOAD_METADATA_TEMPLATE.replace("{table}", table),
      parameters=[problem_id],
    )
    row: tuple[Any, ...] | None = cursor.fetchone()
    if row is None:
      raise NotFoundError(message=f"Problem {problem_id} not found", name=str(problem_id))
    data: dict[str, Any] = row_to_dict(cursor, row)

  data["problem_id"] = int(data["id"])
  for key in ("dimension", "comment", "tsplib_name", "capacity", "max_distance", "vehicles", "service_time"):
    data.setdefault(key, None)
  data["edge_type"] = data.get("edge_weight_type") or ("EXPLICIT" if hub_type == "ATSP" else None)
  data["raw_coords"] = data.get("coords")
  data["raw_display_coords"] = data.get("display_coords")
  data["raw_demands"] = data.get("demands")
  data["raw_depots"] = data.get("depots")
  return data


def load_matrix_metadata(db_path: Path, problem_id: int) -> dict[str, Any] | None:
  """Return the ``edge_weight_matrices`` row metadata for ``problem_id``, or ``None``."""
  with duckdb.connect(database=str(db_path)) as conn:
    row: tuple[Any, ...] | None = conn.execute(
      query="SELECT matrix_format, is_symmetric, matrix FROM edge_weight_matrices WHERE problem_id = ?",
      parameters=[problem_id],
    ).fetchone()
  if row is None:
    return None
  return {"matrix_format": row[0], "is_symmetric": bool(row[1]), "matrix": row[2]}
