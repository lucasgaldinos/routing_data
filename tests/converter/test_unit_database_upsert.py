"""Idempotent upserts, per-problem batch isolation, and consumer read methods.

WHAT
----
``DatabaseManager`` write/read contracts introduced for ``routing_data``
``v0.2.0``:
- ``insert_problem`` updates an existing ``(name, type)`` in place (``B1``);
- ``insert_problems_batch`` isolates a failing problem in its own transaction
  (``B3``);
- ``load_problem_metadata`` / ``list_problem_metadata`` / ``load_solution``
  expose the schema-v2 joins to downstream loaders (``DP10-14``).

WHY
----
A re-run used to abort on the UNIQUE constraint and roll back the whole batch,
while a single refused row also rolled back every sibling. Consumers otherwise
had to re-implement the hub/type-table joins.

EXPECTED
--------
- Re-inserting the same ``(name, type)`` keeps the hub id, replaces the type
  row, and leaves one hub row.
- A mixed batch stores the valid problems and reports the refused one by name.
- The read methods return the loader-facing keys.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import duckdb
import pytest

from converter.core.contracts import SolutionPayload
from converter.database.operations import DatabaseManager

if TYPE_CHECKING:
  from pathlib import Path


def _worker_result(name: str, problem_type: str = "TSP", dimension: int = 3) -> dict[str, Any]:
  """Build a worker-shaped result accepted by ``insert_problems_batch``."""
  return {
    "success": True,
    "file_path": None,
    "problem_data": {
      "name": name,
      "type": problem_type,
      "dimension": dimension,
      "comment": None,
      "capacity": None,
      "edge_weight_type": "EUC_2D",
      "edge_weight_format": None,
    },
    "coords": [[float(index), 0.0] for index in range(dimension)],
    "display_coords": None,
    "demands": [],
    "depots": [],
    "edges": None,
    "fixed_edges": None,
    "edge_weight_data": None,
    "checksum": None,
  }


def _tsp_payload(
  name: str = "synthetic",
  dimension: int = 3,
  edge_weight_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Build the merged payload ``insert_problem`` expects."""
  return {
    "name": name,
    "type": "TSP",
    "dimension": dimension,
    "comment": None,
    "capacity": None,
    "edge_weight_type": "EXPLICIT" if edge_weight_data else "EUC_2D",
    "edge_weight_format": "FULL_MATRIX" if edge_weight_data else None,
    "tsplib_name": None,
    "coords": None if edge_weight_data else [[0.0, 0.0] for _ in range(dimension)],
    "display_coords": None,
    "demands": [],
    "depots": [],
    "adjacency": None,
    "fixed_edges": None,
    "edge_weight_data": edge_weight_data,
    "file_path": None,
    "checksum": None,
  }


def test_reinserting_same_name_and_type_updates_in_place(tmp_path: Path) -> None:
  """WHAT: insert ``synthetic/TSP`` twice with different dimensions.

  WHY: B1 — a re-run must update, not crash on the UNIQUE constraint.
  EXPECTED: same hub id, one hub row, and the second dimension is stored.
  """
  db = DatabaseManager(str(tmp_path / "upsert.duckdb"))
  first_id: int = db.insert_problem(_tsp_payload(dimension=3))
  second_id: int = db.insert_problem(_tsp_payload(dimension=4))

  assert first_id == second_id
  with duckdb.connect(str(tmp_path / "upsert.duckdb"), read_only=True) as conn:
    assert conn.execute("SELECT COUNT(*) FROM problems").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM tsp_problems").fetchone() == (1,)
  assert db.load("synthetic", "TSP")["dimension"] == 4


def test_upsert_replaces_the_edge_weight_matrix(tmp_path: Path) -> None:
  """WHAT: re-insert an EXPLICIT problem with a larger matrix.

  WHY: B1 — stale satellite rows must not survive an update.
  EXPECTED: ``load_matrix`` returns the second matrix only.
  """
  db = DatabaseManager(str(tmp_path / "matrix.duckdb"))
  db.insert_problem(
    _tsp_payload(
      dimension=2,
      edge_weight_data={"matrix": [[0, 1], [1, 0]], "matrix_format": "FULL_MATRIX", "is_symmetric": True},
    )
  )
  db.insert_problem(
    _tsp_payload(
      dimension=3,
      edge_weight_data={
        "matrix": [[0, 1, 2], [1, 0, 3], [2, 3, 0]],
        "matrix_format": "FULL_MATRIX",
        "is_symmetric": True,
      },
    )
  )

  assert db.load_matrix("synthetic", "TSP") == [[0, 1, 2], [1, 0, 3], [2, 3, 0]]


