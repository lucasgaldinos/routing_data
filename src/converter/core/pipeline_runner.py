"""Shared directory-processing pipeline for both CLI and ``SimpleConverter`` API."""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from ..database.operations import DatabaseManager
from ..output.json_writer import JSONWriter
from ..utils.parallel import ParallelProcessor
from ..utils.worker_functions import process_file_for_parallel
from .solutions import build_solution_payloads, candidate_solution_files, compute_canonical_solution_cost

if TYPE_CHECKING:
  from .contracts import ParsedSolution, SolutionBatchResult, SolutionPayload


class PipelineRunResult(TypedDict):
  """Structured summary returned by :func:`run_processing_pipeline`."""

  total_inputs: int
  problem_success: int
  problem_failed: int
  parse_failed: int
  json_successful: int
  json_failed: int
  effective_workers: int
  use_processes: bool
  parallel_results: dict[str, Any]
  db_batch_result: dict[str, Any] | None
  sol_batch_result: "SolutionBatchResult | None"
  solution_payloads: "list[SolutionPayload]"


def _build_local_json_solutions(
  *,
  file_path: str,
  transformed_data: dict[str, Any],
  parsed_by_resolved: dict[str, "ParsedSolution"],
  logger: logging.Logger,
) -> list[dict[str, Any]] | None:
  """Resolve and price sibling/cousin solutions for JSON-only export without DuckDB."""
  depots: list[int] = transformed_data.get("depots") or []
  depot: int = int(depots[0]) if depots else 0
  problem_data: dict[str, Any] = transformed_data.get("problem_data", {})
  problem_type: str | None = problem_data.get("type")
  edge_weight_type: str | None = problem_data.get("edge_weight_type")
  matrix: Any = transformed_data.get("edge_weight_matrix")
  coords: Any = transformed_data.get("coords")

  local_sols: list[dict[str, Any]] = []
  for cand in candidate_solution_files(file_path):
    cand_sol = parsed_by_resolved.get(str(cand.resolve()))
    if cand_sol is None:
      continue
    canonical_cost = compute_canonical_solution_cost(
      cand_sol["routes"],
      kind=cand_sol["kind"],
      problem_type=problem_type,
      depot=depot,
      matrix=matrix,
      coords=coords,
      edge_weight_type=edge_weight_type,
      logger=logger,
    )
    local_sols.append(
      {
        "kind": cand_sol["kind"],
        "quality": cand_sol["quality"],
        "cost": canonical_cost,
        "stated_cost": cand_sol["stated_cost"],
        "routes": cand_sol["routes"],
      }
    )
  return local_sols or None


