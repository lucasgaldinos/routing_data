"""Facade for schema-v2 DuckDB database management and retrieval."""

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, ClassVar

from ..core.contracts import ProblemRef, SolutionBatchResult, SolutionPayload
from . import integrity, problem_reads, problem_writes, schema_ddl, solution_ops


class DatabaseManager:
  """Facade over schema DDL, problem read/write helpers, solution batch ops, and SQL integrity checks."""

  _TYPE_INSERTERS: ClassVar[dict[str, str]] = schema_ddl.TYPE_INSERTERS
  _TYPE_TABLES: ClassVar[dict[str, str]] = schema_ddl.TYPE_TABLES
  _TYPE_TO_STORAGE: ClassVar[dict[str, str]] = schema_ddl.TYPE_TO_STORAGE

  def __init__(self, db_path: str, logger: logging.Logger | None = None) -> None:
    self.db_path = Path(db_path)
    self.logger: logging.Logger = logger or logging.getLogger(name=__name__)
    self._ensure_db_directory()
    self._initialize_schema()

  def _ensure_db_directory(self) -> None:
    self.db_path.parent.mkdir(parents=True, exist_ok=True)

  def _initialize_schema(self) -> None:
    schema_ddl.initialize_schema(self.db_path, self.logger)

  def _resolve_type_table(self, problem_type: Any) -> str:
    return schema_ddl.resolve_type_table(problem_type)

  @classmethod
  def _validate_hub_type(cls, problem_type: Any) -> str:
    return schema_ddl.validate_hub_type(problem_type)

  @classmethod
  def _resolve_storage_type(cls, problem_type: Any) -> str:
    return schema_ddl.resolve_storage_type(problem_type)

  def _insert_hub(self, conn: Any, data: dict[str, Any], hub_type: str | None = None) -> int:
    return problem_writes.insert_hub(conn, data, hub_type=hub_type)

  def _insert_tsp(self, conn: Any, problem_id: int, data: dict[str, Any]) -> None:
    problem_writes.insert_tsp(conn, problem_id, data)

  def _insert_atsp(self, conn: Any, problem_id: int, data: dict[str, Any]) -> None:
    problem_writes.insert_atsp(conn, problem_id, data)

  def _insert_cvrp(self, conn: Any, problem_id: int, data: dict[str, Any]) -> None:
    problem_writes.insert_cvrp(conn, problem_id, data)

  def _insert_hcp(self, conn: Any, problem_id: int, data: dict[str, Any]) -> None:
    problem_writes.insert_hcp(conn, problem_id, data)

  def _insert_sop(self, conn: Any, problem_id: int, data: dict[str, Any]) -> None:
    problem_writes.insert_sop(conn, problem_id, data)

  def insert_problem(self, problem_data: dict[str, Any]) -> int:
    return problem_writes.insert_problem(self.db_path, problem_data)

  def _upsert_problem_row(self, conn: Any, payload: dict[str, Any], hub_type: str) -> int:
    return problem_writes.upsert_problem_row(conn, payload, hub_type)

  def insert_problems_batch(self, problem_results: list[dict[str, Any]]) -> dict[str, Any]:
    return problem_writes.insert_problems_batch(self.db_path, problem_results, self.logger)

  def _build_batch_problem_payload(self, result: dict[str, Any]) -> dict[str, Any]:
    return problem_writes.build_batch_problem_payload(result)

  def _disambiguate_names(self, collected: list[dict[str, Any]]) -> None:
    problem_writes.disambiguate_names(collected)

  def _insert_batch_satellites(self, conn: Any, problem_id: int, payload: dict[str, Any]) -> None:
    problem_writes.insert_batch_satellites(conn, problem_id, payload)

  def _compute_linked_solution_cost(
    self,
    conn: Any,
    *,
    problem_id: int,
    kind: str,
    routes: Sequence[Sequence[int]],
  ) -> float | None:
    return solution_ops.compute_linked_solution_cost(
      conn, problem_id=problem_id, kind=kind, routes=routes, logger=self.logger
    )

  def insert_solutions(self, solutions: Sequence[SolutionPayload]) -> SolutionBatchResult:
    return solution_ops.insert_solutions(self.db_path, solutions, self.logger)

  def load(self, name: str, type: str) -> dict[str, Any]:
    return problem_reads.load_problem(self.db_path, name=name, problem_type=type)

  def load_matrix(self, name: str, type: str) -> list[list[int]]:
    return problem_reads.load_matrix(self.db_path, name=name, problem_type=type)

  def get_file_info(self, file_path: str) -> dict[str, Any] | None:
    return problem_reads.get_file_info(self.db_path, file_path)

  def update_file_tracking(self, tracking_info: dict[str, Any]) -> None:
    problem_reads.update_file_tracking(self.db_path, tracking_info)

  def get_problem_stats(self) -> dict[str, Any]:
    return problem_reads.get_problem_stats(self.db_path)

  def query_problems(
    self,
    problem_type: str | None = None,
    min_dimension: int | None = None,
    max_dimension: int | None = None,
    limit: int = 100,
  ) -> list[dict[str, Any]]:
    return problem_reads.query_problems(
      self.db_path,
      problem_type=problem_type,
      min_dimension=min_dimension,
      max_dimension=max_dimension,
      limit=limit,
    )

  def export_problem(self, problem_id: int) -> dict[str, Any]:
    return problem_reads.export_problem(self.db_path, problem_id)

  def list_problem_metadata(self, problem_type: str) -> list[dict[str, Any]]:
    return problem_reads.list_problem_metadata(self.db_path, problem_type)

  def load_problem_metadata(self, problem_id: int) -> dict[str, Any]:
    return problem_reads.load_problem_metadata(self.db_path, problem_id)

  def load_matrix_metadata(self, problem_id: int) -> dict[str, Any] | None:
    return problem_reads.load_matrix_metadata(self.db_path, problem_id)

  def load_solution(self, problem_id: int) -> dict[str, Any] | None:
    solutions = self.load_solutions(problem_id)
    return solutions[0] if solutions else None

  def load_solutions(self, problem_id: int) -> list[dict[str, Any]]:
    return solution_ops.load_solutions(self.db_path, problem_id)

  def load_solution_context(self) -> tuple[dict[str, int], dict[str, list[ProblemRef]]]:
    return solution_ops.load_solution_context(self.db_path)

  def load_solutions_for_export(self) -> dict[int, list[dict[str, Any]]]:
    return solution_ops.load_solutions_for_export(self.db_path)

  def integrity_failures(self) -> list[dict[str, Any]]:
    return integrity.check_integrity_failures(self.db_path, self._TYPE_TABLES)
