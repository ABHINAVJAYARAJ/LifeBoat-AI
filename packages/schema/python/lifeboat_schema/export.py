"""Write the generated contract artefacts. CI fails if they drift from the code.

packages/schema/json/*.schema.json   JSON Schema per shared object
packages/schema/openapi.json         control-plane OpenAPI
packages/schema/vectors/*.json       golden vectors
docs/saga-transitions.md             transition table
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

from . import models, saga, vectors, wire

REPO = wire.SCHEMA_DIR.parents[1]


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def artefacts() -> dict[Path, str]:
    from lifeboat_control.app import create_app

    out: dict[Path, str] = {}
    for model in models.EXPORTED:
        out[wire.SCHEMA_DIR / "json" / f"{_snake(model.__name__)}.schema.json"] = (
            json.dumps(model.model_json_schema(), indent=2, sort_keys=True) + "\n"
        )
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(Path(tmp) / "export.sqlite3", "export-only-token-0000")
        out[wire.SCHEMA_DIR / "openapi.json"] = json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"
    for name, document in vectors.documents().items():
        out[vectors.VECTORS_DIR / name] = vectors.render(document)
    states = "\n".join(f"| {s.value} | {e} |" for s, e in saga.ENTERED_ON.items())
    out[REPO / "docs" / "saga-transitions.md"] = (
        "# Saga transitions\n\n"
        "Generated from `packages/schema/python/lifeboat_schema/saga.py` by "
        "`python -m lifeboat_schema.export`. Do not edit by hand. State names are those of "
        "ARCHITECTURE.md.\n\n"
        "## State entered on event\n\n| State | Event |\n|---|---|\n" + states + "\n\n"
        "Events that never change state: " + ", ".join(sorted(saga.NON_STATE_EVENTS)) + ". "
        "`workload.interrupted` sets the run's `interrupted` flag and is valid in DISPUTED after a verified checkpoint, "
        "otherwise only in CHECKPOINT_VERIFIED; `lease.revoked` sets it too.\n\n"
        "## Allowed transitions\n\nAny pair not listed is rejected with HTTP 409. "
        "CLOSED and REJECTED are terminal.\n\n" + saga.transitions_markdown()
    )
    return out


def main(check: bool = False) -> int:
    drift = []
    for path, text in artefacts().items():
        if check:
            if not path.exists() or path.read_text() != text:
                drift.append(str(path.relative_to(REPO)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    if drift:
        print("generated artefacts are stale; run `make generate`:\n  " + "\n  ".join(drift))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(check="--check" in sys.argv))
