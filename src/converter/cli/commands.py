"""Command-line interface for TSPLIB95 ETL Converter."""

import json
import sys
from pathlib import Path
from typing import Any, Literal

import click

from .. import __version__
from ..core.pipeline_runner import run_processing_pipeline
from ..core.scanner import PROBLEM_PATTERNS, SOLUTION_PATTERNS, FileScanner
from ..core.solutions import candidate_solution_files
from ..database.operations import DatabaseManager
from ..output.json_writer import JSONWriter
from ..output.parquet_writer import ParquetWriter
from ..utils.logging import setup_logging
from ..utils.update import UpdateManager


@click.group()
@click.version_option(version=__version__)
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose output")
@click.pass_context
def cli(ctx: click.Context, verbose: bool) -> None:
  """TSPLIB95 ETL Converter - Convert TSPLIB/VRP instances to JSON and DuckDB."""
  ctx.ensure_object(dict)
  log_level: Literal["DEBUG", "INFO"] = "DEBUG" if verbose else "INFO"
  ctx.obj["logger"] = setup_logging(level=log_level)


@cli.command()
@click.option(
  "--input", "-i", type=click.Path(exists=True), required=True, help="Input directory containing TSPLIB files"
)
@click.option(
  "--output",
  "-o",
  type=click.Path(),
  default="./datasets",
  help="Output directory; the database is written to <output>/db/routing.duckdb "
  "(config.yaml database_path is NOT consulted; to target the canonical "
  "db/routing.duckdb, pass -o <submodule-root>)",
)
@click.option("--parallel/--no-parallel", default=True, help="Enable parallel processing (default: enabled)")
@click.option("--workers", default=4, type=int, help="Number of parallel workers (default: 4)")
@click.option("--batch-size", default=100, type=int, help="Batch size for processing (default: 100)")
@click.option("--types", multiple=True, help="Problem types to process (e.g., --types TSP --types VRP)")
@click.option("--force/--no-force", default=False, help="Force reprocessing of existing files")
@click.pass_context
def process(
  ctx: click.Context,
  input: str,
  output: str,
  parallel: bool,
  workers: int,
  batch_size: int,
  types: tuple[str, ...],
  force: bool,
) -> None:
  """
  Process TSPLIB files and generate database output.

  Examples:
      converter process -i datasets_raw/problems -o datasets/
      converter process --input datasets_raw/problems --parallel --workers 8
      converter process --types TSP --types VRP --force
  """
  logger = ctx.obj["logger"]

  try:
    if workers <= 0:
      raise click.BadParameter("workers must be at least 1", param_hint="--workers")

    logger.info("Starting TSPLIB file processing")
    logger.info(f"Input directory: {input}")
    logger.info(f"Output directory: {output}")
    logger.info(f"Parallel processing: {parallel} (workers: {workers})")

    # Initialize components
    db_path: Path = Path(output) / "db" / "routing.duckdb"
    db_manager = DatabaseManager(str(db_path), logger)
    update_manager = UpdateManager(db_manager, logger)
    scanner = FileScanner(batch_size=batch_size, logger=logger)
    json_writer = JSONWriter(str(Path(output) / "json"), logger=logger)

    # Get file patterns, partitioning problems and solutions (CV10 A5a)
    if types:
      prob_types = [t for t in types if t.upper() not in {"TOUR", "SOL"}]
      sol_types = [t for t in types if t.upper() in {"TOUR", "SOL"}]
      patterns = [f"*.{t.lower()}" for t in prob_types]
      sol_patterns = [f"*.{t.lower()}" for t in sol_types]
    else:
      patterns = list(PROBLEM_PATTERNS)
      sol_patterns = list(SOLUTION_PATTERNS)

    # Scan for files from multiple sources
    logger.info(f"Scanning for files with patterns: {patterns}")
    file_list: list[str] = []
    solution_files: list[str] = []

    if patterns:
      files_from_input = scanner.scan_problem_files(directory=input, patterns=patterns)
      file_list.extend(files_from_input)
      logger.info(f"Found {len(files_from_input)} problem files in {input}")
    if sol_patterns:
      solution_files.extend(scanner.scan_solution_files(directory=input, patterns=sol_patterns))

    # Additional CVRPLIB directory (if exists and distinct from input)
    # Calculate path: datasets_raw/zips/all_problems -> datasets_raw -> datasets_raw/cvrplib
    input_path = Path(input)
    raw_base: Path = input_path.parent.parent if "all_problems" in str(input_path) else input_path.parent
    cvrplib_path: Path = raw_base / "cvrplib"
    if cvrplib_path.exists() and cvrplib_path.resolve() != input_path.resolve():
      if patterns:
        files_from_cvrplib = scanner.scan_problem_files(str(cvrplib_path), patterns=patterns)
        file_list.extend(files_from_cvrplib)
        logger.info(f"Found {len(files_from_cvrplib)} problem files in {cvrplib_path}")
      if sol_patterns:
        solution_files.extend(scanner.scan_solution_files(str(cvrplib_path), patterns=sol_patterns))

    # Forward-discover candidate solutions for scanned problems when --types filtered out solution patterns
    if types and not sol_patterns:
      for prob_path in file_list:
        solution_files.extend(str(c) for c in candidate_solution_files(prob_path))

    # Filter out MDVRP files (exclude datasets_raw/umalaga/mdvrp/)
    file_list = [f for f in file_list if "/mdvrp/" not in f and "/mdvrp-converted/" not in f]
    # Deduplicate solution files deterministically
    seen_solutions: set[str] = set()
    deduped_solutions: list[str] = []
    for sol_path in solution_files:
      if "/mdvrp/" in sol_path or "/mdvrp-converted/" in sol_path:
        continue
      resolved_sol = str(Path(sol_path).resolve())
      if resolved_sol not in seen_solutions:
        seen_solutions.add(resolved_sol)
        deduped_solutions.append(sol_path)
    solution_files = deduped_solutions

    logger.info(
      f"Total: {len(file_list)} problem files and {len(solution_files)} solution files to process (MDVRP excluded)"
    )

    if not file_list and not solution_files:
      logger.warning("No files found to process")
      return

    # Check for updates if not forcing (problems tracked in file_tracking)
    if not file_list:
      files_to_process: list[str] = []
    elif not force:
      logger.info("Checking for changed files...")
      update_stats = update_manager.perform_incremental_update(file_list, force=False)
      files_to_process = update_stats["processed"]
      logger.info(
        f"Files to process: {len(files_to_process)} "
        f"(new: {update_stats['new_files']}, "
        f"modified: {update_stats['modified_files']}, "
        f"skipped: {len(update_stats['skipped'])})"
      )
    else:
      files_to_process = file_list
      logger.info("Force mode: processing all files")

    if not files_to_process and not solution_files:
      logger.info("No files need processing")
      return

    pipeline_res = run_processing_pipeline(
      files_to_process=files_to_process,
      solution_files=solution_files,
      all_problem_paths=file_list,
      output_dir=output,
      workers=workers,
      parallel=parallel,
      batch_size=batch_size,
      db_manager=db_manager,
      json_writer=json_writer,
      logger=logger,
    )

    results = pipeline_res["parallel_results"]
    batch_result = pipeline_res["db_batch_result"] or {"total_inserted": 0, "total_failed": 0}
    sol_batch_result = pipeline_res["sol_batch_result"] or {
      "total_inserted": 0,
      "total_skipped": 0,
      "total_failed": 0,
    }
    solution_payloads = pipeline_res["solution_payloads"]
    json_write_successful = pipeline_res["json_successful"]
    json_write_failed = pipeline_res["json_failed"]
    effective_workers = pipeline_res["effective_workers"]
    use_processes = pipeline_res["use_processes"]

    orphan_count = sum(1 for p in solution_payloads if p["problem_id"] is None)
    logger.info(f"Database writes: {batch_result['total_inserted']} successful, {batch_result['total_failed']} failed")
    logger.info(
      "Solution writes: %d inserted, %d skipped, %d failed (%d orphan)",
      sol_batch_result["total_inserted"],
      sol_batch_result["total_skipped"],
      sol_batch_result["total_failed"],
      orphan_count,
    )
    logger.info(f"JSON writes: {json_write_successful} successful, {json_write_failed} failed")

    # Log results with mode indicator
    mode = "Parallel" if effective_workers > 1 else "Sequential"
    executor_type = "(ProcessPoolExecutor)" if use_processes else "(ThreadPoolExecutor)"
    logger.info(f"{mode} processing completed {executor_type}:")
    logger.info(f"  Successful: {results['successful']}")
    logger.info(f"  Failed: {results['failed']}")
    logger.info(f"  Time: {results['processing_time']:.2f}s")
    if effective_workers > 1:
      logger.info(f"  Throughput: {results['throughput']:.2f} files/sec")

    # Show final statistics
    stats: dict[str, Any] = db_manager.get_problem_stats()
    logger.info("Database statistics:")
    logger.info(f"  Total problems: {stats['total_problems']}")
    for type_stat in stats["by_type"]:
      logger.info(
        f"  {type_stat['type']}: {type_stat['count']} problems "
        f"(avg dim: {type_stat['avg_dimension']}, "
        f"max dim: {type_stat['max_dimension']})"
      )

    click.echo(message=f"\n✓ Processing complete. Database: {db_path}")

  except Exception as e:
    logger.error(f"Processing failed: {e}", exc_info=True)
    click.echo(message=f"✗ Error: {e}", err=True)
    sys.exit(1)


