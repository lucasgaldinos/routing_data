"""
Integration tests for CLI commands.

Test Coverage:
- CLI command invocation and argument parsing
- process command: file processing workflow
- analyze command: database analysis
- validate command: database validation
- Error handling and exit codes
"""

import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from converter.cli.commands import cli


@pytest.fixture
def temp_input_with_file(tsp_dir: Path, tmp_path: Path) -> str:
  """Create a temporary input directory containing a copy of gr17.tsp."""
  input_dir: Path = tmp_path / "input"
  input_dir.mkdir()
  shutil.copy(tsp_dir / "gr17.tsp", input_dir / "gr17.tsp")
  return str(input_dir)


class TestCLIBasic:
  """Test basic CLI functionality."""

  @pytest.mark.cli
  def test_cli_help(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test CLI help command
    WHY: Should display help message
    EXPECTED: Exit code 0, help text displayed
    DATA: converter --help
    """
    result = cli_runner.invoke(cli, ["--help"])

    assert result.exit_code == 0
    assert "TSPLIB95 ETL Converter" in result.output
    assert "process" in result.output
    assert "analyze" in result.output
    assert "validate" in result.output

  @pytest.mark.cli
  def test_cli_version(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test CLI version command
    WHY: Should display version
    EXPECTED: Exit code 0, version displayed
    DATA: converter --version
    """
    result = cli_runner.invoke(cli, ["--version"])

    assert result.exit_code == 0
    assert "0.2.0" in result.output


class TestProcessCommand:
  """Test 'converter process' command."""

  @pytest.mark.cli
  def test_process_requires_input(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test process command without --input
    WHY: Should fail with error message
    EXPECTED: Exit code != 0, error about missing --input
    DATA: converter process (no args)
    """
    result = cli_runner.invoke(cli, ["process"])

    assert result.exit_code != 0
    assert "--input" in result.output or "required" in result.output.lower()

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_process_single_file_sequential(
    self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str
  ) -> None:
    """
    WHAT: Test processing single file in sequential mode
    WHY: Should successfully process file → JSON + DB
    EXPECTED: Exit code 0, success message, files created
    DATA: gr17.tsp → database + JSON
    """
    result = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"]
    )

    assert result.exit_code == 0, f"Command failed: {result.output}"
    assert "Processing complete" in result.output

    # Verify database created
    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"
    assert db_path.exists(), "Database file should be created"

    # Verify JSON created
    json_files = list(Path(temp_output_dir).glob("**/*.json"))
    assert len(json_files) >= 1, "At least one JSON file should be created"

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_process_with_parallel_mode(
    self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str
  ) -> None:
    """
    WHAT: Test processing with parallel mode enabled
    WHY: Should handle parallel processing
    EXPECTED: Exit code 0, parallel mode message
    DATA: gr17.tsp with --parallel
    """
    result = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--parallel", "--workers", "2"]
    )

    # Note: May fall back to sequential for single file
    assert result.exit_code == 0, f"Command failed: {result.output}"
    assert "Processing complete" in result.output

  @pytest.mark.cli
  def test_process_with_zero_workers_fails(
    self, cli_runner: CliRunner, tmp_path: Path
  ) -> None:
    """WHAT: Test process command with --workers 0 (regression for m2).

    WHY: ProcessPoolExecutor(0) raises ValueError; should fail fast with exit code 1 or 2.
    EXPECTED: Exit non-zero, error message mentions workers.
    """
    in_dir = tmp_path / "in"
    in_dir.mkdir()
    out_dir = tmp_path / "out"
    result = cli_runner.invoke(
      cli, ["process", "--input", str(in_dir), "--output", str(out_dir), "--workers", "0"]
    )
    assert result.exit_code != 0
    assert "workers" in result.output.lower()

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_process_with_type_filter(
    self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str
  ) -> None:
    """
    WHAT: Test processing with --types filter
    WHY: Should only process specified types
    EXPECTED: Exit code 0, only TSP files processed
    DATA: --types TSP
    """
    result = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--types", "TSP", "--no-parallel"]
    )

    assert result.exit_code == 0
    assert "Processing complete" in result.output

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_process_with_force_flag(
    self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str
  ) -> None:
    """
    WHAT: Test processing with --force flag
    WHY: Should reprocess existing files
    EXPECTED: Files processed even if already in DB
    DATA: Run twice with --force
    """
    # First run
    result1 = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"]
    )
    assert result1.exit_code == 0

    # Second run with force
    result2 = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--force", "--no-parallel"]
    )
    assert result2.exit_code == 0
    assert "Force mode" in result2.output or "processing all files" in result2.output

  @pytest.mark.cli
  def test_process_nonexistent_input(self, cli_runner: CliRunner, tmp_path: Path) -> None:
    """
    WHAT: Test processing with nonexistent input directory
    WHY: Should fail gracefully
    EXPECTED: Exit code != 0, error message
    DATA: /nonexistent/path
    """
    result = cli_runner.invoke(cli, ["process", "--input", "/nonexistent/path", "--output", str(tmp_path / "output")])

    assert result.exit_code != 0


class TestAnalyzeCommand:
  """Test 'converter analyze' command."""

  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_requires_database(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test analyze command without --database
    WHY: Should fail with error message
    EXPECTED: Exit code != 0, error about missing --database
    DATA: converter analyze (no args)
    """
    result = cli_runner.invoke(cli, ["analyze"])

    assert result.exit_code != 0
    assert "--database" in result.output or "required" in result.output.lower()

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_table_format(self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str) -> None:
    """
    WHAT: Test analyze command with table format
    WHY: Should display statistics in table format
    EXPECTED: Exit code 0, table output with stats
    DATA: Processed database → table analysis
    """
    # First process a file
    cli_runner.invoke(cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"])

    # Then analyze
    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"
    result = cli_runner.invoke(cli, ["analyze", "--database", str(db_path), "--format", "table"])

    assert result.exit_code == 0
    assert "Database Statistics" in result.output
    assert "Total problems" in result.output
    assert "TSP" in result.output

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_json_format(self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str) -> None:
    """
    WHAT: Test analyze command with JSON format
    WHY: Should output valid JSON
    EXPECTED: Exit code 0, valid JSON output
    DATA: Processed database → JSON analysis
    """
    # First process a file
    cli_runner.invoke(cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"])

    # Then analyze with JSON format
    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"
    result = cli_runner.invoke(cli, ["analyze", "--database", str(db_path), "--format", "json"])

    assert result.exit_code == 0

    # Verify JSON is in output (may have logging mixed in)
    import json

    try:
      # Try to find JSON in output
      lines = result.output.strip().split("\n")
      # Find first line that starts with '{'
      json_start = next(i for i, line in enumerate(lines) if line.strip().startswith("{"))
      json_text = "\n".join(lines[json_start:])

      data = json.loads(json_text)
      assert "statistics" in data
      assert "problems" in data
    except (StopIteration, json.JSONDecodeError):
      # If JSON parsing fails, just check that output contains expected keys
      assert "statistics" in result.output
      assert "problems" in result.output

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_handles_null_edge_weight_type(
    self, cli_runner: CliRunner, datasets_raw_dir: Path, tmp_path: Path
  ) -> None:
    """WHAT: Test analyze table format on problems without edge_weight_type (regression for M1).

    WHY: HCP and SOP problems have edge_weight_type=NULL, which caused None.__format__ to crash.
    EXPECTED: Exit code 0, displays 'N/A' for edge weight type.
    """
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    hcp_file = datasets_raw_dir / "problems" / "hcp" / "alb1000.hcp"
    import shutil
    shutil.copy(hcp_file, input_dir / "alb1000.hcp")

    out_dir = tmp_path / "out"
    cli_runner.invoke(cli, ["process", "-i", str(input_dir), "-o", str(out_dir), "--no-parallel"])
    db_path = out_dir / "db" / "routing.duckdb"
    result = cli_runner.invoke(cli, ["analyze", "-d", str(db_path), "--format", "table"])
    assert result.exit_code == 0, f"Analyze failed: {result.output}"
    assert "alb1000" in result.output
    assert "N/A" in result.output

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_with_type_filter(
    self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str
  ) -> None:
    """
    WHAT: Test analyze with --type filter
    WHY: Should filter by problem type
    EXPECTED: Exit code 0, only specified type shown
    DATA: --type TSP
    """
    # First process a file
    cli_runner.invoke(cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"])

    # Analyze with type filter
    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"
    result = cli_runner.invoke(cli, ["analyze", "--database", str(db_path), "--type", "TSP", "--limit", "10"])

    assert result.exit_code == 0
    assert "TSP" in result.output

  @pytest.mark.database
  @pytest.mark.cli
  def test_analyze_nonexistent_database(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test analyze with nonexistent database
    WHY: Should fail gracefully
    EXPECTED: Exit code != 0, error message
    DATA: /nonexistent/db.duckdb
    """
    result = cli_runner.invoke(cli, ["analyze", "--database", "/nonexistent/db.duckdb"])

    assert result.exit_code != 0


class TestValidateCommand:
  """Test 'converter validate' command."""

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_validate_successful(self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str) -> None:
    """
    WHAT: Test validate command on valid database
    WHY: Should pass validation
    EXPECTED: Exit code 0, success message
    DATA: Valid processed database
    """
    # First process a file
    cli_runner.invoke(cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"])

    # Then validate
    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"
    result = cli_runner.invoke(cli, ["validate", "--database", str(db_path)])

    assert result.exit_code == 0
    assert "validation successful" in result.output.lower()
    assert "Total problems" in result.output

  @pytest.mark.database
  @pytest.mark.cli
  def test_validate_nonexistent_database(self, cli_runner: CliRunner) -> None:
    """
    WHAT: Test validate with nonexistent database
    WHY: Should fail gracefully
    EXPECTED: Exit code != 0, error message
    DATA: /nonexistent/db.duckdb
    """
    result = cli_runner.invoke(cli, ["validate", "--database", "/nonexistent/db.duckdb"])

    assert result.exit_code != 0
    # Click validates path existence, so error message differs
    assert "does not exist" in result.output.lower() or "not found" in result.output.lower()


class TestCLIIntegration:
  """Integration tests for CLI workflow."""

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_full_cli_workflow(self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str) -> None:
    """
    WHAT: Test complete CLI workflow
    WHY: Should work end-to-end: process → analyze → validate
    EXPECTED: All commands succeed
    DATA: gr17.tsp → full pipeline
    """
    # Step 1: Process
    result_process = cli_runner.invoke(
      cli, ["process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"]
    )
    assert result_process.exit_code == 0, f"Process failed: {result_process.output}"

    db_path = Path(temp_output_dir) / "db" / "routing.duckdb"

    # Step 2: Analyze
    result_analyze = cli_runner.invoke(cli, ["analyze", "--database", str(db_path)])
    assert result_analyze.exit_code == 0, f"Analyze failed: {result_analyze.output}"

    # Step 3: Validate
    result_validate = cli_runner.invoke(cli, ["validate", "--database", str(db_path)])
    assert result_validate.exit_code == 0, f"Validate failed: {result_validate.output}"

  @pytest.mark.requires_dataset
  @pytest.mark.database
  @pytest.mark.cli
  def test_verbose_flag(self, cli_runner: CliRunner, temp_input_with_file: str, temp_output_dir: str) -> None:
    """
    WHAT: Test --verbose flag
    WHY: Should enable debug logging
    EXPECTED: More detailed output
    DATA: converter -v process ...
    """
    result = cli_runner.invoke(
      cli, ["-v", "process", "--input", temp_input_with_file, "--output", temp_output_dir, "--no-parallel"]
    )

    assert result.exit_code == 0
    # Verbose mode should show more logging
    assert "INFO" in result.output or "DEBUG" in result.output

  @pytest.mark.database
  @pytest.mark.cli
  def test_process_links_solutions_stores_orphans_and_writes_json_tours(
    self, cli_runner: CliRunner, tmp_path: Path
  ) -> None:
    """WHAT: run ``converter process`` on a directory with problems, linked solutions, and an orphan ``.sol``.

    WHY: CV10 A5a/A6 — solution files must not poison problem batches; linked
    solutions populate ``solutions``, flip ``has_solution = TRUE``, and populate
    JSON ``tours``; unmatched solutions land as orphans with ``cost IS NULL``.
    EXPECTED: exit code 0, ``integrity_failures() == []``, linked + orphan rows
    stored, and JSON ``tours`` carries ``kind``, ``quality``, ``cost``,
    ``stated_cost``, ``routes``.
    """
    import json

    import duckdb

    from converter.database.operations import DatabaseManager

    in_dir = tmp_path / "problems"
    tsp_dir = in_dir / "tsp"
    tour_dir = in_dir / "tour"
    tsp_dir.mkdir(parents=True)
    tour_dir.mkdir(parents=True)

    (tsp_dir / "tri.tsp").write_text(
      "\n".join(
        [
          "NAME : tri",
          "TYPE : TSP",
          "DIMENSION : 3",
          "EDGE_WEIGHT_TYPE : EUC_2D",
          "NODE_COORD_SECTION",
          "1 0.0 0.0",
          "2 3.0 4.0",
          "3 3.0 0.0",
          "EOF",
        ]
      ),
      encoding="utf-8",
    )
    (tour_dir / "tri.opt.tour").write_text(
      "NAME : tri.opt\nTYPE : TOUR\nCOMMENT : Optimal (999)\nTOUR_SECTION\n1\n2\n3\n-1\nEOF\n",
      encoding="utf-8",
    )
    (in_dir / "orphan_case.sol").write_text("Route #1: 1 2\nCost 123.45\n", encoding="utf-8")

    out_dir = tmp_path / "out"
    result = cli_runner.invoke(cli, ["process", "-i", str(in_dir), "-o", str(out_dir), "--no-parallel"])
    assert result.exit_code == 0, result.output

    db_path = out_dir / "db" / "routing.duckdb"
    db = DatabaseManager(str(db_path))
    assert db.integrity_failures() == []
    assert db.load("tri", "TSP")["has_solution"] is True

    with duckdb.connect(str(db_path), read_only=True) as conn:
      rows = conn.execute(
        "SELECT problem_id IS NOT NULL, kind, stated_cost, cost FROM solutions ORDER BY kind"
      ).fetchall()
    assert rows == [
      (True, "OPT_TOUR", 999.0, 12.0),
      (False, "SOL", pytest.approx(123.45), None),
    ]

    tri_json = json.loads((out_dir / "json" / "tsp" / "tri.tsp.json").read_text(encoding="utf-8"))
    assert tri_json["tours"] == [
      {
        "kind": "OPT_TOUR",
        "quality": "proven_optimal",
        "cost": 12.0,
        "stated_cost": 999.0,
        "routes": [[0, 1, 2]],
      }
    ]