def test_batch_isolates_a_refused_problem(tmp_path: Path) -> None:
  """WHAT: ``good1``, a ``TOUR`` payload, and ``good2`` in one batch.

  WHY: B3 — one refused type must not roll back valid siblings.
  EXPECTED: two inserted, one failure named ``bad``, and both good rows stored.
  """
  db = DatabaseManager(str(tmp_path / "batch.duckdb"))
  result: dict[str, Any] = db.insert_problems_batch(
    [
      _worker_result("good1"),
      _worker_result("bad", problem_type="TOUR"),
      _worker_result("good2"),
    ]
  )

  assert result["total_inserted"] == 2
  assert result["total_failed"] == 1
  assert result["failed"][0]["name"] == "bad"
  with duckdb.connect(str(tmp_path / "batch.duckdb"), read_only=True) as conn:
    stored = {row[0] for row in conn.execute("SELECT name FROM problems").fetchall()}
  assert stored == {"good1", "good2"}


def test_read_methods_expose_loader_metadata(tmp_path: Path) -> None:
  """WHAT: read back an inserted problem through the consumer methods.

  WHY: DP10-14 — loaders consume named shapes instead of raw joins.
  EXPECTED: metadata keys are present, the list contains the row, and the
  absent solution is ``None``.
  """
  db = DatabaseManager(str(tmp_path / "reads.duckdb"))
  problem_id: int = db.insert_problem(_tsp_payload(dimension=3))

  metadata: dict[str, Any] = db.load_problem_metadata(problem_id)
  assert metadata["problem_id"] == problem_id
  assert metadata["name"] == "synthetic"
  assert metadata["edge_type"] == "EUC_2D"
  assert metadata["raw_coords"] is not None

  listed: list[dict[str, Any]] = db.list_problem_metadata("TSP")
  assert [row["name"] for row in listed] == ["synthetic"]
  assert db.load_solution(problem_id) is None


@pytest.mark.database
def test_cvrp_batch_stores_tier1_columns_and_display_coords(tmp_path: Path) -> None:
  """WHAT: insert a DCVRP/Li-shaped batch payload with Tier-1 CVRP attributes.

  WHY: CV9 / CV15.2 — ``max_distance``, ``vehicles``, ``service_time``, and
  ``display_coords`` used to have no columns in ``cvrp_problems`` and were
  silently dropped between ``ProblemNormalizer`` and DuckDB.
  EXPECTED: all four columns round-trip through ``load``,
  ``load_problem_metadata``, ``list_problem_metadata``, and ``query_problems``.
  """
  db = DatabaseManager(str(tmp_path / "cvrp_tier1.duckdb"))
  display_coords = [[10.0, 20.0], [30.0, 40.0], [50.0, 60.0]]
  worker_payload: dict[str, Any] = {
    "success": True,
    "file_path": None,
    "problem_data": {
      "name": "Li_21_probe",
      "type": "DCVRP",
      "dimension": 3,
      "capacity": 100,
      "max_distance": 1600.5,
      "vehicles": 4,
      "service_time": 12.5,
      "comment": "Li-shaped fixture",
      "edge_weight_type": "EUC_2D",
      "edge_weight_format": None,
    },
    "coords": [[0.0, 0.0], [3.0, 4.0], [6.0, 8.0]],
    "display_coords": display_coords,
    "demands": [0, 10, 20],
    "depots": [0],
    "edges": None,
    "fixed_edges": None,
    "edge_weight_data": None,
    "checksum": None,
  }
  result = db.insert_problems_batch([worker_payload])
  assert result["total_inserted"] == 1, result["failed"]

  loaded = db.load("Li_21_probe", "DCVRP")
  assert loaded["max_distance"] == pytest.approx(1600.5)
  assert loaded["vehicles"] == 4
  assert loaded["service_time"] == pytest.approx(12.5)
  assert loaded["display_coords"] == display_coords

  metadata = db.load_problem_metadata(int(loaded["problem_id"]))
  assert metadata["max_distance"] == pytest.approx(1600.5)
  assert metadata["vehicles"] == 4
  assert metadata["service_time"] == pytest.approx(12.5)
  assert metadata["raw_display_coords"] == display_coords

  listed = db.list_problem_metadata("DCVRP")
  assert len(listed) == 1
  assert listed[0]["vehicles"] == 4
  assert listed[0]["max_distance"] == pytest.approx(1600.5)

  queried = db.query_problems(problem_type="DCVRP")
  assert len(queried) == 1
  assert queried[0]["vehicles"] == 4
  assert queried[0]["max_distance"] == pytest.approx(1600.5)
  assert queried[0]["service_time"] == pytest.approx(12.5)