@cli.command()
@click.option(
  "--database",
  "-d",
  type=click.Path(exists=True),
  default="./db/routing.duckdb",
  help="Database file to validate (default: ./db/routing.duckdb)",
)
@click.pass_context
def validate(ctx: click.Context, database: str) -> None:
  """
  Validate database integrity and data quality.

  Runs real SQL checks over the schema-v2 tables (``M11``): hub/text-table
  joins in both directions, EXPLICIT matrix presence and dimensions,
  coordinate-array dimensions, and ``solutions`` foreign keys. Exits with
  status 1 as soon as any check reports a violation.
  """
  logger = ctx.obj["logger"]

  try:
    logger.info(f"Validating database: {database}")

    if not Path(database).exists():
      click.echo(f"✗ Database not found: {database}", err=True)
      sys.exit(1)

    db_manager = DatabaseManager(database, logger)
    stats = db_manager.get_problem_stats()
    failures = db_manager.integrity_failures()

    click.echo(f"\nDatabase: {database}")
    click.echo(f"  Total problems: {stats['total_problems']}")

    if failures:
      click.echo(f"✗ Validation failed: {len(failures)} violation(s)", err=True)
      for failure in failures:
        click.echo(f"  - {failure['check']}: {failure['detail']}", err=True)
      sys.exit(1)

    click.echo("\n✓ Database validation successful")

    for type_stat in stats["by_type"]:
      click.echo(f"  {type_stat['type']}: {type_stat['count']} problems")

  except SystemExit:
    raise
  except Exception as e:
    logger.error(f"Validation failed: {e}", exc_info=True)
    click.echo(f"✗ Validation error: {e}", err=True)
    sys.exit(1)


