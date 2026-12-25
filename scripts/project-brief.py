#!/usr/bin/env python3
"""Print the live context an employee gets at the start of a run: project-brief.py <employee> <project>.

A small stand-in: it prints `<HQ_HOME>/briefs/<project>.md` and the employee's lessons for the project.
Replace it with whatever tells an agent where your project stands."""
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    employee, project = sys.argv[1:]
    home = Path(os.environ.get("HQ_HOME", "~/vault/hq")).expanduser()
    employees = Path(os.environ.get("HQ_EMPLOYEES", REPO / "employees")).expanduser()
    found = False
    for title, path in (("Project status", home / "briefs" / f"{project}.md"),
                        ("Lessons from earlier runs", employees / employee / "lessons" / f"{project}.md")):
        if path.is_file():
            found = True
            print(f"# {title}\n\n{path.read_text(encoding='utf-8').strip()}\n")
    if not found:
        print(f"No brief or lessons for {project} yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
