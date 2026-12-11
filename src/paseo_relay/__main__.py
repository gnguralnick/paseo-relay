"""``paseo-relay export <path>``: write the newest Paseo export to a file.

The work dashboard's refresh pipeline calls this in place of its old download of
the laptop's export. It writes the export whenever the shared cache holds one
newer than what is already at ``<path>`` (so a failed attempt still hands over a
good snapshot another app fetched), and exits 0 only if the latest relay attempt
succeeded -- the pipeline books anything else as a failed fetch, which is what
keeps the board's staleness banner honest.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import paseo_relay

_LOG = logging.getLogger("paseo_relay")


def export(out: Path) -> int:
    result = paseo_relay.snapshot()
    fresh = result["export"]
    try:
        existing = json.loads(out.read_text())
    except (OSError, json.JSONDecodeError):
        existing = None
    existing_age = paseo_relay.age_seconds(
        existing if isinstance(existing, dict) else None
    )
    fresh_age = paseo_relay.age_seconds(fresh)
    if fresh is not None and (
        existing_age is None or (fresh_age is not None and fresh_age < existing_age)
    ):
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_text(json.dumps(fresh, indent=1))
        tmp.replace(out)
    if result["ok"]:
        _LOG.info("Paseo: %d workspaces over the relay", len(fresh["workspaces"]))
        return 0
    _LOG.warning(
        "Paseo relay unreachable, keeping the last snapshot: %s", result["error"]
    )
    return 1


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] != "export":
        _LOG.error("usage: paseo-relay export <path>")
        return 2
    return export(Path(argv[1]))


def run() -> None:
    """The ``paseo-relay`` console script."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    run()
