"""Serve findings/hints_demo.lis (the explorer with every frontend hint) with server.py's page and API.

    python3 examples/files/findings/serve_demo.py ROOT [--as owner|guest] [--port 8767]
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import server                                   # noqa: E402
from http.server import ThreadingHTTPServer     # noqa: E402


class Demo(server.Explorer):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        feats = "[" + ", ".join("features." + n for n in self.features) + "]"
        self.experience = self.rt.run(f"findings.hints_demo.app(root, {feats})", {"root": self.root})


def main(argv=None):
    a = argparse.ArgumentParser(description="The hints demo experience, served to index.html.")
    a.add_argument("root")
    a.add_argument("--as", dest="who", default="owner", choices=["owner", "guest"])
    a.add_argument("--port", type=int, default=8767)
    args = a.parse_args(argv)
    explorer = Demo(args.root, args.who)
    print(f"hints demo over {explorer.root} as {args.who}: http://127.0.0.1:{args.port}/", flush=True)
    try:
        ThreadingHTTPServer(("127.0.0.1", args.port), server.handler(explorer, args.port)).serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        explorer.close()


if __name__ == "__main__":
    main()
