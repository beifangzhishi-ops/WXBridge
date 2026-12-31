"""Bounded read commands shared by the EXE and each node's worker."""

import argparse


def _bounded(value: str) -> str:
    if not value.strip() or len(value) > 300:
        raise argparse.ArgumentTypeError("Provide 1-300 nonblank characters")
    return value


def _limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Limit must be an integer") from None
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("Limit must be 1-100")
    return number


def _offset(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Offset must be an integer") from None
    if not 0 <= number <= 100000:
        raise argparse.ArgumentTypeError("Offset must be 0-100000")
    return number


def add_commands(commands):
    chats = commands.add_parser("chats", help="Recent conversations or find a contact/group")
    chats.add_argument("--keyword", type=_bounded)
    chats.add_argument("--limit", type=_limit, default=20)
    chats.add_argument("--stored", action="store_true", help="Historical message DB index, not recent order")
    messages = commands.add_parser("messages", help="Read recent messages; search or paginate")
    messages.add_argument("--chat", required=True, type=_bounded, action="append",
                          help="Repeat for up to 10 conversations in one read")
    messages.add_argument("--keyword", type=_bounded)
    messages.add_argument("--limit", type=_limit, default=30)
    messages.add_argument("--offset", type=_offset, default=0)
    messages.add_argument("--before", type=_bounded,
                          help="Inclusive YYYYMMDD or Unix timestamp, capped search window")
    files = commands.add_parser("files", help="List file attachments or locate an already cached file")
    files.add_argument("--chat", required=True, type=_bounded)
    files.add_argument("--id", type=_bounded, help="Exact message ID for a downloaded file")
    files.add_argument("--keyword", type=_bounded)
    files.add_argument("--limit", type=_limit, default=20)
    files.add_argument("--offset", type=_offset, default=0,
                       help="Message offset for scanning the next historical window")
    moments = commands.add_parser("moments", help="Recent Moments, detail or interactions")
    moments.add_argument("--user", type=_bounded, help="Friend nickname or account ID")
    moments.add_argument("--id", type=int, help="Moment ID for details")
    moments.add_argument("--interactions", action="store_true")
    moments.add_argument("--unread", action="store_true")
    moments.add_argument("--keyword", type=_bounded)
    moments.add_argument("--limit", type=_limit, default=20)
    moments.add_argument("--offset", type=_offset, default=0)
