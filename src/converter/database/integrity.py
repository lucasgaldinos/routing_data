"""SQL integrity validation checks across schema-v2 DuckDB tables."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb

_HUB_WITHOUT_CHILD_TEMPLATE = """SELECT p.id, p.name, p.type FROM problems p
                LEFT JOIN ({type_union}) t ON t.problem_id = p.id
                WHERE t.problem_id IS NULL"""
_MATRIX_MISSING_TEMPLATE = """SELECT t.problem_id, t.edge_weight_type, t.dimension
                FROM ({type_dimension_union}) t
                LEFT JOIN edge_weight_matrices e ON e.problem_id = t.problem_id
                WHERE t.edge_weight_type = 'EXPLICIT' AND e.problem_id IS NULL"""
_NON_SQUARE_MATRIX_QUERY = """SELECT e.problem_id, len(e.matrix), len(e.matrix[1])
                FROM edge_weight_matrices e WHERE len(e.matrix) <> len(e.matrix[1])"""
_MATRIX_DIMENSION_TEMPLATE = """SELECT t.problem_id, t.dimension,
                len(e.matrix) FROM ({type_dimension_union}) t
                JOIN edge_weight_matrices e ON e.problem_id = t.problem_id
                WHERE t.edge_weight_type = 'EXPLICIT' AND t.problem_id IN
                (SELECT problem_id FROM tsp_problems UNION ALL
                 SELECT problem_id FROM atsp_problems)
                AND len(e.matrix) <> t.dimension"""
_COORDINATE_DIMENSION_TEMPLATE = """SELECT c.problem_id, c.dimension,
                len(c.coords), len(c.coords[1])
                FROM ({coord_union}) c WHERE c.coords IS NOT NULL
                AND (len(c.coords) <> c.dimension
                     OR len(c.coords[1]) NOT IN (2, 3))"""
_SOLUTION_ORPHAN_QUERY = """SELECT s.id, s.source_file, s.problem_id
                FROM solutions s LEFT JOIN problems p ON p.id = s.problem_id
                WHERE s.problem_id IS NOT NULL AND p.id IS NULL"""

_PROBLEM_ID_UNION_FRAGMENT = "SELECT problem_id FROM {table}"
_COORD_UNION_FRAGMENT = "SELECT problem_id, dimension, coords FROM {table}"
_TYPE_DIMENSION_FRAGMENT = "SELECT problem_id, dimension, {weight_expr} AS edge_weight_type FROM {table}"
_ORPHAN_CHILD_FRAGMENT = """SELECT '{table}' AS table_name, c.problem_id FROM {table} c
                LEFT JOIN problems p ON p.id = c.problem_id WHERE p.id IS NULL"""


def _type_dimension_union(type_tables: Mapping[str, str]) -> str:
  """Build ``problem_id, dimension, edge_weight_type`` UNION over every type table."""
  fragments: list[str] = []
  for table in type_tables.values():
    if table in ("tsp_problems", "cvrp_problems"):
      weight_expr = "edge_weight_type"
    elif table in ("atsp_problems", "sop_problems"):
      weight_expr = "'EXPLICIT'"
    else:
      weight_expr = "CAST(NULL AS VARCHAR)"
    fragments.append(_TYPE_DIMENSION_FRAGMENT.replace("{weight_expr}", weight_expr).replace("{table}", table))
  return " UNION ALL ".join(fragments)


def check_integrity_failures(db_path: Path, type_tables: Mapping[str, str]) -> list[dict[str, Any]]:
  """Run schema-v2 SQL integrity checks and return one entry per violation."""
  type_union: str = " UNION ALL ".join(
    _PROBLEM_ID_UNION_FRAGMENT.replace("{table}", table) for table in type_tables.values()
  )
  type_dimension_union: str = _type_dimension_union(type_tables)
  coord_union: str = " UNION ALL ".join(
    _COORD_UNION_FRAGMENT.replace("{table}", table) for table in ("tsp_problems", "cvrp_problems")
  )
  orphan_children: str = " UNION ALL ".join(
    _ORPHAN_CHILD_FRAGMENT.replace("{table}", table) for table in type_tables.values()
  )

  checks: list[tuple[str, str]] = [
    ("hub row without a type-table row", _HUB_WITHOUT_CHILD_TEMPLATE.replace("{type_union}", type_union)),
    ("type-table row without a hub row", orphan_children),
    (
      "EXPLICIT problem without an edge-weight matrix",
      _MATRIX_MISSING_TEMPLATE.replace("{type_dimension_union}", type_dimension_union),
    ),
    ("non-square edge-weight matrix", _NON_SQUARE_MATRIX_QUERY),
    (
      "edge-weight matrix dimension mismatch",
      _MATRIX_DIMENSION_TEMPLATE.replace("{type_dimension_union}", type_dimension_union),
    ),
    (
      "coordinate array dimension mismatch",
      _COORDINATE_DIMENSION_TEMPLATE.replace("{coord_union}", coord_union),
    ),
    ("solution referencing a missing problem", _SOLUTION_ORPHAN_QUERY),
  ]

  failures: list[dict[str, Any]] = []
  with duckdb.connect(database=str(db_path), read_only=True) as conn:
    for check_name, sql in checks:
      for row in conn.execute(query=sql).fetchall():
        failures.append({"check": check_name, "detail": tuple(row)})
  return failures
