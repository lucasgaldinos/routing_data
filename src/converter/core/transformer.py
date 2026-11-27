"""Data transformation for TSPLIB converter."""

from __future__ import annotations

import itertools
import logging
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from tsplib_parser import matrix

from ..utils.cost import nint
from ..utils.exceptions import TransformError

if TYPE_CHECKING:
  from collections.abc import Mapping

  from tsplib_parser.types import ParseResult, TourDict


class NormalizedProblemData(TypedDict):
  """Storage payload produced by :meth:`ProblemNormalizer.transform_problem`.

  Named contract for the schema-v2 array-column payload (``AGENTS.md`` §5.5):
  ``problem_data`` carries the hub + shared columns, the remaining keys are
  the per-type array columns and the graph/solution data the writers and
  ``DatabaseManager`` consume. ``edge_weight_matrix`` is present only for
  EXPLICIT problems whose weights converted successfully.
  """

  problem_data: dict[str, Any]
  tours: list[TourDict]
  metadata: dict[str, Any]
  edges: list[list[int]]
  fixed_edges: list[list[int]]
  coords: list[list[float]] | None
  display_coords: list[list[float]] | None
  demands: list[int]
  depots: list[int]
  edge_weight_matrix: NotRequired[list[list[int]]]


class ProblemNormalizer:
  """
  Normalization of parsed TSPLIB data for database/JSON storage.

  Features:
  - Normalize data for database/JSON storage
  - Format conversion and validation
  - Metadata enrichment
  - Index normalization (1-based to 0-based)
  """

  def __init__(self, logger: logging.Logger | None = None) -> None:
    """
    Initialize transformer.

    Args:
        logger: Optional logger instance
    """
    self.logger: logging.Logger = logger or logging.getLogger(__name__)

  def transform_problem(
    self, problem_data: ParseResult, file_info: Mapping[str, Any] | None = None
  ) -> NormalizedProblemData:
    """
    Transform parsed problem data for storage.

    Args:
        problem_data: Parsed problem data from parser
        file_info: Optional file metadata

    Returns:
        Transformed data ready for storage

    Raises:
        TransformError: An ``EDGE_WEIGHT_TYPE: EXPLICIT`` problem declared edge
            weights that could not be converted into a matrix. The problem is
            discarded as a whole: storing it without its only distance data
            would leave an unreadable row (``M4``).
    """
    problem_meta: dict[str, Any] = dict(problem_data["problem_data"])
    tours: list[TourDict] = problem_data["tours"]
    metadata: dict[str, Any] = dict(problem_data["metadata"])

    if file_info:
      metadata.update(
        {
          "scanned_file_path": file_info.get("file_path"),
          "scanned_file_size": file_info.get("file_size"),
          "detected_type": file_info.get("problem_type"),
        }
      )

    coords_raw: list[list[float]] = problem_data["coords"]
    display_coords_raw: list[list[float]] = problem_data["display_coords"]
    coords: list[list[float]] | None = [list(row) for row in coords_raw] if coords_raw else None
    display_coords: list[list[float]] | None = [list(row) for row in display_coords_raw] if display_coords_raw else None
    demands: list[int] = problem_data["demands"]
    depots: list[int] = problem_data["depots"]

    # Process edge weights if present (EXPLICIT problems)
    edge_weight_matrix: list[list[int]] | None = None
    if problem_meta.get("edge_weights"):
      edge_weight_type: Any = problem_meta.get("edge_weight_type")
      try:
        edge_weight_matrix = self._convert_edge_weights_to_matrix(
          edge_weights=problem_meta["edge_weights"],
          edge_weight_format=cast("str", problem_meta.get("edge_weight_format")),
          dimension=cast("int", problem_meta.get("dimension")),
        )
        self.logger.info(f"Converted edge weights to {len(edge_weight_matrix)}x{len(edge_weight_matrix[0])} matrix")
      except Exception as e:
        if str(edge_weight_type).upper() == "EXPLICIT":
          # M4: an EXPLICIT problem's matrix is its only distance data. Fail the
          # whole problem so the worker discards it instead of storing a row no
          # loader can read (the old warn-and-None path did exactly that).
          raise TransformError(
            message=f"EXPLICIT problem matrix conversion failed: {e}",
            field_name="edge_weights",
          ) from e
        self.logger.warning(msg=f"Failed to convert edge weights: {e}")
        import traceback

        self.logger.debug(msg=traceback.format_exc())
        edge_weight_matrix = None

      del problem_meta["edge_weights"]

    edges: list[list[int]] = problem_data["edges"]
    fixed_edges: list[list[int]] = problem_data["fixed_edges"]

    result: NormalizedProblemData = {
      "problem_data": self._enrich_problem_data(problem_meta, metadata),
      "tours": tours,
      "metadata": metadata,
      "edges": edges,
      "fixed_edges": fixed_edges,
      "coords": coords,
      "display_coords": display_coords,
      "demands": demands,
      "depots": depots,
    }

    if edge_weight_matrix is not None:
      result["edge_weight_matrix"] = edge_weight_matrix

    return result

  def _convert_edge_weights_to_matrix(
    self,
    edge_weights: matrix.Matrix | list[list[float]],
    edge_weight_format: str,
    dimension: int,
  ) -> list[list[int]]:
    """Convert edge weights to a full 2D integer matrix.

    Explicit weights are stored as ``INTEGER[][]`` (schema v2), so fractional
    source values are rounded with TSPLIB95's ``nint`` (``M3`` / ``DP10-12``)
    rather than truncated.

    Args:
        edge_weights: Matrix object or list[list[float]] from parser
        edge_weight_format: Matrix format (FULL_MATRIX, LOWER_DIAG_ROW, etc.)
        dimension: Problem dimension (number of nodes)

    Returns:
        Full 2D matrix as list of lists of ints (dimension x dimension)

    Raises:
        ValueError: The format is not a known TRIANGULAR/edge-weight format.
    """
    if isinstance(edge_weights, matrix.Matrix):
      matrix_size: int = edge_weights.size
      matrix_2d: list[list[int]] = [
        [nint(float(edge_weights.value_at(i, j))) for j in range(matrix_size)] for i in range(matrix_size)
      ]
      self.logger.debug(
        f"Extracted matrix from Matrix object: format={edge_weight_format}, "
        f"problem_dimension={dimension}, matrix_size={matrix_size}"
      )
      return matrix_2d

    weights: list[Any] = list(itertools.chain(*edge_weights))

    self.logger.debug(
      msg=f"Converting edge weights: format={edge_weight_format}, dimension={dimension}, total_weights={len(weights)}"
    )

    if edge_weight_format not in matrix.TYPES:
      raise ValueError(f"Unsupported edge weight format: {edge_weight_format}. Supported: {list(matrix.TYPES.keys())}")

    MatrixClass = matrix.TYPES[edge_weight_format]
    m = MatrixClass(weights, dimension, min_index=0)
    matrix_2d = [[nint(float(m.value_at(i, j))) for j in range(dimension)] for i in range(dimension)]

    self.logger.debug(f"Successfully converted to {dimension}x{dimension} matrix")
    return matrix_2d

  def _enrich_problem_data(self, problem_meta: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """
    Enrich problem metadata with additional information.

    Args:
        problem_meta: Basic problem metadata
        metadata: File and processing metadata

    Returns:
        Enriched problem metadata
    """
    enriched: dict[str, Any] = problem_meta.copy()

    if "file_path" in metadata:
      enriched["file_path"] = metadata["file_path"]
    if "file_size" in metadata:
      enriched["file_size"] = metadata["file_size"]

    if enriched.get("vehicles") is not None:
      enriched["vehicles"] = int(enriched["vehicles"])
    if enriched.get("max_distance") is not None:
      enriched["max_distance"] = float(enriched["max_distance"])
    if enriched.get("service_time") is not None:
      enriched["service_time"] = float(enriched["service_time"])

    return enriched

  def to_json_format(self, data: Mapping[str, Any]) -> dict[str, Any]:
    """
    Convert data to flattened JSON format.

    Args:
        data: Transformed problem data

    Returns:
        Data in JSON-friendly format
    """
    json_data: dict[str, Any] = {
      "problem": data.get("problem_data", {}),
      "tours": data.get("tours", []),
      "metadata": data.get("metadata", {}),
    }

    for key in ("coords", "display_coords", "demands", "depots", "edges", "fixed_edges", "edge_weight_matrix"):
      if key in data:
        json_data[key] = data[key]

    return json_data

  def validate_transformation(self, data: dict[str, Any]) -> list[str]:
    """
    Validate transformed data.

    Args:
        data: Transformed data

    Returns:
        list of validation error messages (empty if valid)
    """
    errors: list[str] = []

    problem_data = data.get("problem_data", {})
    required_fields: dict[str, str] = {
      "name": "Problem name is required",
      "type": "Problem type is required",
      "dimension": "Problem dimension is required",
    }
    errors.extend(msg for field, msg in required_fields.items() if not problem_data.get(field))

    dimension = problem_data.get("dimension")
    if isinstance(dimension, int) and dimension > 0:
      coords = data.get("coords")
      if coords is not None and len(coords) != dimension:
        errors.append(f"coords length ({len(coords)}) does not match dimension ({dimension})")
      display_coords = data.get("display_coords")
      if display_coords is not None and len(display_coords) != dimension:
        errors.append(f"display_coords length ({len(display_coords)}) does not match dimension ({dimension})")

    return errors
