"""Subprocess entry point for svg_utils.measure_layers' vpype read.

Run from the measuring thread, so it inherits that thread's niceness, and in a
process of its own so that a read lasting up to a minute cannot hold the plot
worker's GIL (see app/workload.py). Prints one JSON object on success; exits
non-zero on error, with the exception on stderr.
"""
import json
import sys
from pathlib import Path

from app import svg_utils


def main() -> int:
    print(json.dumps(svg_utils.measure_layers_here(Path(sys.argv[1]))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
