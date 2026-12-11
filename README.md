# epimone

Epimone provides SQL dialect translation, driver selection, migration rendering and splitting, JSON/LOB
binding, error classification and pytest contract helpers for SQLite, PostgreSQL, Oracle, IBM Db2 and
MySQL/MariaDB. Run the standalone suite with `uv run pytest`.

Hive and MNEMOS currently use their own persistence code. Hive will be the first to vendor a tagged copy.
The [Stage 1 inventory](docs/STAGE1.md) maps functions to their sources and describes the vendoring procedure
in the [approved design](docs/DESIGN.md).

## License

Apache License 2.0, the same license as MNEMOS. See `LICENSE`.
