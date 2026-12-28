"""Deterministic consent and at-most-once write gate for regulated voice-agent callbacks.

Pure Python 3.11+ standard library (sqlite3). No network calls, no LLM, no API keys.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class WriterTimeoutError(RuntimeError):
    """Raised when the external CRM/payment write has an ambiguous outcome (e.g. 504/timeout)."""


class WriterRejectedError(RuntimeError):
    """Raised when the external CRM/payment write was definitely rejected (e.g. 4xx validation)."""


@dataclass(frozen=True)
class TaskEvidence:
    call_id: str
    intent_key: str
    customer_id: str
    date_of_birth: str
    amount_cents: int
    effective_date: str
    disclosures: dict[str, int]  # e.g. {"recording_disclosure": 1, "terms_readback": 4}
    consent_turn: int | None
    consent_granted: bool
    last_term_change_turn: int = 0
    day: str = "2026-12-28"


@dataclass(frozen=True)
class GateOutcome:
    executed: bool
    status: str  # COMMITTED | BLOCKED_CONSENT | NEEDS_RECONFIRMATION | INVALID_DOB | OVER_CAP | BLOCKED_DUPLICATE | BLOCKED_UNKNOWN | UNKNOWN_TIMEOUT | REJECTED_DEFINITE
    detail: str
    external_id: str | None = None


def _parse_strict_iso_date(raw: str, *, allow_future: bool = True, today: date | None = None) -> tuple[date | None, str | None]:
    s = raw.strip()
    if not _ISO_DATE_RE.match(s):
        return None, f"date '{raw}' must be strict ISO YYYY-MM-DD"
    try:
        d = date.fromisoformat(s)
    except ValueError:
        return None, f"date '{raw}' is not a valid calendar date"
    if not allow_future:
        ref = today or date(2026, 12, 28)
        if d > ref:
            return None, f"date '{raw}' cannot be in the future"
    return d, None


def _evidence_hash(ev: TaskEvidence) -> str:
    payload = {
        "call_id": ev.call_id,
        "intent_key": ev.intent_key,
        "customer_id": ev.customer_id,
        "date_of_birth": ev.date_of_birth,
        "amount_cents": ev.amount_cents,
        "effective_date": ev.effective_date,
        "consent_turn": ev.consent_turn,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()


class VoiceTaskGate:
    """Thread-safe SQLite gate guarding voice-agent completion writes."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        required_disclosures: tuple[str, ...] = ("recording_disclosure", "terms_readback"),
        max_amount_cents: int = 50_000,
        daily_cap_cents: int = 0,
        today: date | None = None,
    ) -> None:
        self._db_path = str(db_path)
        self._required_disclosures = tuple(required_disclosures)
        self._max_amount_cents = max_amount_cents
        self._daily_cap_cents = daily_cap_cents
        self._today = today or date(2026, 12, 28)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS task_writes (
                        call_id TEXT NOT NULL,
                        intent_key TEXT NOT NULL,
                        day TEXT NOT NULL,
                        customer_id TEXT NOT NULL,
                        amount_cents INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        evidence_sha256 TEXT NOT NULL,
                        external_id TEXT,
                        detail TEXT,
                        PRIMARY KEY (call_id, intent_key)
                    )
                    """
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def check_preconditions(self, ev: TaskEvidence) -> GateOutcome | None:
        """Pure deterministic consent, date, and cap validation before touching SQLite."""
        # 1. Explicit consent check.
        if not ev.consent_granted or ev.consent_turn is None or ev.consent_turn < 0:
            return GateOutcome(False, "BLOCKED_CONSENT", "explicit caller consent not recorded")

        # 2. Required disclosures must precede consent turn strictly.
        if not self._required_disclosures:
            return GateOutcome(False, "BLOCKED_CONSENT", "no required disclosures configured (fail-closed)")
        for disc in self._required_disclosures:
            turn = ev.disclosures.get(disc)
            if turn is None or not isinstance(turn, int) or turn < 0:
                return GateOutcome(False, "BLOCKED_CONSENT", f"missing required disclosure '{disc}'")
            if turn >= ev.consent_turn:
                return GateOutcome(
                    False,
                    "BLOCKED_CONSENT",
                    f"disclosure '{disc}' (turn {turn}) must occur before consent (turn {ev.consent_turn})",
                )

        # 3. Barge-in / post-consent material term change invalidates prior consent.
        if ev.last_term_change_turn > ev.consent_turn:
            return GateOutcome(
                False,
                "NEEDS_RECONFIRMATION",
                f"terms changed at turn {ev.last_term_change_turn} after consent at turn {ev.consent_turn}",
            )

        # 4. Strict ISO date validation (no ambiguous MM/DD vs DD/MM).
        _, dob_err = _parse_strict_iso_date(ev.date_of_birth, allow_future=False, today=self._today)
        if dob_err:
            return GateOutcome(False, "INVALID_DOB", dob_err)
        _, eff_err = _parse_strict_iso_date(ev.effective_date, allow_future=True, today=self._today)
        if eff_err:
            return GateOutcome(False, "INVALID_DOB", f"effective_date: {eff_err}")

        # 5. Amount sanity and single-call limit.
        if ev.amount_cents < 0 or ev.amount_cents > self._max_amount_cents:
            return GateOutcome(
                False,
                "OVER_CAP",
                f"amount {ev.amount_cents} outside allowed range [0, {self._max_amount_cents}]",
            )
        return None

    def complete_task(self, ev: TaskEvidence, writer: Callable[[TaskEvidence], str]) -> GateOutcome:
        """Atomically claim (call_id, intent_key), enforce daily cap, and invoke CRM writer at most once."""
        fail = self.check_preconditions(ev)
        if fail is not None:
            return fail

        ev_hash = _evidence_hash(ev)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")

                existing = conn.execute(
                    "SELECT status, external_id, detail FROM task_writes WHERE call_id=? AND intent_key=?",
                    (ev.call_id, ev.intent_key),
                ).fetchone()
                if existing is not None:
                    st = str(existing["status"])
                    conn.execute("COMMIT")
                    if st == "UNKNOWN" or st == "IN_FLIGHT":
                        return GateOutcome(False, "BLOCKED_UNKNOWN", f"prior attempt is {st}; manual reconciliation required")
                    return GateOutcome(False, "BLOCKED_DUPLICATE", f"intent already recorded as {st}", existing["external_id"])

                # Daily cap includes COMMITTED, IN_FLIGHT, and UNKNOWN holds so timeouts cannot bypass caps.
                used_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(amount_cents), 0) AS used
                    FROM task_writes
                    WHERE day=? AND status IN ('IN_FLIGHT', 'COMMITTED', 'UNKNOWN')
                    """,
                    (ev.day,),
                ).fetchone()
                used_cents = int(used_row["used"])
                if used_cents + ev.amount_cents > self._daily_cap_cents:
                    conn.execute("COMMIT")
                    return GateOutcome(
                        False,
                        "OVER_CAP",
                        f"daily cap exceeded: used {used_cents} + {ev.amount_cents} > {self._daily_cap_cents}",
                    )

                conn.execute(
                    """
                    INSERT INTO task_writes (call_id, intent_key, day, customer_id, amount_cents, status, evidence_sha256, detail)
                    VALUES (?, ?, ?, ?, ?, 'IN_FLIGHT', ?, 'claimed before external write')
                    """,
                    (ev.call_id, ev.intent_key, ev.day, ev.customer_id, ev.amount_cents, ev_hash),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        # External write happens OUTSIDE the DB lock.
        try:
            ext_id = writer(ev)
        except WriterRejectedError as exc:
            self._update_status(ev.call_id, ev.intent_key, "REJECTED_DEFINITE", None, str(exc))
            return GateOutcome(False, "REJECTED_DEFINITE", str(exc))
        except Exception as exc:
            # Timeout, 504, dropped socket, or unknown error locks the intent and keeps budget reserved.
            self._update_status(ev.call_id, ev.intent_key, "UNKNOWN", None, f"{type(exc).__name__}: {exc}")
            return GateOutcome(False, "UNKNOWN_TIMEOUT", f"ambiguous write outcome; intent locked: {exc}")

        self._update_status(ev.call_id, ev.intent_key, "COMMITTED", ext_id, "confirmed by external writer")
        return GateOutcome(True, "COMMITTED", "write confirmed once", external_id=ext_id)

    def _update_status(self, call_id: str, intent_key: str, status: str, external_id: str | None, detail: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE task_writes SET status=?, external_id=?, detail=? WHERE call_id=? AND intent_key=?",
                    (status, external_id, detail, call_id, intent_key),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    def resolve_unknown(self, call_id: str, intent_key: str, *, actually_applied: bool, external_id: str | None = None, note: str = "") -> bool:
        """Human reconciliation endpoint for UNKNOWN intents."""
        new_status = "COMMITTED" if actually_applied else "REJECTED_DEFINITE"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE task_writes SET status=?, external_id=?, detail=? WHERE call_id=? AND intent_key=? AND status='UNKNOWN'",
                    (new_status, external_id, note or "reconciled by operator", call_id, intent_key),
                )
                conn.execute("COMMIT")
                return cur.rowcount == 1
            finally:
                conn.close()

    def daily_reserved_cents(self, day: str) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COALESCE(SUM(amount_cents), 0) AS used FROM task_writes WHERE day=? AND status IN ('IN_FLIGHT', 'COMMITTED', 'UNKNOWN')",
                    (day,),
                ).fetchone()
                return int(row["used"])
            finally:
                conn.close()
