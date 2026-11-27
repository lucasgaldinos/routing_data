"""
Simple API for TSPLIB95 Converter Package

Provides clean, easy-to-use functions for parsing TSPLIB files
and converting them to various output formats.
"""

import json
import os
from collections.abc import Mapping
from logging import Logger
from pathlib import Path
from typing import Any

from tsplib_parser.parser import FormatParser

from .core.pipeline_runner import run_processing_pipeline
from .core.scanner import FileScanner
from .core.transformer import NormalizedProblemData, ProblemNormalizer
from .database.operations import DatabaseManager
from .output.json_writer import JSONWriter
from .utils.logging import setup_logging


class SimpleConverter:
  """
  A simple, easy-to-use converter for TSPLIB problems.

  Usage:
      converter = SimpleConverter()
      data = converter.parse_file("problem.tsp")
      converter.to_json(data, "output.json")
  """

  def __init__(self, logger: Logger | None = None) -> None:
    """Initialize the converter with default components."""
    self.logger: Logger = logger or setup_logging()
    self.parser = FormatParser(logger=self.logger)
    self.transformer = ProblemNormalizer(logger=self.logger)

  def parse_file(self, file_path: str) -> NormalizedProblemData:
    """
    Parse a single TSPLIB file.

    Args:
        file_path: Path to the TSPLIB file

    Returns:
        Normalized schema-v2 payload: ``problem_data``, the array columns
        ``coords``/``display_coords``/``demands``/``depots``, ``edges``,
        ``edge_weight_matrix``, ``tours`` and ``metadata``.
    """
    # Parse the file
    parsed_data = self.parser.parse_file(file_path)

    # Transform for better structure
    transformed_data = self.transformer.transform_problem(parsed_data)

    return transformed_data

  def to_json(self, data: Mapping[str, Any], output_path: str) -> None:
    """
    Save problem data as JSON file.

    Args:
        data: Parsed problem data
        output_path: Path for output JSON file
    """
    # Create output directory if needed
    dirname = os.path.dirname(output_path)
    if dirname:
      os.makedirs(dirname, exist_ok=True)

    # Convert to JSON-friendly format
    json_data: dict[str, Any] = self.transformer.to_json_format(data)

    # Write to file
    with open(output_path, "w") as f:
      json.dump(json_data, f, indent=2)

  def to_database(self, data: Mapping[str, Any], db_path: str) -> int:
    """
    Store problem data in DuckDB database (schema v2).

    Args:
        data: Parsed and transformed problem data
        db_path: Path to DuckDB database file

    Returns:
        Problem ID in database
    """
    # Initialize database manager
    db_manager = DatabaseManager(db_path, logger=self.logger)

    # Hub + per-type row in one transaction (Task 1.2 dispatch). The v2
    # insert payload merges problem_data with the top-level array-column
    # keys; the v1 `insert_nodes` path is retired with the nodes table
    # (Decision 3).
    problem_id: int = db_manager.insert_problem(merge_v2_payload(data))

    return problem_id

  def process_directory(
    self,
    input_dir: str,
    output_dir: str,
    formats: list[str] | None = None,
    workers: int = 4,
  ) -> dict[str, Any]:
    """
    Process all TSPLIB files in a directory.

    Args:
        input_dir: Directory containing TSPLIB files
        output_dir: Output directory for results
        formats: List of output formats ('json', 'database')

    Returns:
        Processing statistics
    """
    if formats is None:
      formats = ["json"]
    if workers <= 0:
      raise ValueError(f"workers must be at least 1, got {workers}")

    output_path = Path(output_dir)

    # Classify problem vs solution files (CV10 A5a)
    classified = FileScanner(logger=self.logger).scan_classified(input_dir)
    problem_files: list[str] = classified["problems"]
    solution_files: list[str] = classified["solutions"]

    # Initialize outputs
    json_writer: JSONWriter | None = None
    db_manager: DatabaseManager | None = None

    if "json" in formats:
      json_writer = JSONWriter(str(output_path / "json"), logger=self.logger)

    if "database" in formats:
      db_manager = DatabaseManager(str(output_path / "routing.duckdb"), logger=self.logger)

    pipeline_res = run_processing_pipeline(
      files_to_process=problem_files,
      solution_files=solution_files,
      all_problem_paths=problem_files,
      output_dir=output_path,
      workers=workers,
      parallel=workers > 1,
      db_manager=db_manager,
      json_writer=json_writer,
      logger=self.logger,
    )

    sol_batch = pipeline_res["sol_batch_result"]
    successful = pipeline_res["problem_success"] + (sol_batch["total_inserted"] if sol_batch else 0)
    failed = (
      pipeline_res["parse_failed"]
      + pipeline_res["problem_failed"]
      + (sol_batch["total_failed"] if sol_batch else 0)
      + pipeline_res["json_failed"]
    )
    total_inputs = pipeline_res["total_inputs"]
    return {
      "total_files": total_inputs,
      "successful": successful,
      "failed": failed,
      "success_rate": successful / total_inputs if total_inputs else 0,
    }