@cli.command()
@click.option("--database", "-d", required=True, type=click.Path(exists=True), help="Database file to analyze")
@click.option(
  "--type", "-t", type=click.Choice(["TSP", "VRP", "ATSP", "HCP", "SOP", "TOUR"]), help="Filter by problem type"
)
@click.option("--format", type=click.Choice(["table", "json"]), default="table", help="Output format (default: table)")
@click.option("--limit", type=int, default=20, help="Maximum number of problems to show (default: 20)")
@click.pass_context
def analyze(ctx: click.Context, database: str, type: str | None, format: str, limit: int) -> None:
  """
  Analyze processed problems and generate statistics.

  Generates comprehensive analysis:
  - Problem type distribution and size statistics
  - Problem details and characteristics
  - Data quality assessment
  """
  logger = ctx.obj["logger"]

  try:
    logger.info(f"Analyzing database: {database}")

    db_manager = DatabaseManager(db_path=database, logger=logger)

    # Get statistics
    stats = db_manager.get_problem_stats()

    if format == "json":
      # JSON output
      output = {"statistics": stats, "problems": db_manager.query_problems(problem_type=type, limit=limit)}
      click.echo(message=json.dumps(output, indent=2))

    else:
      # Table output
      click.echo(message="\n=== Database Statistics ===")
      click.echo(message=f"Total problems: {stats['total_problems']}")
      click.echo(message="\nBy type:")
      for type_stat in stats["by_type"]:
        click.echo(
          message=f"  {type_stat['type']:6} : {type_stat['count']:4} problems "
          f"(avg: {type_stat['avg_dimension']:6.1f}, "
          f"max: {type_stat['max_dimension']:5})"
        )

      # Show sample problems
      problems: list[dict[str, Any]] = db_manager.query_problems(problem_type=type, limit=limit)

      if problems:
        click.echo(f"\n=== Sample Problems (limit: {limit}) ===")
        click.echo(f"{'Name':<20} {'Type':<6} {'Dim':>5} {'Weight Type':<15}")
        click.echo("-" * 60)
        for p in problems:
          ewt = p.get("edge_weight_type") or "N/A"
          click.echo(f"{p['name']:<20} {p['type']:<6} {p['dimension']:>5} {ewt:<15}")

  except Exception as e:
    logger.error(f"Analysis failed: {e}", exc_info=True)
    click.echo(f"✗ Analysis error: {e}", err=True)
    sys.exit(1)