@pytest.mark.database
def test_insert_solutions_linked_recomputes_canonical_cost_and_flips_has_solution(tmp_path: Path) -> None:
  """WHAT: insert a linked ``SOL`` solution with fractional ``stated_cost``.

  WHY: CV10 A4 / CV15.1 — ``Li_*`` files report unrounded float costs in
  ``Cost``, while ``solutions.cost`` must store the canonical TSPLIB95 ``nint``
  cost computed from ``routes`` and flip ``problems.has_solution = TRUE``.
  EXPECTED: ``stated_cost`` keeps the raw float, ``cost`` holds the canonical
  ``nint`` total (4.0 != 4.828427), and ``problems.has_solution`` becomes True.
  """
  db_path = tmp_path / "solutions_linked.duckdb"
  db = DatabaseManager(str(db_path))
  problem_id = db.insert_problem(
    {
      "name": "li_probe",
      "type": "DCVRP",
      "dimension": 3,
      "capacity": 50,
      "edge_weight_type": "EUC_2D",
      # d(0,1)=sqrt(2)->nint=1, d(1,2)=sqrt(2)->nint=1, d(2,0)=2.0->nint=2 => canonical 4.0
      "coords": [[0.0, 0.0], [1.0, 1.0], [2.0, 0.0]],
      "demands": [0, 10, 10],
      "depots": [0],
    }
  )

  payload = SolutionPayload(
    kind="SOL",
    quality="best_known",
    source_file="li_probe.sol",
    stated_cost=4.828427,
    cost=4.828427,
    routes=[[1, 2]],
    problem_id=problem_id,
    checksum="sha256-li",
  )
  result = db.insert_solutions([payload])

  assert result["total_inserted"] == 1
  assert result["total_skipped"] == 0
  assert result["total_failed"] == 0
  assert result["successful"] == ["li_probe.sol"]

  loaded_sol = db.load_solution(problem_id)
  assert loaded_sol is not None
  assert loaded_sol["stated_cost"] == pytest.approx(4.828427)
  assert loaded_sol["cost"] == 4.0
  assert db.load("li_probe", "DCVRP")["has_solution"] is True
  assert db.load_problem_metadata(problem_id)["has_solution"] is True


