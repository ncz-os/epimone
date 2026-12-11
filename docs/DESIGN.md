# One persistence engine for MNEMOS and Hive (approved by the operator 2026-11-29)

## Intent
Operator 2026-11-29: "we want the mnemos persistence engine and the hive engine to be the same engine, so if
necessary, make it a new repo that is vendored". Also: no feature removal; every backend stays maintained.

## What exists today (measured)
| | MNEMOS (EPIMONE, `mnemos/persistence`, v7.3.2) | Hive (`hive/persistence`, main) |
|---|---|---|
| Size | ~60.7k lines (base 4.9k, sqlite 10k, postgres 9k, oracle 10.5k, db2 6.8k, mysql 9.9k, mariadb 1.7k) | ~7.5k lines |
| Backends | SQLite, PostgreSQL, Oracle, Db2, MySQL, MariaDB | SQLite, PostgreSQL, Oracle, Db2, MySQL/MariaDB |
| Contract | one `abc.ABC` repository facade per domain surface | one `HiveMindRepository` ABC |
| SQL strategy | hand-written SQL per backend; migrations as per-backend SQL files (`schema.py` renders/splits them) | one SQLite reference SQL/DDL, translated per backend (`dialect.py`: placeholders, upserts, DDL) plus backend overrides |
| Drivers | asyncpg, aiosqlite, oracledb, ibm_db_dbi, aiomysql | same family (asyncpg/aiosqlite/oracledb/ibm_db_dbi/aiomysql) |
| Coupling | `base.py` imports `fastapi.HTTPException` and `mnemos.core.auth_context` | imports only `hive.*` persistence helpers |

Both already solve the same hard problems separately: driver import gating, connection/pool/transaction
borrowing, placeholder and upsert dialects, CLOB/LOB and JSON handling on Oracle/Db2, row-count and
insert-id quirks per driver, statement splitting, contract tests per backend.

## Approaches
1. **Shared engine core, domain stays in each product (recommended).** New repo `epimone` (the layer's
   existing name) holds what is not domain: backend registry + driver gating, connection/pool/transaction
   protocol, dialect translation (placeholders, upserts, DDL types, JSON/LOB binding), statement splitting
   and migration runner, row/cursor normalisation, error classification, and a backend contract test kit
   that runs against every backend. MNEMOS and Hive each keep their own domain repositories (memories,
   jobs) and build them on the engine. Vendored into both repos at a pinned tag.
   Trade-off: one engine to fix per driver quirk; migration is incremental (backend by backend, surface by
   surface) with each product's existing contract tests as the safety net.
2. **One repo for engine and both domains.** Couples MNEMOS and Hive releases and drags 60k lines of memory
   domain into Hive. Rejected.
3. **Hive depends on MNEMOS EPIMONE as-is.** EPIMONE's base imports FastAPI and MNEMOS auth, so Hive would
   pull MNEMOS internals; its hand-written SQL does not fit Hive's reference-DDL translation. Rejected,
   though step 1 of approach 1 is exactly the decoupling this would need.

## Proposed design (approach 1)
- **Repo:** `epimone`, developed on the private source repository and published to the public forges as reviewed snapshots after the secret and idempotency scans.
- **Vendoring:** a pinned copy under `vendor/epimone/` in graeae-hive and mnemos (git subtree or a
  `scripts/vendor_epimone.sh <tag>` that copies a tagged tree and records the tag + hash in
  `vendor/epimone/VERSION`), plus a CI/test check that the vendored tree matches its tag. No runtime
  network fetch; the image and the bus deploy carry the code.
- **Engine API (first cut):** `epimone.backends` (registry, DSN parsing, driver gating per backend),
  `epimone.connection` (async connection + transaction protocol, borrowed-transaction semantics),
  `epimone.dialect` (Hive's translator generalised: placeholders, upserts, DDL, JSON/LOB binds),
  `epimone.migrate` (statement splitting, per-backend migration rendering from MNEMOS `schema.py`),
  `epimone.errors` (integrity/duplicate/retryable classification), `epimone.testing` (backend fixtures
  and contract-test helpers).
- **Order of work:**
  1. Create `epimone` from the shared, domain-free pieces (Hive `dialect.py` + driver gating, MNEMOS
     `schema.py` statement splitting/migration rendering, both products' LOB/JSON bind helpers), with the
     union of both products' dialect/driver tests. No behaviour change.
  2. Vendor into Hive; switch `hive/persistence` backends to engine primitives one backend at a time;
     Hive contract tests (`tests/persistence_contract`) must stay identical per backend.
  3. Decouple EPIMONE `base.py` from FastAPI/auth (exceptions mapped at the API layer), vendor into
     MNEMOS, switch MNEMOS backends to the engine primitives one at a time behind its contract tests.
  4. Retire the duplicated helpers in each product only after both use the engine (superseded code only,
     per the 11-29 rule).
- **Non-goals:** no change to either product's domain schema or public API; no backend dropped; no data
  migration.
- **Risks:** Oracle/Db2 LOB and row-count quirks differ subtly between the two implementations: the union
  of both test suites is the gate. MNEMOS and Hive release cadences differ: vendoring at a tag keeps each
  product on its own pin.

## Operator decisions (2026-11-29)
1. Repo name: `epimone`.
2. Vendoring: tagged copy under `vendor/epimone/` with a `VERSION` file (tag + tree hash) and a drift test.
3. First adopter: Hive, then MNEMOS.
