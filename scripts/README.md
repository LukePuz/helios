# scripts/

Offline readouts, checks and dev tools. None of them run in the live stack
unless a beat entry in `celery_app.py` names them.

## Running a database readout

The readouts (`*_readout.py`, `big_move_coverage.py`, `batch_verify.py` and
others) read the database through the repo's own `db` module. They never
open a connection of their own. Run them from this checkout against the
deployed clone:

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        ~/trading_bot/scripts/<name>.py [args]

- `db_root()` picks where `db` is imported from: the working directory when
  it holds a `db.py`, otherwise this checkout. Run with `env -C` as above,
  and `db` loads the deployed clone's own environment. The script never
  reads or prints it.
- The readouts refuse to run unless `SUPABASE_PORT` is `6543`, the
  transaction pooler. A session-mode connection counts against the bot's
  own session cap.
- Reads happen in one transaction opened `READ ONLY` with a statement
  timeout, and are then rolled back.
- Scripts with a quiet window refuse to read between 04:50 and 05:12 ET,
  while the stack starts.
- Import only `db`. Never import `agents.*` or other runtime modules from
  the deployed clone outside pytest: some of them load its configuration
  and start clients when imported.
- Some older scripts still import `agents.*`.
  `tests/test_scripts_readme_rules.py` lists them by name and fails on any
  new one, or on a database readout without the port check.
- Output is percentages, counts and labels. Never print balances, account
  identifiers, share counts or prices.

## Bar data

`price_history` can hold NaN or infinite bars. Readouts that read bars use
`_bar_qa.py` (`is_finite`, `flag_line`): they count and name non-finite
values and never drop or change a bar.

## Tests

Each readout has a test file under `tests/` that pins the git head and the
clock passed to the readout, so its output is reproducible. Run targeted
files only while the stack is up:

    env -C ~/trading_bot REDIS_URL=redis://127.0.0.1:1/0 nice -n 19 \
        ~/Desktop/trading_bot/venv/bin/python -m pytest -q tests/test_<name>.py