def run_processing_pipeline(
  *,
  files_to_process: list[str],
  solution_files: list[str],
  all_problem_paths: list[str],
  output_dir: str | Path,
  workers: int = 4,
  parallel: bool = True,
  batch_size: int = 100,
  db_manager: DatabaseManager | None = None,
  json_writer: JSONWriter | None = None,
  logger: logging.Logger | None = None,
) -> PipelineRunResult:
  """Execute parallel parse -> DB upsert -> solution linking -> JSON export.

  Both ``converter.cli.commands.process`` and ``SimpleConverter.process_directory``
  delegate here so worker pool execution, batch database upserts, solution linking,
  and topology-aware JSON solution pricing share one canonical code path.
  """
  if workers <= 0:
    raise ValueError(f"workers must be at least 1, got {workers}")

  log: logging.Logger = logger or logging.getLogger(__name__)
  all_to_process: list[str] = [*files_to_process, *solution_files]
  total_inputs = len(all_to_process)

  if not all_to_process:
    empty_parallel: dict[str, Any] = {
      "successful": 0,
      "failed": 0,
      "errors": [],
      "results": [],
      "processing_time": 0.0,
      "throughput": 0.0,
    }
    return PipelineRunResult(
      total_inputs=0,
      problem_success=0,
      problem_failed=0,
      parse_failed=0,
      json_successful=0,
      json_failed=0,
      effective_workers=1,
      use_processes=False,
      parallel_results=empty_parallel,
      db_batch_result=None,
      sol_batch_result=None,
      solution_payloads=[],
    )

  effective_workers: int = workers if (parallel and workers > 1 and total_inputs > 1) else 1
  use_processes: bool = effective_workers > 1
  processor = ParallelProcessor(max_workers=effective_workers, batch_size=batch_size, logger=log)
  worker_func = partial(process_file_for_parallel, output_dir=str(output_dir))
  parallel_results: dict[str, Any] = processor.process_files_parallel(
    all_to_process,
    worker_func,
    use_processes=use_processes,
  )

  raw_results: list[dict[str, Any]] = parallel_results.get("results", [])
  successful_results: list[dict[str, Any]] = [r for r in raw_results if r.get("success")]
  parse_failed: int = len(raw_results) - len(successful_results)
  problem_results: list[dict[str, Any]] = [r for r in successful_results if r.get("role", "problem") == "problem"]
  solution_results: list[dict[str, Any]] = [r for r in successful_results if r.get("role") == "solution"]

  db_batch_result: dict[str, Any] | None = None
  sol_batch_result: SolutionBatchResult | None = None
  solution_payloads: list[SolutionPayload] = []
  path_to_problem_id: dict[str, int] = {}
  solutions_by_problem: dict[int, list[dict[str, Any]]] = {}

  if db_manager is not None:
    db_batch_result = db_manager.insert_problems_batch(problem_results)
    problem_success = int(db_batch_result["total_inserted"])
    problem_failed = int(db_batch_result["total_failed"])

    path_to_problem_id, problems_by_stem = db_manager.load_solution_context()
    if solution_results:
      solution_payloads = build_solution_payloads(
        problem_paths=all_problem_paths,
        parsed_solutions=[(r["solution"], r.get("checksum")) for r in solution_results],
        path_to_problem_id=path_to_problem_id,
        problems_by_stem=problems_by_stem,
        logger=log,
      )
      sol_batch_result = db_manager.insert_solutions(solution_payloads)
      solutions_by_problem = db_manager.load_solutions_for_export()
  else:
    problem_success = len(problem_results)
    problem_failed = 0

  json_successful = 0
  json_failed = 0
  if json_writer is not None and problem_results:
    parsed_by_resolved: dict[str, ParsedSolution] = {
      str(Path(r["solution"]["source_file"]).resolve()): r["solution"] for r in solution_results
    }

    def _write_one(res: dict[str, Any]) -> str:
      raw_path = str(res.get("file_path") or "")
      if db_manager is not None:
        pid = path_to_problem_id.get(str(Path(raw_path).resolve())) or path_to_problem_id.get(raw_path)
        linked_sols = solutions_by_problem.get(pid) if pid is not None else None
      else:
        linked_sols = _build_local_json_solutions(
          file_path=raw_path,
          transformed_data=res["transformed_data"],
          parsed_by_resolved=parsed_by_resolved,
          logger=log,
        )
      return json_writer.write_problem(res["transformed_data"], solutions=linked_sols)

    with ThreadPoolExecutor(max_workers=min(4, max(1, effective_workers))) as json_executor:
      futures = {json_executor.submit(_write_one, result): result for result in problem_results}
      for future in as_completed(futures):
        res = futures[future]
        try:
          future.result()
          json_successful += 1
        except Exception as exc:
          json_failed += 1
          log.error("Failed to write JSON for %s: %s", res.get("file_path"), exc)

  return PipelineRunResult(
    total_inputs=total_inputs,
    problem_success=problem_success,
    problem_failed=problem_failed,
    parse_failed=parse_failed,
    json_successful=json_successful,
    json_failed=json_failed,
    effective_workers=effective_workers,
    use_processes=use_processes,
    parallel_results=parallel_results,
    db_batch_result=db_batch_result,
    sol_batch_result=sol_batch_result,
    solution_payloads=solution_payloads,
  )
