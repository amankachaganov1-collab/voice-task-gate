"""Break the gate on purpose, one line at a time, and see whether the tests notice: python break_it.py"""
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SRC = Path(__file__).parent
MUTANTS = {
    "consent ignored": ("if not ev.consent_granted or ev.consent_turn is None or ev.consent_turn < 0:", "if False:"),
    "empty disclosures allowed": ("if not self._required_disclosures:", "if False:"),
    "missing disclosure ignored": ("if turn is None or not isinstance(turn, int) or turn < 0:", "if False:"),
    "disclosure order ignored": ("if turn >= ev.consent_turn:", "if False:"),
    "same turn disclosure allowed": ("if turn >= ev.consent_turn:", "if turn > ev.consent_turn:"),
    "barge-in change ignored": ("if ev.last_term_change_turn > ev.consent_turn:", "if False:"),
    "future dob allowed": ("if d > ref:", "if False:"),
    "amount cap ignored": ("if ev.amount_cents < 0 or ev.amount_cents > self._max_amount_cents:", "if False:"),
    "duplicate write allowed": ("if existing is not None:", "if False:"),
    "unknown not blocking": ('if st == "UNKNOWN" or st == "IN_FLIGHT":', "if False:"),
    "unknown cap not held": (
        "                    SELECT COALESCE(SUM(amount_cents), 0) AS used\n                    FROM task_writes\n                    WHERE day=? AND status IN ('IN_FLIGHT', 'COMMITTED', 'UNKNOWN')",
        "                    SELECT COALESCE(SUM(amount_cents), 0) AS used\n                    FROM task_writes\n                    WHERE day=? AND status IN ('IN_FLIGHT', 'COMMITTED')",
    ),
    "daily cap bypassed": ("if used_cents + ev.amount_cents > self._daily_cap_cents:", "if False:"),
}


def run(item):
    name, (old, new) = item
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for file in SRC.glob("*.py"):
            shutil.copy(file, tmp)
        target = Path(tmp) / "voice_gate.py"
        text = target.read_text(encoding="utf-8")
        if name != "ORIGINAL":
            assert text.count(old) == 1, f"{name}: {text.count(old)} matches"
            target.write_text(text.replace(old, new), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "test_voice_gate.py"],
            cwd=tmp, capture_output=True, text=True, timeout=60,
        )
        lines = done.stdout.strip().splitlines()
        return name, done.returncode, lines[-1] if lines else done.stderr.strip()[-80:]


if __name__ == "__main__":
    missed = []
    with ThreadPoolExecutor(5) as pool:
        for name, code, last in pool.map(run, [("ORIGINAL", ("", "")), *MUTANTS.items()]):
            fine = (code == 0) == (name == "ORIGINAL")
            missed += [] if fine else [name]
            print(f"{'ok    ' if fine else 'MISSED'} {name}: {last}")
    sys.exit(1 if missed else 0)