@pytest.mark.database
def test_insert_solutions_orphan_keeps_cost_none_and_preserves_stated_cost(tmp_path: Path) -> None:
  """WHAT: insert an unlinked solution (``problem_id=None``), then backfill it.

  WHY: CV10 / CV15.1 — orphan rows cannot recompute canonical cost without a
  problem, so ``cost`` must be ``None`` while ``stated_cost`` stays preserved;
  re-inserting the same ``source_file`` once linked backfills ``cost``.
  EXPECTED: orphan row stores ``cost=None`` and ``stated_cost=16212.82548``;
  backfill updates the row in place with canonical ``cost`` and flips
  ``has_solution = TRUE``.
  """
  db_path = tmp_path / "solutions_orphan.duckdb"
  db = DatabaseManager(str(db_path))

  orphan = SolutionPayload(
    kind="SOL",
    quality="best_known",
    source_file="orphan_li.sol",
    stated_cost=16212.82548,
    cost=16212.82548,
    routes=[[1, 2]],
    problem_id=None,
    checksum="sha256-orphan",
  )
  first = db.insert_solutions([orphan])
  assert first["total_inserted"] == 1

  with duckdb.connect(str(db_path), read_only=True) as conn:
    row = conn.execute(
      "SELECT problem_id, stated_cost, cost FROM solutions WHERE source_file = 'orphan_li.sol'"
    ).fetchone()
  assert row == (None, pytest.approx(16212.82548), None)

  problem_id = db.insert_problem(
    {
      "name": "orphan_li",
      "type": "CVRP",
      "dimension": 3,
      "capacity": 50,
      "edge_weight_type": "EUC_2D",
      "coords": [[0.0, 0.0], [3.0, 4.0], [6.0, 0.0]],
      "demands": [0, 10, 10],
      "depots": [0],
    }
  )
  linked = SolutionPayload(
    kind="SOL",
    quality="best_known",
    source_file="orphan_li.sol",
    stated_cost=16212.82548,
    cost=16212.82548,
    routes=[[1, 2]],
    problem_id=problem_id,
    checksum="sha256-orphan",
  )
  second = db.insert_solutions([linked])
  assert second["total_inserted"] == 1
  loaded_sol = db.load_solution(problem_id)
  assert loaded_sol is not None
  # 0->1 (5) + 1->2 (5) + 2->0 (6) = 16
  assert loaded_sol["cost"] == 16.0
  assert loaded_sol["stated_cost"] == pytest.approx(16212.82548)
  assert db.load("orphan_li", "CVRP")["has_solution"] is True


@pytest.mark.database
def test_insert_solutions_dedupes_by_problem_id_and_checksum(tmp_path: Path) -> None:
  """WHAT: insert two different ``source_file`` paths with identical ``(problem_id, checksum)``.

  WHY: CV13 — the corpus ships duplicate trees, so the same tour under two
  paths would otherwise double-count every solution aggregate.
  EXPECTED: first path inserted, second path skipped and reported in
  ``skipped``, and exactly one row exists in ``solutions``.
  """
  db_path = tmp_path / "solutions_dedupe.duckdb"
  db = DatabaseManager(str(db_path))
  problem_id = db.insert_problem(
    {
      "name": "tri3",
      "type": "TSP",
      "dimension": 3,
      "edge_weight_type": "EUC_2D",
      "coords": [[0.0, 0.0], [3.0, 4.0], [3.0, 0.0]],
    }
  )
  # Tour [0, 1, 2]: d(0,1)=5 + d(1,2)=4 + d(2,0)=3 = 12
  first_path = tmp_path / "tree1" / "tri3.opt.tour"
  second_path = tmp_path / "tree2" / "tri3.opt.tour"
  first_path.parent.mkdir()
  second_path.parent.mkdir()
  tour_text = "NAME : tri3.opt\nTYPE : TOUR\nTOUR_SECTION\n1\n2\n3\n-1\nEOF\n"
  first_path.write_text(tour_text, encoding="utf-8")
  second_path.write_text(tour_text, encoding="utf-8")

  result = db.insert_solutions(
    [
      SolutionPayload(
        kind="OPT_TOUR",
        quality="proven_optimal",
        source_file=str(first_path),
        stated_cost=None,
        cost=None,
        routes=[[0, 1, 2]],
        problem_id=problem_id,
      ),
      SolutionPayload(
        kind="OPT_TOUR",
        quality="proven_optimal",
        source_file=str(second_path),
        stated_cost=None,
        cost=None,
        routes=[[0, 1, 2]],
        problem_id=problem_id,
      ),
    ]
  )

  assert result["total_inserted"] == 1
  assert result["total_skipped"] == 1
  assert result["total_failed"] == 0
  assert result["successful"] == [str(first_path)]
  assert result["skipped"] == [
    {
      "source_file": str(second_path),
      "reason": "duplicate (problem_id, checksum)",
      "existing_source_file": str(first_path),
    }
  ]

  loaded_sol = db.load_solution(problem_id)
  assert loaded_sol is not None
  assert loaded_sol["stated_cost"] is None
  assert loaded_sol["cost"] == 12.0
  with duckdb.connect(str(db_path), read_only=True) as conn:
    assert conn.execute("SELECT COUNT(*) FROM solutions").fetchone() == (1,)


