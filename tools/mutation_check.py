"""Inject known bugs one at a time and confirm the test suite catches each.

    python tools/mutation_check.py

Each mutation patches one source file, runs the full test command, requires
pytest exit code 1 (tests failed - not a collection or usage error), then
restores the original file byte for byte. Exits non-zero if any bug survives.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MUTATIONS = [
    ("Auth: device secret never compared (any '<device_id>.x' token accepted)",
     "telemetry/auth.py",
     "if not hmac.compare_digest(hash_token(secret, presented), stored):",
     "if False:"),
    ("Query: device filter neutralised (cross-device data leak)",
     "telemetry/db.py",
     "\"SELECT ts, value FROM readings WHERE device_pk = ? AND metric = ?",
     "\"SELECT ts, value FROM readings WHERE (device_pk = ? OR 1) AND metric = ?"),
    ("Rate limiter: off-by-one lets a request through with an empty bucket",
     "telemetry/ratelimit.py",
     "if tokens >= 1.0:",
     "if tokens >= 0.0:"),
    ("Validation: JSON booleans accepted as numbers",
     "telemetry/validation.py",
     "return isinstance(v, (int, float)) and not isinstance(v, bool)",
     "return isinstance(v, (int, float))"),
    ("Query: time range end becomes inclusive",
     "telemetry/db.py",
     'AND ts < ? "',
     'AND ts <= ? "'),
]


def run_suite() -> tuple[int, str]:
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                         cwd=ROOT, capture_output=True, text=True)
    return res.returncode, res.stdout + res.stderr


def main() -> int:
    survived = 0
    for desc, rel, old, new in MUTATIONS:
        path = ROOT / rel
        original = path.read_bytes()
        text = original.decode("utf-8")
        assert text.count(old) == 1, f"mutation anchor not unique/found in {rel}: {old!r}"
        try:
            path.write_bytes(text.replace(old, new).encode("utf-8"))
            code, out = run_suite()
        finally:
            path.write_bytes(original)
        failed = sorted(set(re.findall(r"^FAILED (\S+)", out, re.M)))
        caught = code == 1 and failed
        survived += not caught
        print(f"[{'CAUGHT' if caught else 'SURVIVED'}] {desc}  (exit {code}, {len(failed)} failing tests)")
        for name in failed[:4]:
            print(f"      {name}")
        if len(failed) > 4:
            print(f"      ... and {len(failed) - 4} more")
    code, _ = run_suite()
    print(f"clean tree after restore: pytest exit {code}")
    return 1 if survived or code != 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
