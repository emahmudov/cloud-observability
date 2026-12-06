#!/usr/bin/env python3
"""Copy the repository's dashboards for the frozen copy on Unikraft Cloud.

The copy shows the measured night instead of "now", never refreshes, and replaces
the Loki panels with a note, because the frozen copy serves metrics only.
"""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "grafana" / "dashboards"
DST = ROOT / "unikraft" / "grafana" / "dashboards"
WINDOW = {"from": "2026-12-05T22:13:00.000Z", "to": "2026-12-06T13:00:00.000Z"}
NOTE = ("Console logs and alert notifications live in Loki in the full stack of this "
        "repository. This frozen copy on Unikraft Cloud serves the metrics of the measured night only.")


def uses_loki(panel: dict) -> bool:
    ds = panel.get("datasource") or {}
    return isinstance(ds, dict) and ds.get("uid") == "loki"


def convert(panel: dict) -> dict:
    if panel.get("type") == "row":
        panel["panels"] = [convert(p) for p in panel.get("panels", [])]
        return panel
    if uses_loki(panel):
        return {"id": panel["id"], "type": "text", "title": panel.get("title", ""),
                "gridPos": panel["gridPos"], "options": {"mode": "markdown", "content": NOTE}}
    return panel


def main() -> None:
    DST.mkdir(parents=True, exist_ok=True)
    for src in sorted(SRC.glob("*.json")):
        d = json.loads(src.read_text())
        d["time"] = dict(WINDOW)
        d["refresh"] = ""
        d["panels"] = [convert(p) for p in d.get("panels", [])]
        (DST / src.name).write_text(json.dumps(d, indent=2) + "\n")
        print(f"wrote {DST / src.name}")


if __name__ == "__main__":
    main()
