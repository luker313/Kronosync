"""Build the portable, dependency-free Kronosync Python application."""

import shutil
import tempfile
import zipapp
from pathlib import Path

SOURCE = Path(__file__).resolve().parent


def main():
    dist = SOURCE / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / "kronosync.pyz"
    with tempfile.TemporaryDirectory() as scratch:
        staging = Path(scratch)
        shutil.copytree(SOURCE / "kronosync", staging / "kronosync",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        zipapp.create_archive(staging, target, interpreter="/usr/bin/env python3",
                              main="kronosync.__main__:main", compressed=True)
    print(target.relative_to(SOURCE))


if __name__ == "__main__":
    main()
