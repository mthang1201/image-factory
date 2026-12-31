"""Allow launching the web UI via `python -m ui`."""

import argparse

from cli.main import root
from .app import run_server


def main():
    parser = argparse.ArgumentParser(description="Launch the local Image Factory web interface.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host address.")
    parser.add_argument("--port", type=int, default=8080, help="Bind TCP port.")
    args = parser.parse_args()
    run_server(root(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
