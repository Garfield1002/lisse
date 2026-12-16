"""The explorer's search index: the generic store of examples/shared/providers/index.py (used by
coreutils/lib/indexing.lis), named after ROOT. A thin wrapper, so that server.py's providers/ discovery starts it.

    python3 index.py ROOT          (ROOT only names the store; nothing is read)
"""
import os
import runpy
import sys

SHARED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "shared", "providers", "index.py")

if __name__ == "__main__":
    runpy.run_path(SHARED, run_name="__main__")
