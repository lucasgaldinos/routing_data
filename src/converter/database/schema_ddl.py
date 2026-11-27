"""Schema v2 DDL definitions, type-table dispatch metadata, and SQL query templates."""

import logging
from pathlib import Path
from typing import Any

import duckdb

from tsplib_parser.types import STORABLE_PROBLEM_TYPES, normalize_problem_type

from ..utils.exceptions import DatabaseError

TYPE_INSERTERS: dict[str, str] = {
  "TSP": "_insert_tsp",
  "ATSP": "_insert_atsp",
  "CVRP": "_insert_cvrp",
  "HCP": "_insert_hcp",
  "SOP": "_insert_sop",
}

TYPE_TABLES: dict[str, str] = {
  "TSP": "tsp_problems",
  "ATSP": "atsp_problems",
  "CVRP": "cvrp_problems",
  "HCP": "hcp_problems",
  "SOP": "sop_problems",
}

TYPE_TO_STORAGE: dict[str, str] = {
  "ATSP": "ATSP",
  "HCP": "HCP",
  "HPP": "HCP",
  "SOP": "SOP",
  "CVRP": "CVRP",
  "VRP": "CVRP",
  "ACVRP": "CVRP",
  "ADCVRP": "CVRP",
  "CCVRP": "CVRP",
  "CLUVRP": "CVRP",
  "CVRPTW": "CVRP",
  "DCVRP": "CVRP",
  "MDVRP": "CVRP",
  "MDVRPTW": "CVRP",
  "OVRP": "CVRP",
  "PDPTW": "CVRP",
  "RCTVRP": "CVRP",
  "RCTVRPTW": "CVRP",
  "SOFTCLUVRP": "CVRP",
  "VRPB": "CVRP",
  "VRPBTW": "CVRP",
  "VRPMPD": "CVRP",
  "VRPMPDTW": "CVRP",
  "VRPSPD": "CVRP",
  "VRPSPDTW": "CVRP",
  "TSP": "TSP",
  "1-PDTSP": "TSP",
  "BMTSP": "TSP",
  "BWTSP": "TSP",
  "CATSPP": "TSP",
  "K-TSP": "TSP",
  "M-PDTSP": "TSP",
  "M1-PDTSP": "TSP",
  "MDMTSP": "TSP",
  "MLP": "TSP",
  "MTRP": "TSP",
  "MTRPD": "TSP",
  "MTSP": "TSP",
  "O-K-TSP": "TSP",
  "OP": "TSP",
  "PC-TSP": "TSP",
  "PDTSP": "TSP",
  "PDTSPF": "TSP",
  "PDTSPL": "TSP",
  "PTP": "TSP",
  "PTSP": "TSP",
  "STTSP": "TSP",
  "TOP": "TSP",
  "TRP": "TSP",
  "TSPDL": "TSP",
  "TSPPD": "TSP",
  "TSPTW": "TSP",
  "TSP_MD": "TSP",
}

# SQL templates whose only dynamic piece is a fixed internal type-table or
# sub-query identifier resolved from the ``TYPE_TABLES`` allowlist.
LOAD_JOIN_TEMPLATE = """SELECT * FROM problems p
                    JOIN {table} t ON t.problem_id = p.id
                    WHERE p.name = ? AND p.type = ?"""

LOAD_COLUMNS_TEMPLATE = """SELECT * FROM problems p
                        JOIN {table} t ON t.problem_id = p.id
                        WHERE 1=0"""

DIMENSION_UNION_FRAGMENT = """SELECT problem_id, dimension
                FROM {table}"""

PROBLEM_STATS_QUERY = """
                SELECT p.type,
                      COUNT(*) AS count,
                      AVG(t.dimension) AS avg_dim,
                      MAX(t.dimension) AS max_dim
                FROM problems p
                LEFT JOIN ({dimension_union}) t ON t.problem_id = p.id
                GROUP BY p.type
                ORDER BY p.type
            """

TYPE_SELECT_FRAGMENT = """
                SELECT p.id, p.name, p.type, {table}.comment AS comment,
                      {table}.dimension AS dimension,
                      {capacity_col} AS capacity,
                      {max_distance_col} AS max_distance,
                      {vehicles_col} AS vehicles,
                      {service_time_col} AS service_time,
                      {ewt_col} AS edge_weight_type,
                      {ewf_col} AS edge_weight_format
                FROM problems p
                JOIN {table} ON {table}.problem_id = p.id
                """

QUERY_WRAPPER = "SELECT * FROM ({type_union}) q WHERE 1=1"
DELETE_TYPE_ROW_TEMPLATE = "DELETE FROM {table} WHERE problem_id = ?"
LIST_METADATA_TEMPLATE = """SELECT p.id, p.name, p.type, p.has_solution, t.*
                FROM problems p JOIN {table} t ON t.problem_id = p.id
                WHERE p.type = ? ORDER BY t.dimension ASC, p.name ASC"""
LOAD_METADATA_TEMPLATE = """SELECT p.id, p.name, p.type, p.has_solution,
                ft.file_path AS source_file, ft.checksum AS file_checksum, t.*
                FROM problems p LEFT JOIN {table} t ON t.problem_id = p.id
                LEFT JOIN file_tracking ft ON ft.problem_id = p.id
                WHERE p.id = ?"""


