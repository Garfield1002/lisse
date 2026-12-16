"""The explorer's registration of the generic sidecar metadata store (examples/shared/providers/metastore.py):
tags, ratings and comments for references whose type doesn't keep its own (std.meta:Tagged), such as an archive's
entries or a git commit. The store is shared by every root (it lives in $XDG_CACHE_HOME/lisse/meta): ROOT, given
by server.Explorer, is ignored; the explorer's policy decides on each reference.

    python3 metastore.py ROOT
"""
import os
import runpy
import sys

SHARED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "shared", "providers", "metastore.py")
sys.argv = [SHARED] + sys.argv[1:]
runpy.run_path(SHARED, run_name="__main__")
