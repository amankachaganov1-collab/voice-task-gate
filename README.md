# voice-task-gate

A regulated voice agent finishes a call and writes the agreement to your CRM. What happens when the caller changed the amount after consenting, or the CRM times out after committing?

```
python demo.py
```

Python 3.11+, standard library only (`sqlite3`), no API key, no live telephony calls.

## The idea

Wrap the task-completion callback (`on_task_complete`) with two deterministic gates before any external write fires:

1. **Chronological consent checklist** — required disclosures (`recording_disclosure`, `terms_readback`) must occur strictly before `consent_turn`. Any barge-in edit to material terms after consent invalidates prior consent (`NEEDS_RECONFIRMATION`). Dates must be strict ISO `YYYY-MM-DD`, and single-call/daily caps default to `$0` until explicitly configured.
2. **At-most-once CRM write** — claims `(call_id, intent_key)` in SQLite under `BEGIN IMMEDIATE` before calling the external API. A definite rejection releases the daily cap; a timeout or `504` locks the intent as `UNKNOWN` and keeps the budget reserved until an operator runs `resolve_unknown()`.

## Limits

- Uses structured turn indices supplied by the call harness; does not run speech-to-text or verify audio waveforms directly.
- Single SQLite file coordinates threads/workers on one host; multi-host fleets should move the same `UNIQUE(call_id, intent_key)` constraint to Postgres.
- Sample disclosure names are illustrative, not legal advice for HIPAA, TCPA, or financial regulations.

## Tests

```
pip install pytest
python -m pytest -v
python break_it.py
```

`break_it.py` breaks the gate in 12 ways, one line at a time, to confirm the test suite catches every mutation.

Built with an AI coding agent. MIT license.