@cli.command()
@click.option("--output", "-o", type=click.Path(), default="config.yaml", help="Output path for configuration file")
def init(output: str) -> None:
  """
  Initialize configuration file with default settings.

  Creates a template configuration file with documented options.
  """
  config_template = """# TSPLIB95 ETL Converter Configuration

# Input settings
input_path: "./datasets_raw/problems"
file_patterns:
  - "*.tsp"
  - "*.vrp"
  - "*.atsp"
  - "*.hcp"
  - "*.sop"
  - "*.tour"

# Output settings
json_output_path: "./datasets/json"

# NOTE (2026-08-28, Task 2.6): `database_path` is the default recorded by
# `converter init` and read via `converter.config.load_config()`. The canonical
# DB for this submodule is `db/routing.duckdb` (submodule root). This value is
# NOT read by `converter process` — that command derives its DB path from the
# `-o/--output` option as `<output>/db/routing.duckdb` (default `./datasets`,
# src/converter/cli/commands.py `process`). To target the canonical DB, run:
#
#   uv run converter process -i datasets/problems -o <submodule-root>
#
# Relative paths resolve against the process CWD (load_config() does not
# resolve against this file's location).
database_path: "./db/routing.duckdb"

# Processing settings
batch_size: 100
max_workers: 4
memory_limit_mb: 2048

# Logging
log_level: "INFO"
log_file: "./logs/converter.log"
"""

  output_path = Path(output)

  if output_path.exists():
    click.confirm(f"File {output} already exists. Overwrite?", abort=True)

  output_path.write_text(config_template)
  click.echo(f"✓ Configuration file created: {output}")


@cli.command(name="export-parquet")
@click.option(
  "--database",
  "-d",
  type=click.Path(exists=True),
  default="./db/routing.duckdb",
  help="Database file to export (default: ./db/routing.duckdb)",
)
@click.option(
  "--output",
  "-o",
  type=click.Path(),
  default="./datasets/parquet",
  help="Output directory for Parquet files (default: ./datasets/parquet)",
)
@click.option(
  "--tables",
  "-t",
  multiple=True,
  help="Specific tables to export (default: all tables). Can be specified multiple times.",
)
@click.option(
  "--compression",
  "-c",
  type=click.Choice(["snappy", "gzip", "zstd", "uncompressed"]),
  default="snappy",
  help="Compression codec (default: snappy)",
)
@click.option("--info/--no-info", default=True, help="Show Parquet file information after export")
@click.pass_context
def export_parquet(
  ctx: click.Context,
  database: str,
  output: str,
  tables: tuple[str, ...],
  compression: str,
  info: bool,
) -> None:
  """
  Export database tables to Apache Parquet format.

  Parquet is a columnar storage format optimized for analytics and ML workflows.
  Supports efficient compression and is compatible with pandas, polars, DuckDB, etc.

  Examples:
      # Export all tables
      converter export-parquet -d db/routing.duckdb

      # Export specific tables
      converter export-parquet -t problems -t nodes -o ./exports/

      # Use different compression
      converter export-parquet -c zstd -o ./parquet_compressed/

      # No info display
      converter export-parquet --no-info
  """
  logger = ctx.obj["logger"]

  try:
    logger.info("Exporting database to Parquet format")
    logger.info(f"Database: {database}")
    logger.info(f"Output directory: {output}")
    logger.info(f"Compression: {compression}")

    if not Path(database).exists():
      click.echo(f"✗ Database not found: {database}", err=True)
      sys.exit(1)

    # Create Parquet writer
    writer = ParquetWriter(output_dir=output, compression=compression, logger=logger)

    # Export tables
    table_list = list(tables) if tables else None
    exported_files = writer.export_from_database(db_path=database, tables=table_list)

    # Display results
    click.echo(f"\n✓ Exported {len(exported_files)} table(s) to Parquet:")

    total_size_mb = 0.0
    for table_name, file_path in exported_files.items():
      file_size_mb = Path(file_path).stat().st_size / (1024 * 1024)
      total_size_mb += file_size_mb
      click.echo(f"  {table_name:25} → {Path(file_path).name:30} ({file_size_mb:6.2f} MB)")

    click.echo(f"\nTotal size: {total_size_mb:.2f} MB")
    click.echo(f"Output directory: {output}")

    # Show detailed info if requested
    if info and exported_files:
      click.echo("\n=== Parquet File Details ===")
      for table_name, file_path in exported_files.items():
        try:
          file_info = writer.get_parquet_info(file_path)
          click.echo(f"\n{table_name}:")
          click.echo(f"  Rows: {file_info['row_count']:,}")
          click.echo(f"  Columns: {file_info['column_count']}")
          click.echo(f"  Size: {file_info['size_mb']:.2f} MB")
          click.echo(f"  Compression: {file_info['compression']}")
        except Exception as e:
          logger.warning(f"Could not get info for {table_name}: {e}")

  except Exception as e:
    logger.error(f"Parquet export failed: {e}", exc_info=True)
    click.echo(message=f"✗ Export error: {e}", err=True)
    sys.exit(1)