@pytest.mark.database
def test_insert_solutions_batched_mixed_ovrp_orphan_dedupe_and_error_isolation(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """WHAT: Batched ``insert_solutions`` handles OVRP open cost, CVRP closed cost, orphan, dedupe, and isolation.

  WHY: CV16 — ``insert_solutions`` pre-fetches geometry and deduplication keys in bulk and
  must preserve OVRP open topology, ``(problem_id, checksum)`` deduplication, orphan handling,
  per-row fallback isolation on bad rows, and warning logs on unsupported cost types.
  """
  import logging

  from converter.core.solutions import compute_canonical_solution_cost

  with caplog.at_level(logging.WARNING):
    bad_cost = compute_canonical_solution_cost(
      [[1, 2]],
      kind="SOL",
      problem_type="OVRP",
      coords=[[0.0, 0.0], [3.0, 0.0], [3.0, 4.0]],
      edge_weight_type="SPECIAL",
    )
  assert bad_cost is None
  assert any("Cannot compute canonical solution cost" in rec.message for rec in caplog.records)

  db_path = tmp_path / "batched_mixed.duckdb"
  db = DatabaseManager(str(db_path))

  cvrp_id = db.insert_problem(
    {
      "name": "closed3",
      "type": "CVRP",
      "dimension": 3,
      "capacity": 20,
      "edge_weight_type": "EUC_2D",
      "coords": [[0.0, 0.0], [3.0, 0.0], [3.0, 4.0]],
      "demands": [0, 5, 5],
      "depots": [0],
    }
  )
  ovrp_id = db.insert_problem(
    {
      "name": "open3",
      "type": "OVRP",
      "dimension": 3,
      "capacity": 20,
      "edge_weight_type": "EUC_2D",
      "coords": [[0.0, 0.0], [3.0, 0.0], [3.0, 4.0]],
      "demands": [0, 5, 5],
      "depots": [0],
    }
  )

  result = db.insert_solutions(
    [
      SolutionPayload(
        kind="SOL",
        quality="best_known",
        source_file="closed3_a.sol",
        stated_cost=12.5,
        cost=12.5,
        routes=[[1, 2]],
        problem_id=cvrp_id,
        checksum="chk-closed",
      ),
      SolutionPayload(
        kind="SOL",
        quality="best_known",
        source_file="closed3_dup.sol",
        stated_cost=12.5,
        cost=12.5,
        routes=[[1, 2]],
        problem_id=cvrp_id,
        checksum="chk-closed",
      ),
      SolutionPayload(
        kind="SOL",
        quality="best_known",
        source_file="open3.sol",
        stated_cost=99.0,
        cost=99.0,
        routes=[[1, 2]],
        problem_id=ovrp_id,
        checksum="chk-open",
      ),
      SolutionPayload(
        kind="SOL",
        quality="unknown",
        source_file="orphan.sol",
        stated_cost=55.5,
        cost=55.5,
        routes=[[1]],
        problem_id=None,
        checksum="chk-orphan",
      ),
      SolutionPayload(
        kind="SOL",
        quality="best_known",
        source_file="missing_prob.sol",
        stated_cost=10.0,
        cost=10.0,
        routes=[[1]],
        problem_id=999999,
        checksum="chk-missing",
      ),
    ]
  )

  assert result["total_inserted"] == 3
  assert result["total_skipped"] == 1
  assert result["total_failed"] == 1
  assert result["successful"] == ["closed3_a.sol", "open3.sol", "orphan.sol"]
  assert result["failed"][0]["source_file"] == "missing_prob.sol"

  closed_sol = db.load_solution(cvrp_id)
  open_sol = db.load_solution(ovrp_id)
  assert closed_sol is not None and closed_sol["cost"] == 12.0
  assert open_sol is not None and open_sol["cost"] == 7.0
  assert db.load("closed3", "CVRP")["has_solution"] is True
  assert db.load("open3", "OVRP")["has_solution"] is True
