"""Internal serialized Reader for the local API."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import queue
import threading
import sqlite3
import sys

from .cached import CachedError, maintain, open_cached_reader
from .commands import add_commands, _bounded, _limit, _offset
from .extras import read_extra
from .keyvault import KeyVaultError
from .process import normal_reader_io


EXTRA_COMMANDS = (
    "self", "contacts", "groups", "group-members", "labels",
    "message-chats", "new-messages", "message-storage",
    "media-status", "media-read", "file-list",
    "moment", "moment-interactions", "articles",
)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Internal local database reader; not the public EXE")
    commands = p.add_subparsers(dest="command", required=True)
    add_commands(commands)
    sessions = commands.add_parser("sessions")
    sessions.add_argument("--limit", type=_limit, default=20)
    sessions.add_argument("--keyword", type=_bounded)
    cmd = commands.add_parser("search")
    cmd.add_argument("--chat", type=_bounded, required=True)
    cmd.add_argument("--keyword", type=_bounded, required=True)
    cmd.add_argument("--limit", type=_limit, default=30)
    cmd.add_argument("--offset", type=_offset, default=0)
    cmd.add_argument("--start", type=_bounded)
    cmd.add_argument("--end", type=_bounded)
    for name in EXTRA_COMMANDS:
        cmd = commands.add_parser(name)
        if name == "contacts":
            cmd.add_argument("--keyword", type=_bounded, required=True)
        if name in ("group-members", "new-messages", "message-storage",
                    "media-status", "media-read", "articles", "file-list"):
            cmd.add_argument("--chat", type=_bounded, required=True)
        if name == "file-list":
            cmd.add_argument("--keyword", type=_bounded)
        if name == "new-messages":
            cmd.add_argument("--since-seq", type=int, required=True)
        if name == "media-status":
            cmd.add_argument("--local-id", type=int, required=True)
            cmd.add_argument("--shard", type=_bounded)
            cmd.add_argument("--kind", choices=("image", "voice"), required=True)
        if name == "media-read":
            cmd.add_argument("--message-id", type=_bounded, required=True)
        if name == "moment":
            cmd.add_argument("--tid", type=int, required=True)
        if name == "moment-interactions":
            cmd.add_argument("--unread", action="store_true")
        if name not in ("self", "media-status", "media-read", "moment"):
            cmd.add_argument("--limit", type=_limit, default=20)
        if name in ("moment-interactions", "articles", "file-list"):
            cmd.add_argument("--offset", type=_offset, default=0)
    return p


class QueryError(CachedError):
    """User-facing query errors preserved across the cached reader boundary."""


def _lookup(reader, keyword):
    params = argparse.Namespace(keyword=keyword, limit=100)
    yield from reader.sessions(keyword=keyword, limit=100)["sessions"]
    yield from read_extra(reader, "contacts", params)["contacts"]
    for group in read_extra(reader, "groups", params)["groups"]:
        if keyword.casefold() in json.dumps(group, ensure_ascii=False).casefold():
            yield group


def _resolve_chat(reader, chat):
    if chat.startswith(("wxid_", "gh_")) or chat.endswith("@chatroom") or chat == "filehelper":
        return chat
    exact, fuzzy = set(), set()
    for item in _lookup(reader, chat):
        ident = item.get("id") or item.get("username")
        if not isinstance(ident, str) or not ident:
            continue
        names = [str(item.get(key) or "") for key in ("name", "nick_name", "remark", "nickname")]
        if chat == ident or chat in names:
            exact.add(ident)
        elif any(chat.casefold() in name.casefold() for name in names):
            fuzzy.add(ident)
    found = exact or fuzzy
    if len(found) == 1:
        return next(iter(found))
    if found:
        raise QueryError("ambiguous_chat:" + ",".join(sorted(found)[:10]))
    raise QueryError("chat_not_found_use_chats_--keyword")


def _dispatch(reader, args):
    command = args.command
    if command == "chats":
        if args.stored:
            return {**read_extra(reader, "message-chats", args), "ordering": "message_count_not_recency"}
        if not args.keyword:
            return reader.sessions(limit=args.limit)
        matches = {}
        for item in _lookup(reader, args.keyword):
            ident = item.get("id") or item.get("username")
            if ident:
                matches.setdefault(ident, item)
            if len(matches) >= args.limit:
                break
        return {"source": "wechat-local-db", "count": len(matches),
                "chats": list(matches.values()), "coverage": "recent_sessions_and_contact_lookup"}
    if command == "messages":
        def read(chat):
            return reader.messages(chat=_resolve_chat(reader, chat), limit=args.limit,
                                   offset=args.offset, keyword=args.keyword, end=args.before)

        if len(args.chat) == 1:
            return read(args.chat[0])
        if len(args.chat) > 10:
            raise QueryError("too_many_chats")
        conversations = []
        for chat in args.chat:
            try:
                item = read(chat)
            except QueryError as exc:
                item = {"error": str(exc)}
            conversations.append({"query": chat, **item})
        failures = sum("error" in item for item in conversations)
        return {"conversations": conversations, "errors": failures}
    if command == "files":
        args.chat = _resolve_chat(reader, args.chat)
        args.message_id = args.id
        return read_extra(reader, "media-read" if args.id else "file-list", args)
    if command == "moments":
        if args.id is not None:
            if args.interactions or args.user or args.keyword or args.unread:
                raise QueryError("incompatible_moments_options")
            args.tid = args.id
            return read_extra(reader, "moment", args)
        if args.interactions:
            if args.user or args.keyword:
                raise QueryError("incompatible_moments_options")
            return read_extra(reader, "moment-interactions", args)
        if args.unread:
            raise QueryError("--unread_requires_--interactions")
        args.chat = _resolve_chat(reader, args.user) if args.user else None
    if command == "sessions":
        return reader.sessions(limit=args.limit, keyword=args.keyword)
    if command == "search":
        return reader.messages(chat=args.chat, limit=args.limit, offset=args.offset,
                               keyword=args.keyword, start=args.start, end=args.end)
    return read_extra(reader, command, args)


def execute(args) -> dict:
    with open_cached_reader() as reader:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return {**_dispatch(reader, args), "account_id": reader.db.wxid}


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        return 0
    except KeyVaultError as error:
        code = "key_not_found" if str(error).startswith("no_local_key_cache") else "key_unavailable"
        print(json.dumps({"error": code}), file=sys.stderr)
    except QueryError as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
    except CachedError as error:
        code = ("key_unavailable" if str(error) in (
            "cached_account_does_not_match_storage",
            "cache_missing_or_stale_for_current_databases") else "database_read_failed")
        print(json.dumps({"error": code}), file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(json.dumps({"error": "local_operation_failed", "message": type(error).__name__}),
              file=sys.stderr)
    return 4


def serve():
    normal_reader_io()
    threading.Thread(target=maintain, daemon=True).start()
    requests = queue.Queue()

    def receive():
        # A Windows venv launcher can exit before its interpreter.
        # Pipe EOF also retires the interpreter during a slow request.
        try:
            for line in sys.stdin.buffer:
                requests.put(line)
        finally:
            os._exit(0)

    threading.Thread(target=receive, daemon=True).start()
    while True:
        line = requests.get()
        output, errors = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(output), redirect_stderr(errors):
                code = main(json.loads(line))
            data = json.loads((errors if code else output).getvalue())
        except SystemExit:
            code, data = 4, {"error": "invalid_query_args"}
        except Exception:
            code, data = 4, {"error": "local_reader_failed"}
        print(json.dumps([code, data], separators=(",", ":")), flush=True)
        del data, output, errors, line


if __name__ == "__main__" and sys.argv[1:] == ["--serve"]:
    serve()
