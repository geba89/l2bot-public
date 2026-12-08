"""Run every scenario suite in this folder (each is a script with a virtual clock).

These replay situations from live logs -- a transforming mob and spoil, a far mob and an attacker,
the elder out of party, the polearm step... Each prints PASS lines and ends with ALL PASS.
Run: python tests/scenarios/run_all.py   (exit code 1 if any suite fails)
"""
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    failed = []
    for f in sorted(HERE.glob("test_*.py")):
        # each suite in its own interpreter: they patch time.monotonic module-wide
        r = subprocess.run([sys.executable, str(f)], capture_output=True, text=True, cwd=HERE)
        last = (r.stdout.strip().splitlines() or [""])[-1]
        ok = r.returncode == 0 and last == "ALL PASS"
        print(("ok    " if ok else "FAIL  ") + f.stem + ("" if ok else "\n" + (r.stdout + r.stderr)[-1500:]))
        if not ok:
            failed.append(f.stem)
    print("\n%d suites, %d failed%s" % (len(list(HERE.glob("test_*.py"))), len(failed),
                                       (": " + ", ".join(failed)) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
