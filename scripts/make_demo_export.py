"""Create a portable offline example with fictional review content."""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from turbox.research import statistics
from turbox.research_export import export
from turbox.demo_data import demo_hotels


def main():
    options = {"synthetic": True, "month": 8}
    hotels = list(demo_hotels())
    materials = [(item, info, reviews, report, {
        **statistics(info, reviews, options, report["complete"]), "synthetic": True,
    })
                 for item, info, reviews, report in hotels]
    outcomes = [{**item, "status": "success" if report["complete"] else "partial"}
                for item, _, _, report in hotels]
    path = export(BASE / "local_workspace" / "demo", "SYNTHETIC_DEMO",
                  options, materials, outcomes)
    print(path)


if __name__ == "__main__":
    main()
