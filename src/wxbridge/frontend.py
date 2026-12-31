"""Forward one read request to each selected API and label its result."""

from __future__ import annotations

import argparse
import codecs
from concurrent.futures import ThreadPoolExecutor
import json
import sys

from .commands import add_commands
from .remote import RemoteError, query_remote

ENVIRONMENTS = {"6v": "DESKTOP-KFL6V1F", "noha": "noha"}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="WXBridge.exe", description="Read local WeChat data")
    p.add_argument("--node", choices=ENVIRONMENTS, help="Query this machine only (default: both independently)")
    add_commands(p.add_subparsers(dest="command"))
    return p


def _read(node: str, command: list[str]) -> dict:
    try:
        code, data = query_remote(command, node=node)
        if not isinstance(data, dict):
            raise RemoteError("invalid_query_response")
        if code:
            raise RemoteError(data.get("error", "remote_query_failed"))
        return {**data, "environment_id": ENVIRONMENTS[node]}
    except RemoteError as exc:
        return {"environment_id": ENVIRONMENTS[node], "error": str(exc)}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    p = parser()
    args = p.parse_args(argv)
    if args.command is None:
        p.print_help()
        return 0
    # The only global option is --node. Forward the validated command verbatim.
    command = argv[argv.index(args.command):]
    if args.command == "messages" and len(args.chat) > 10:
        p.error("at most 10 conversations per request")
    # Resolve the codec before concurrent socket.getaddrinfo calls in the EXE.
    codecs.lookup("idna")
    if args.node:
        data = _read(args.node, command)
        if "error" in data:
            print(json.dumps({"error": data["error"]}), file=sys.stderr)
            return 4
        print(json.dumps(data, ensure_ascii=True))
        return 4 if data.get("errors") else 0

    with ThreadPoolExecutor(max_workers=len(ENVIRONMENTS)) as pool:
        futures = {node: pool.submit(_read, node, command) for node in ENVIRONMENTS}
        results = {node: future.result() for node, future in futures.items()}
    failures = successes = 0
    for item in results.values():
        if "error" in item:
            failures += 1
        elif "conversations" in item:
            failures += item["errors"]
            successes += len(item["conversations"]) - item["errors"]
        else:
            successes += 1
    status = "ok" if not failures else "partial" if successes else "failed"
    print(json.dumps({"status": status, "results": results}, ensure_ascii=True))
    return 4 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
