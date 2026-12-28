#!/usr/bin/env python3
"""Entrypoint: copy PREDICTED.json byte-identical to the output directory.

The grader mounts /output; never delete that directory. OUTPUT_DIR is
honoured when set (local verification), otherwise /output is used.
"""
import os
import shutil
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    out_dir = os.environ.get("OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    shutil.copyfile(src, os.path.join(out_dir, "PREDICTED.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
