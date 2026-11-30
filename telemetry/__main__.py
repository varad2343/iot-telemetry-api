"""Run the server:  python -m telemetry --db telemetry.db --port 8080

Secrets come from the environment:
  TELEMETRY_ADMIN_KEY     admin bearer key (>= 16 chars)
  TELEMETRY_TOKEN_SECRET  server key used to HMAC device tokens (>= 16 chars)
"""
from __future__ import annotations

import argparse
import os
import sys

from .config import Config
from .server import make_server


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m telemetry", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="telemetry.db")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--log", action="store_true", help="log each request to stderr")
    args = ap.parse_args(argv)
    admin = os.environ.get("TELEMETRY_ADMIN_KEY")
    secret = os.environ.get("TELEMETRY_TOKEN_SECRET")
    if not admin or not secret:
        print("set TELEMETRY_ADMIN_KEY and TELEMETRY_TOKEN_SECRET", file=sys.stderr)
        return 2
    cfg = Config(db_path=args.db, admin_key=admin, token_secret=secret.encode(), log_requests=args.log)
    srv = make_server(cfg, port=args.port)
    host, port = srv.server_address[:2]
    print(f"listening on http://{host}:{port} (loopback only, plain HTTP - no TLS)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
