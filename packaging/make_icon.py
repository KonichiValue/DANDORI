#!/usr/bin/env python3
"""Install the canonical DANDORI app artwork without any client checkout."""
import shutil
import sys
from pathlib import Path


def main():
    source = Path(__file__).with_name("dock.png")
    destination = Path(sys.argv[1]) if len(sys.argv) > 1 else source.with_name("icon.png")
    shutil.copyfile(source, destination)


if __name__ == "__main__":
    main()