def validate_hub_type(problem_type: Any) -> str:
  """Validate and normalize a problem type for the ``problems`` hub table."""
  if not isinstance(problem_type, str):
    raise DatabaseError(message=f"Invalid problem type {problem_type!r}", operation="insert_problem")
  normalized: str | None = normalize_problem_type(problem_type)
  if not normalized or normalized not in STORABLE_PROBLEM_TYPES:
    raise DatabaseError(message=f"Unsupported problem type {problem_type!r}", operation="insert_problem")
  return normalized


def resolve_storage_type(problem_type: Any) -> str:
  """Map a problem type onto one of the five physical storage tables."""
  hub_type: str = validate_hub_type(problem_type)
  return TYPE_TO_STORAGE[hub_type]


def resolve_type_table(problem_type: Any) -> str:
  """Return the physical schema-v2 type table name for ``problem_type``."""
  return TYPE_TABLES[resolve_storage_type(problem_type)]


def initialize_schema(db_path: Path, logger: logging.Logger) -> None:
  """Create schema-v2 sequences, hub/type/satellite tables, and indexes if absent."""
  try:
    with duckdb.connect(database=str(db_path)) as conn:
      conn.execute(query="CREATE SEQUENCE IF NOT EXISTS problems_seq START 1")
      conn.execute(query="CREATE SEQUENCE IF NOT EXISTS file_tracking_seq START 1")
      conn.execute(query="CREATE SEQUENCE IF NOT EXISTS solutions_seq START 1")

      allowed_types_sql: str = ", ".join(f"'{t}'" for t in sorted(STORABLE_PROBLEM_TYPES))
      conn.execute(
        query=f"""
                    CREATE TABLE IF NOT EXISTS problems (
                        id INTEGER PRIMARY KEY DEFAULT nextval('problems_seq'),
                        name VARCHAR NOT NULL,
                        type VARCHAR NOT NULL
                            CHECK (type IN ({allowed_types_sql})),
                        has_solution BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE (name, type)
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS tsp_problems (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        dimension INTEGER NOT NULL,
                        comment VARCHAR,
                        edge_weight_type VARCHAR NOT NULL,
                        edge_weight_format VARCHAR,
                        tsplib_name VARCHAR,
                        coords DOUBLE[][],
                        display_coords DOUBLE[][]
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS atsp_problems (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        dimension INTEGER NOT NULL,
                        comment VARCHAR,
                        tsplib_name VARCHAR
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS cvrp_problems (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        dimension INTEGER NOT NULL,
                        capacity INTEGER NOT NULL,
                        comment VARCHAR,
                        edge_weight_type VARCHAR NOT NULL,
                        edge_weight_format VARCHAR,
                        tsplib_name VARCHAR,
                        coords DOUBLE[][],
                        display_coords DOUBLE[][],
                        max_distance DOUBLE,
                        vehicles INTEGER,
                        service_time DOUBLE,
                        demands INTEGER[] NOT NULL,
                        depots INTEGER[] NOT NULL
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS hcp_problems (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        dimension INTEGER NOT NULL,
                        adjacency INTEGER[][] NOT NULL,
                        comment VARCHAR,
                        tsplib_name VARCHAR
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS sop_problems (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        dimension INTEGER NOT NULL,
                        fixed_edges INTEGER[][],
                        comment VARCHAR,
                        tsplib_name VARCHAR
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS edge_weight_matrices (
                        problem_id INTEGER PRIMARY KEY REFERENCES problems(id),
                        matrix_format VARCHAR NOT NULL,
                        is_symmetric BOOLEAN NOT NULL,
                        matrix INTEGER[][] NOT NULL
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS file_tracking (
                        id INTEGER PRIMARY KEY DEFAULT nextval('file_tracking_seq'),
                        file_path VARCHAR UNIQUE NOT NULL,
                        problem_id INTEGER REFERENCES problems(id),
                        checksum VARCHAR,
                        last_processed TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        file_size BIGINT
                    )
                """
      )

      conn.execute(
        query="""
                    CREATE TABLE IF NOT EXISTS solutions (
                        id INTEGER PRIMARY KEY DEFAULT nextval('solutions_seq'),
                        problem_id INTEGER REFERENCES problems(id),
                        kind VARCHAR NOT NULL
                            CHECK (kind IN ('OPT_TOUR', 'SOL')),
                        quality VARCHAR NOT NULL
                            CHECK (quality IN ('proven_optimal', 'best_known', 'unknown')),
                        source_file VARCHAR NOT NULL UNIQUE,
                        checksum VARCHAR,
                        stated_cost DOUBLE,
                        cost DOUBLE,
                        routes INTEGER[][] NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """
      )

      conn.execute(query="CREATE INDEX IF NOT EXISTS idx_problems_type ON problems(type)")
      conn.execute(query="CREATE INDEX IF NOT EXISTS idx_solutions_problem ON solutions(problem_id)")
      conn.execute(query="CREATE INDEX IF NOT EXISTS idx_edge_matrices_problem ON edge_weight_matrices(problem_id)")
      conn.execute(query="CREATE INDEX IF NOT EXISTS idx_file_tracking_path ON file_tracking(file_path)")

      logger.info(msg=f"Database schema initialized at {db_path}")

  except Exception as e:
    logger.error(msg=f"Failed to initialize database schema: {e}")
    raise
