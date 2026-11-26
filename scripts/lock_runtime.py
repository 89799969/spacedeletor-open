"""Record the installed runtime dependency closure for this Python/platform.

Run from the development environment (pytest supplies packaging). This does not
freeze optional ML or legacy packages, even if they are installed locally.
"""
from importlib import metadata
import argparse
from pathlib import Path
import sys

from packaging.markers import default_environment
from packaging.requirements import Requirement


def installed_closure(seeds):
    queue = list(seeds)
    visited = {}
    environment = {**default_environment(), "extra": ""}
    while queue:
        distribution = metadata.distribution(queue.pop())
        name = distribution.metadata["Name"]
        key = name.lower().replace("_", "-")
        if key in visited:
            continue
        visited[key] = f"{name}=={distribution.version}"
        for text in distribution.requires or []:
            requirement = Requirement(text)
            if not requirement.marker or requirement.marker.evaluate(environment):
                queue.append(requirement.name)
    return sorted(visited.values(), key=str.lower)


def runtime_lock():
    seeds=["fastapi", "uvicorn", "pydantic-settings", "send2trash", "httpx"]
    if sys.platform=='win32': seeds.append('pywin32')
    return installed_closure(seeds)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dev',action='store_true',help='Record test-only closure beside the runtime lock')
    args=parser.parse_args()
    output = Path(__file__).resolve().parents[1] / ("requirements-dev.lock.txt" if args.dev else "requirements-runtime.lock.txt")
    packages=installed_closure(['pytest']) if args.dev else runtime_lock()
    output.write_text(
        ("# Python 3.12 / Windows development dependency closure.\n"
         "# Regenerate with scripts/lock_runtime.py --dev after intentional upgrades.\n"
         "-r requirements-runtime.lock.txt\n" if args.dev else
         "# Python 3.12 / Windows runtime dependency closure.\n"
         "# Regenerate with scripts/lock_runtime.py after intentional upgrades.\n")
        + "\n".join(packages) + "\n",
        encoding="utf-8",
    )
    print(f"Recorded {len(packages)} {'test' if args.dev else 'runtime'} packages")