@cli.command()
@click.option(
  "--database",
  "-d",
  type=click.Path(exists=True),
  default="./db/routing.duckdb",
  help="Database file to inspect (default: ./db/routing.duckdb)",
)
@click.option("--table", type=str, default=None, help="Show details for a specific table only")
@click.option("--detail/--no-detail", default=False, help="Show schema and sample data for all tables (default: off)")
@click.pass_context
def inspect(ctx: click.Context, database: str, table: str | None, detail: bool) -> None:
  """
  Inspect DuckDB database: list tables, row counts, and schemas.

  Enumerates tables generically via information_schema (no hardcoded table
  names). With --table, shows that table's schema and up to 5 sample rows.
  With --detail, shows schema for every table.

  Examples:
      converter inspect
      converter inspect --table problems
      converter inspect --detail
  """
  import duckdb

  def format_bytes(size_bytes: float) -> str:
    """Format bytes into human-readable format."""
    for unit in ["B", "KB", "MB", "GB"]:
      if size_bytes < 1024.0:
        return f"{size_bytes:.2f} {unit}"
      size_bytes /= 1024.0
    return f"{size_bytes:.2f} TB"

  try:
    db_path = Path(database)
    if not db_path.exists():
      click.echo(f"✗ Database not found: {db_path}", err=True)
      sys.exit(1)

    file_size = db_path.stat().st_size
    click.echo(f"📊 Database: {db_path}")
    click.echo(f"💾 File size: {format_bytes(file_size)}")
    click.echo("=" * 80)

    conn = duckdb.connect(str(db_path), read_only=True)
    try:
      tables = [
        row[0]
        for row in conn.execute(
          "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
      ]

      if not tables:
        click.echo("⚠️  No tables found in database")
        return

      click.echo(f"\n📋 Tables found: {len(tables)}\n")

      for name in tables:
        if table and name != table:
          continue

        click.echo(f"🔸 Table: {name}")
        click.echo("-" * 80)

        count_sql = "".join(['SELECT COUNT(*) FROM "', name, '"'])
        count_row: tuple[Any, ...] | None = conn.execute(count_sql).fetchone()
        row_count: int = count_row[0] if count_row is not None else 0
        click.echo(f"   Rows: {row_count:,}")

        schema = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
        click.echo(f"   Columns: {len(schema)}")

        show_schema = detail or (table and name == table)
        if show_schema:
          click.echo("\n   Schema:")
          for _col_id, col_name, col_type, not_null, default, pk in schema:
            null_str = "NOT NULL" if not_null else "NULL"
            pk_str = " PRIMARY KEY" if pk else ""
            default_str = f" DEFAULT {default}" if default else ""
            click.echo(f"      {col_name:<30} {col_type:<15} {null_str}{pk_str}{default_str}")

        if show_schema and row_count > 0:
          click.echo("\n   Sample data (first 5 rows):")
          columns = [row[1] for row in schema]
          click.echo("  " + " | ".join(str(c) for c in columns))
          sample_sql = "".join(['SELECT * FROM "', name, '" LIMIT 5'])
          for row in conn.execute(sample_sql).fetchall():
            click.echo("  " + " | ".join(str(v) for v in row))

        click.echo()
    finally:
      conn.close()
  except Exception as e:
    logger = ctx.obj["logger"]
    logger.error(f"Inspection failed: {e}", exc_info=True)
    click.echo(f"✗ Inspection error: {e}", err=True)
    sys.exit(1)


if __name__ == "__main__":
  cli()
