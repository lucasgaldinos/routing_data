"""File discovery and scanning for TSPLIB files."""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
  from os import stat_result

#: File patterns for TSPLIB / CVRPLIB problem instances.
PROBLEM_PATTERNS: tuple[str, ...] = ("*.tsp", "*.vrp", "*.atsp", "*.hcp", "*.sop")

#: File patterns for routing solution files (TSPLIB ``*.opt.tour`` / ``*.tour`` and CVRPLIB ``*.sol``).
SOLUTION_PATTERNS: tuple[str, ...] = ("*.tour", "*.sol")


def is_solution_file(file_path: str | Path) -> bool:
  """Return ``True`` when ``file_path`` has a solution suffix (``.tour`` or ``.sol``)."""
  return Path(file_path).suffix.lower() in {".tour", ".sol"}


class FileScanner:
  """
  File discovery and scanning for TSPLIB conversion.

  Features:
  - Recursive directory traversal
  - Pattern matching for different TSPLIB file types
  - Batch processing support
  - File metadata collection
  """

  def __init__(self, batch_size: int = 100, max_workers: int = 4, logger: logging.Logger | None = None) -> None:
    """
    Initialize file scanner.

    Args:
        batch_size: Number of files per batch
        max_workers: Maximum parallel workers (for future use)
        logger: Optional logger instance
    """
    self.batch_size: int = batch_size
    self.max_workers: int = max_workers
    self.logger: logging.Logger = logger or logging.getLogger(name=__name__)

  def scan_directory(
    self, directory: str, patterns: list[str] | None = None, recursive: bool = True
  ) -> Iterator[list[dict[str, Any]]]:
    """
    Scan directory for TSPLIB files and yield batches.

    Args:
        directory: Directory path to scan
        patterns: File patterns to match (e.g., ['*.tsp', '*.vrp'])
        recursive: Whether to scan subdirectories

    Yields:
        Batches of file information dictionaries
    """
    if patterns is None:
      patterns = list(PROBLEM_PATTERNS + SOLUTION_PATTERNS)

    dir_path = Path(directory)

    if not dir_path.exists():
      self.logger.error(msg=f"Directory not found: {directory}")
      return

    # Collect all matching files deterministically without duplicates
    seen: set[Path] = set()
    files: list[Path] = []
    for pattern in patterns:
      found_files: list[Path] = list(dir_path.rglob(pattern) if recursive else dir_path.glob(pattern))
      for found in sorted(found_files):
        if found not in seen:
          seen.add(found)
          files.append(found)

    self.logger.info(msg=f"Found {len(files)} files matching patterns {patterns}")

    # Yield batches
    batch = []
    for file_path in files:
      file_info: dict[str, Any] = self._get_file_info(file_path)
      batch.append(file_info)

      if len(batch) >= self.batch_size:
        yield batch
        batch = []

    # Yield remaining files
    if batch:
      yield batch

  def scan_files(self, directory: str, patterns: list[str] | None = None, recursive: bool = True) -> list[str]:
    """
    Scan directory and return list of file paths.

    Args:
        directory: Directory path to scan
        patterns: File patterns to match
        recursive: Whether to scan subdirectories

        Returns:
        list of file paths as strings
    """
    if patterns is None:
      patterns = list(PROBLEM_PATTERNS + SOLUTION_PATTERNS)

    dir_path = Path(directory)

    if not dir_path.exists():
      self.logger.error(msg=f"Directory not found: {directory}")
      return []

    # Collect all matching files deterministically without duplicates
    seen: set[str] = set()
    files: list[str] = []
    for pattern in patterns:
      found_files: list[Path] = list(dir_path.rglob(pattern) if recursive else dir_path.glob(pattern))
      for found in sorted(found_files):
        path_str = str(found)
        if path_str not in seen:
          seen.add(path_str)
          files.append(path_str)

    self.logger.info(msg=f"Found {len(files)} files")
    return files

  def scan_problem_files(
    self, directory: str, patterns: list[str] | None = None, recursive: bool = True
  ) -> list[str]:
    """Scan ``directory`` for problem files only (excluding ``.tour`` and ``.sol``)."""
    problem_patterns: list[str] = list(PROBLEM_PATTERNS) if patterns is None else patterns
    return [
      p
      for p in self.scan_files(directory, patterns=problem_patterns, recursive=recursive)
      if not is_solution_file(p)
    ]

  def scan_solution_files(
    self, directory: str, patterns: list[str] | None = None, recursive: bool = True
  ) -> list[str]:
    """Scan ``directory`` for solution files (``*.opt.tour`` / ``*.tour`` and ``*.sol``)."""
    solution_patterns: list[str] = list(SOLUTION_PATTERNS) if patterns is None else patterns
    return [
      p
      for p in self.scan_files(directory, patterns=solution_patterns, recursive=recursive)
      if is_solution_file(p)
    ]

  def scan_classified(self, directory: str, recursive: bool = True) -> dict[str, list[str]]:
    """Scan ``directory`` and partition discovered files into ``problems`` and ``solutions``."""
    return {
      "problems": self.scan_problem_files(directory, recursive=recursive),
      "solutions": self.scan_solution_files(directory, recursive=recursive),
    }

  def _get_file_info(self, file_path: Path) -> dict[str, Any]:
    """
    Get file information and metadata.

    Args:
        file_path: Path object for file

    Returns:
        dictionary with file information
    """
    stat: stat_result = file_path.stat()
    file_role: Literal["problem", "solution"] = "solution" if is_solution_file(file_path) else "problem"

    return {
      "file_path": str(file_path),
      "file_name": file_path.name,
      "file_extension": file_path.suffix,
      "file_size": stat.st_size,
      "file_role": file_role,
      "problem_type": self._detect_problem_type(file_path.suffix),
      "parent_directory": file_path.parent.name,
    }

  def _detect_problem_type(self, extension: str) -> str:
    """
    Detect problem type from file extension.

    Args:
        extension: File extension (e.g., '.tsp')

    Returns:
        Problem type string
    """
    type_map: dict[str, str] = {
      ".tsp": "TSP",
      ".vrp": "VRP",
      ".atsp": "ATSP",
      ".hcp": "HCP",
      ".sop": "SOP",
      ".tour": "TOUR",
      ".sol": "SOL",
    }

    return type_map.get(extension.lower(), "UNKNOWN")

  def get_file_count(self, directory: str, patterns: list[str] | None = None) -> int:
    """
    Get count of matching files without loading them.

    Args:
        directory: Directory path to scan
        patterns: File patterns to match

    Returns:
        Number of matching files
    """
    return len(self.scan_files(directory, patterns))
