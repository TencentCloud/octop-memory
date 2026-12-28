# Test Rules (`tests/`)

Scoped validation rules for `octop-memory`. Supplements root [AGENTS.md](../AGENTS.md). Commands by change scope are in [TEST_MATRIX](../docs/agent/TEST_MATRIX.md).

## SQLite and PostgreSQL Parity

Both are supported production memory backends. Changes to public reads/writes, persistence orchestration, backend contracts, schema, SQL, transactions, FTS, or lifecycle must:

1. Maintain both implementations and validate the same behavior assertions, preferably in `tests/test_backend_parity.py`.
2. Use a real dedicated PostgreSQL database through `TEST_POSTGRES_DSN`; confirm relevant PG cases did not skip.
3. Explicitly reject the other backend for deliberately backend-specific capabilities, documenting the reason in [KNOWN_RISKS](../docs/agent/KNOWN_RISKS.md).

## Documentation and Boundary Checks

- `tests/test_agent_docs.py` pins the allowed files in `docs/` and `docs/agent/`, requires English-only maintainer docs, forbids calendar dates and personal paths in public docs, and checks local links. Do not add or remove files there without updating the test.
- `tests/test_architecture_boundaries.py` enforces layer import bans and checks that PROJECT_MAP uses the current package layout.
- When adding/moving files or changing headings, update navigation, local links, and heading anchors; check public-document coverage, directory contracts, and the sdist allowlist in `pyproject.toml`.

## Hygiene

- Use generic placeholders and temporary databases. Never commit personal paths, runtime records, credentials, memory exports, or real databases.
- Run focused tests before the full gate. If the environment or an existing issue prevents validation, report failures/skips and reproduction commands without claiming success.
