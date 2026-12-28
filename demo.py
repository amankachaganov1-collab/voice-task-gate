"""Run: python demo.py"""
import tempfile
from pathlib import Path

from voice_gate import TaskEvidence, VoiceTaskGate, WriterTimeoutError


def main() -> None:
    calls_made = {"count": 0}

    def crm_ok(ev: TaskEvidence) -> str:
        calls_made["count"] += 1
        return f"CRM-{calls_made['count']:03d}"

    def crm_timeout(_ev: TaskEvidence) -> str:
        calls_made["count"] += 1
        raise WriterTimeoutError("504 Gateway Timeout after socket write")

    with tempfile.TemporaryDirectory() as tmp:
        gate = VoiceTaskGate(Path(tmp) / "voice.db", max_amount_cents=50_000, daily_cap_cents=60_000)

        scenarios = [
            (
                "missing disclosure",
                TaskEvidence("C1", "plan-1", "U1", "1990-05-14", 15_000, "2027-01-05", {"recording_disclosure": 1}, 4, True),
                crm_ok,
            ),
            (
                "consent before readback",
                TaskEvidence("C2", "plan-1", "U2", "1990-05-14", 15_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 5}, 3, True),
                crm_ok,
            ),
            (
                "barge-in after consent",
                TaskEvidence("C3", "plan-1", "U3", "1990-05-14", 20_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True, last_term_change_turn=6),
                crm_ok,
            ),
            (
                "ambiguous DOB format",
                TaskEvidence("C4", "plan-1", "U4", "05/14/1990", 15_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True),
                crm_ok,
            ),
            (
                "valid first write",
                TaskEvidence("C5", "plan-1", "U5", "1990-05-14", 25_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True),
                crm_ok,
            ),
            (
                "duplicate callback retry",
                TaskEvidence("C5", "plan-1", "U5", "1990-05-14", 25_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True),
                crm_ok,
            ),
            (
                "CRM 504 timeout",
                TaskEvidence("C6", "plan-1", "U6", "1988-11-02", 25_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True),
                crm_timeout,
            ),
            (
                "retry after 504",
                TaskEvidence("C6", "plan-1", "U6", "1988-11-02", 25_000, "2027-01-05", {"recording_disclosure": 1, "terms_readback": 3}, 4, True),
                crm_ok,
            ),
        ]

        print(f"{'scenario':<26} {'status':<22} {'exec':<6} detail")
        print("-" * 96)
        for label, ev, writer in scenarios:
            res = gate.complete_task(ev, writer)
            print(f"{label:<26} {res.status:<22} {str(res.executed):<6} {res.detail}")

        print("-" * 96)
        print(f"External CRM calls executed: {calls_made['count']} | Daily reserved cents: {gate.daily_reserved_cents('2026-12-28')}")


if __name__ == "__main__":
    main()
