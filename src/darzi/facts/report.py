"""The JSON report of a check (docs/SPEC.md section 6).

`facts check` writes this report to `check.json` of a run, and the commands
print it with `--json`. `facts approve` and the approval server write it too.
"""

from dataclasses import asdict
from pathlib import Path
from typing import Any

from darzi.facts.validate import Finding

JSON_SCHEMA_VERSION = 1


def report_data(command: str, target: Path, findings: list[Finding]) -> dict[str, Any]:
    """Return the report of `command` on `target`: the counts and each finding."""
    errors = sum(f.severity == "error" for f in findings)
    return {
        "schema_version": JSON_SCHEMA_VERSION,
        "command": command,
        "target": str(target),
        "ok": errors == 0,
        "errors": errors,
        "warnings": len(findings) - errors,
        "findings": [asdict(f) for f in findings],
    }
