from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest

from voice_gate import TaskEvidence, VoiceTaskGate, WriterRejectedError, WriterTimeoutError


def _valid_ev(call_id="C1", intent_key="plan-1", amount=15_000, **overrides):
    data = dict(
        call_id=call_id,
        intent_key=intent_key,
        customer_id="U1",
        date_of_birth="1990-05-14",
        amount_cents=amount,
        effective_date="2027-01-05",
        disclosures={"recording_disclosure": 1, "terms_readback": 3},
        consent_turn=4,
        consent_granted=True,
        last_term_change_turn=2,
        day="2026-12-28",
    )
    data.update(overrides)
    return TaskEvidence(**data)


@pytest.fixture()
def gate(tmp_path):
    return VoiceTaskGate(
        tmp_path / "voice.db",
        max_amount_cents=50_000,
        daily_cap_cents=60_000,
        today=date(2026, 12, 28),
    )


def test_valid_call_commits_once(gate):
    calls = []
    out = gate.complete_task(_valid_ev(), lambda ev: (calls.append(ev.call_id) or "CRM-1"))
    assert out.executed is True
    assert out.status == "COMMITTED"
    assert out.external_id == "CRM-1"
    assert len(calls) == 1


def test_default_daily_cap_is_zero(tmp_path):
    g = VoiceTaskGate(tmp_path / "zero.db")
    calls = []
    out = g.complete_task(_valid_ev(amount=100), lambda ev: (calls.append(1) or "X"))
    assert out.status == "OVER_CAP"
    assert len(calls) == 0


def test_missing_consent_blocked(gate):
    out = gate.complete_task(_valid_ev(consent_granted=False), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_missing_consent_turn_blocked(gate):
    out = gate.complete_task(_valid_ev(consent_turn=None), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_empty_required_disclosures_fails_closed(tmp_path):
    g = VoiceTaskGate(tmp_path / "nodisc.db", required_disclosures=(), daily_cap_cents=100_000)
    out = g.complete_task(_valid_ev(), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_missing_disclosure_blocked(gate):
    out = gate.complete_task(_valid_ev(disclosures={"recording_disclosure": 1}), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_disclosure_after_consent_blocked(gate):
    out = gate.complete_task(_valid_ev(disclosures={"recording_disclosure": 1, "terms_readback": 5}, consent_turn=4), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_disclosure_same_turn_as_consent_blocked(gate):
    out = gate.complete_task(_valid_ev(disclosures={"recording_disclosure": 1, "terms_readback": 4}, consent_turn=4), lambda _: "X")
    assert out.status == "BLOCKED_CONSENT"


def test_barge_in_term_change_after_consent_requires_reconfirmation(gate):
    out = gate.complete_task(_valid_ev(consent_turn=4, last_term_change_turn=5), lambda _: "X")
    assert out.status == "NEEDS_RECONFIRMATION"


@pytest.mark.parametrize("bad_dob", ["05/14/1990", "14-05-1990", "2026-02-30", "2027-01-01", ""])
def test_invalid_dob_blocked(gate, bad_dob):
    out = gate.complete_task(_valid_ev(date_of_birth=bad_dob), lambda _: "X")
    assert out.status == "INVALID_DOB"


def test_invalid_effective_date_blocked(gate):
    out = gate.complete_task(_valid_ev(effective_date="01/05/2027"), lambda _: "X")
    assert out.status == "INVALID_DOB"


def test_single_call_over_cap_blocked(gate):
    out = gate.complete_task(_valid_ev(amount=50_001), lambda _: "X")
    assert out.status == "OVER_CAP"


def test_negative_amount_blocked(gate):
    out = gate.complete_task(_valid_ev(amount=-1), lambda _: "X")
    assert out.status == "OVER_CAP"


def test_duplicate_callback_blocked(gate):
    calls = []
    assert gate.complete_task(_valid_ev(), lambda _: (calls.append(1) or "CRM-1")).status == "COMMITTED"
    out2 = gate.complete_task(_valid_ev(), lambda _: (calls.append(1) or "CRM-2"))
    assert out2.status == "BLOCKED_DUPLICATE"
    assert len(calls) == 1


def test_timeout_locks_intent_and_holds_daily_cap(gate):
    def boom(_):
        raise WriterTimeoutError("504 timeout")

    out1 = gate.complete_task(_valid_ev("C1", amount=40_000), boom)
    assert out1.status == "UNKNOWN_TIMEOUT"
    assert gate.daily_reserved_cents("2026-12-28") == 40_000

    # Retrying same intent stays locked.
    calls = []
    out2 = gate.complete_task(_valid_ev("C1", amount=40_000), lambda _: (calls.append(1) or "CRM-2"))
    assert out2.status == "BLOCKED_UNKNOWN"
    assert len(calls) == 0

    # Another call cannot spend past daily cap while UNKNOWN holds 40k of 60k.
    out3 = gate.complete_task(_valid_ev("C2", amount=25_000), lambda _: "CRM-3")
    assert out3.status == "OVER_CAP"


def test_definite_rejection_releases_daily_cap(gate):
    def reject(_):
        raise WriterRejectedError("400 invalid account")

    out1 = gate.complete_task(_valid_ev("C1", amount=40_000), reject)
    assert out1.status == "REJECTED_DEFINITE"
    assert gate.daily_reserved_cents("2026-12-28") == 0

    # New call can proceed because definite rejection did not spend budget.
    out2 = gate.complete_task(_valid_ev("C2", amount=40_000), lambda _: "CRM-2")
    assert out2.status == "COMMITTED"


def test_operator_resolve_unknown_not_applied_releases_cap(gate):
    gate.complete_task(_valid_ev("C1", amount=45_000), lambda _: (_ for _ in ()).throw(WriterTimeoutError("timeout")))
    assert gate.daily_reserved_cents("2026-12-28") == 45_000
    assert gate.resolve_unknown("C1", "plan-1", actually_applied=False, note="verified absent") is True
    assert gate.daily_reserved_cents("2026-12-28") == 0


def test_operator_resolve_unknown_applied_marks_committed(gate):
    gate.complete_task(_valid_ev("C1", amount=20_000), lambda _: (_ for _ in ()).throw(WriterTimeoutError("timeout")))
    assert gate.resolve_unknown("C1", "plan-1", actually_applied=True, external_id="CRM-99") is True
    assert gate.daily_reserved_cents("2026-12-28") == 20_000
    # Duplicate still blocked.
    assert gate.complete_task(_valid_ev("C1", amount=20_000), lambda _: "CRM-100").status == "BLOCKED_DUPLICATE"


def test_parallel_callbacks_write_once(gate):
    calls = []
    ev = _valid_ev("RACE-1", "plan-1", amount=10_000)

    def writer(_):
        calls.append(1)
        return "CRM-RACE"

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(lambda _: gate.complete_task(ev, writer), range(16)))
    assert len(calls) == 1
    assert sum(1 for o in outcomes if o.status == "COMMITTED") == 1
    # Concurrent callers arriving while the first call is still IN_FLIGHT get BLOCKED_UNKNOWN; later ones get BLOCKED_DUPLICATE.
    assert sum(1 for o in outcomes if not o.executed and o.status in {"BLOCKED_DUPLICATE", "BLOCKED_UNKNOWN"}) == 15
