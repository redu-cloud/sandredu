## What and why

## How it was checked

<!-- Tests run, measurements taken (with where the numbers are recorded). Label claims as measured, code or inferred. -->

- [ ] `python -m pytest -q -p no:cacheprovider tests` passes
- [ ] A fix comes with a test that fails on the code before it
- [ ] Configuration or policy changes: samples regenerated (`oslo-config-generator`, `oslopolicy-sample-generator`)
- [ ] Database changes: an alembic migration in `sandredu/db/migration/versions/`
- [ ] Docs updated (README, `docs/`), no em or en dashes