def merge_v2_payload(data: Mapping[str, Any]) -> dict[str, Any]:
  """Build the schema-v2 insert payload from a transformed result.

  ``DatabaseManager.insert_problem`` expects the merged payload (Task 1.2):
  the hub + shared columns live under ``problem_data``; the per-type array
  columns (``coords`` / ``display_coords`` / ``demands`` / ``depots``) and
  the graph data (``edges`` / ``fixed_edges``) are top-level siblings. The v1
  ``nodes`` row-table is gone (Decision 3), so no ``nodes`` key is forwarded.

  Satellite data rides along under the keys ``_insert_batch_satellites``
  consumes (Task 2.1 rework): an EXPLICIT problem's ``edge_weight_matrix`` is
  wrapped into ``edge_weight_data`` (the matrix row is the problem's only
  distance data — dropping it stores an unreadable problem), and
  ``file_path`` / ``checksum`` / ``file_size`` pass through so the write path
  persists them when the payload provides them.
  """
  problem_data: dict[str, Any] = dict(data.get("problem_data", {}))
  file_path_raw: Any = data.get("file_path") or problem_data.get("file_path")
  file_path: str | None = str(file_path_raw) if file_path_raw else None
  merged: dict[str, Any] = {
    **problem_data,
    "coords": data.get("coords"),
    "display_coords": data.get("display_coords"),
    "demands": data.get("demands", []),
    "depots": data.get("depots", []),
    "adjacency": data.get("edges"),
    "fixed_edges": data.get("fixed_edges"),
    # Satellites (Task 2.1): EXPLICIT problems carry their only distance
    # data as a matrix row in edge_weight_matrices.
    "edge_weight_data": (
      {
        "matrix": data["edge_weight_matrix"],
        "matrix_format": problem_data.get("edge_weight_format"),
        "is_symmetric": data.get("metadata", {}).get("is_symmetric"),
      }
      if data.get("edge_weight_matrix") is not None
      else None
    ),
    "file_path": file_path,
    "checksum": data.get("checksum"),
    "file_size": (Path(file_path).stat().st_size if file_path and Path(file_path).exists() else 0),
  }
  return merged


# Global instance for simple function-based API
_default_converter = SimpleConverter()


def parse_file(file_path: str) -> NormalizedProblemData:
  """
  Parse a single TSPLIB file.

  Args:
      file_path: Path to the TSPLIB file

  Returns:
      Normalized schema-v2 payload (``problem_data``, array columns, ``edges``,
      ``edge_weight_matrix``, ``tours``, ``metadata``)

  Example:
      data = parse_file("gr17.tsp")
      print(f"Problem: {data['problem_data']['name']}")
      print(f"Coords: {len(data['coords'])}")
  """
  return _default_converter.parse_file(file_path)


def to_json(data: Mapping[str, Any], output_path: str) -> None:
  """
  Save problem data as JSON file.

  Args:
      data: Parsed problem data from parse_file()
      output_path: Path for output JSON file

  Example:
      data = parse_file("problem.tsp")
      to_json(data, "output/problem.json")
  """
  return _default_converter.to_json(data, output_path)


def to_database(data: Mapping[str, Any], db_path: str) -> int:
  """
  Store problem data in DuckDB database.

  Args:
      data: Parsed problem data from parse_file()
      db_path: Path to DuckDB database file

  Returns:
      Problem ID in database

  Example:
      data = parse_file("problem.tsp")
      problem_id = to_database(data, "routing.duckdb")
  """
  return _default_converter.to_database(data, db_path)


def process_directory(
  input_dir: str, output_dir: str, formats: list[str] | None = None, workers: int = 4
) -> dict[str, Any]:
  """
  Process all TSPLIB files in a directory.

  Args:
      input_dir: Directory containing TSPLIB files
      output_dir: Output directory for results
      formats: List of output formats ('json', 'database')

  Returns:
      Processing statistics

  Example:
      stats = process_directory("problems/", "output/", ["json", "database"])
      print(f"Processed {stats['successful']} files")
  """
  return _default_converter.process_directory(input_dir, output_dir, formats, workers)


def create_simple_converter(logger: Logger | None = None) -> SimpleConverter:
  """
  Create a new SimpleConverter instance.

  Args:
      logger: Optional custom logger

  Returns:
      New SimpleConverter instance

  Example:
      converter = create_simple_converter()
      data = converter.parse_file("problem.tsp")
  """
  return SimpleConverter(logger=logger)
