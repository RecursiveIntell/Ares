"""Bounded, in-memory projection of one Gmail history.list response.

No timestamps, durable cursors, source coverage, account binding or provider
requests are inferred here. A caller must establish those separately.
"""

from dataclasses import dataclass
from typing import cast


class GmailHistoryError(ValueError):
    """Untrusted provider response cannot be safely projected."""


@dataclass(frozen=True)
class GmailHistoryChange:
    history_id: str
    kind: str
    message_id: str
    thread_id: str | None
    label_ids: tuple[str, ...]


@dataclass(frozen=True)
class GmailHistoryPage:
    mailbox_history_id: str
    next_page_token: str | None
    history_ids: tuple[str, ...]
    changes: tuple[GmailHistoryChange, ...]


_TYPES = (
    ("messagesAdded", "message_added", False),
    ("messagesDeleted", "message_deleted", False),
    ("labelsAdded", "label_added", True),
    ("labelsRemoved", "label_removed", True),
)
_MAX_RECORDS = 500
_MAX_CHANGES = 5000
_MAX_TEXT = 4096
MAX_LABELS_PER_CHANGE = 500


def _text(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or not value.strip()
        or len(value) > _MAX_TEXT
    ):
        raise GmailHistoryError("invalid text")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise GmailHistoryError("invalid text") from exc
    return value


def _history_id(value: object) -> str:
    text = _text(value)
    if len(text) > 32 or not text.isascii() or not text.isdecimal():
        raise GmailHistoryError("invalid history id")
    return text


def _message(value: object) -> tuple[str, str | None]:
    if type(value) is not dict:
        raise GmailHistoryError("invalid message")
    message = cast(dict[str, object], value)
    message_id = _text(message.get("id"))
    thread_id = message.get("threadId")
    if thread_id is not None:
        thread_id = _text(thread_id)
    return message_id, thread_id


def parse_history_page(raw: object) -> GmailHistoryPage:
    """Project typed changes, refusing unsupported or unclassified history.

    A missing next page token is only a pagination fact. It is not proof that
    the initial sync, request parameters or intervening changes are complete.
    """
    if type(raw) is not dict or set(raw) - {"history", "nextPageToken", "historyId"}:
        raise GmailHistoryError("invalid response")
    response = cast(dict[str, object], raw)
    mailbox_id = _history_id(response.get("historyId"))
    token = response.get("nextPageToken")
    if token is not None:
        token = _text(token)
    history = response.get("history", [])
    if type(history) is not list or len(history) > _MAX_RECORDS:
        raise GmailHistoryError("invalid history list")
    result: list[GmailHistoryChange] = []
    history_ids: list[str] = []
    previous: int | None = None
    total_generic_messages = 0
    allowed = {"id", "messages", *(field for field, _, _ in _TYPES)}
    for item in history:
        if type(item) is not dict or set(item) - allowed:
            raise GmailHistoryError("unsupported history record")
        record = cast(dict[str, object], item)
        history_id = _history_id(record.get("id"))
        sequence = int(history_id)
        if previous is not None and sequence < previous:
            raise GmailHistoryError("history out of order")
        previous = sequence
        history_ids.append(history_id)
        classified: set[str] = set()
        known_threads: dict[str, str] = {}

        def check_thread(message_id: str, thread_id: str | None) -> None:
            if thread_id is None:
                return
            known = known_threads.get(message_id)
            if known is not None and known != thread_id:
                raise GmailHistoryError("conflicting thread identity")
            known_threads[message_id] = thread_id

        for field, kind, labelled in _TYPES:
            entries = record.get(field, [])
            if type(entries) is not list:
                raise GmailHistoryError("invalid change list")
            for raw_entry in entries:
                if type(raw_entry) is not dict or set(raw_entry) != (
                    {"message", "labelIds"} if labelled else {"message"}
                ):
                    raise GmailHistoryError("invalid change")
                entry = cast(dict[str, object], raw_entry)
                message_id, thread_id = _message(entry["message"])
                check_thread(message_id, thread_id)
                labels: tuple[str, ...] = ()
                if labelled:
                    raw_labels = entry["labelIds"]
                    if (
                        type(raw_labels) is not list
                        or not raw_labels
                        or len(raw_labels) > MAX_LABELS_PER_CHANGE
                    ):
                        raise GmailHistoryError("invalid labels")
                    labels = tuple(_text(label) for label in raw_labels)
                    if len(set(labels)) != len(labels):
                        raise GmailHistoryError("duplicate label")
                classified.add(message_id)
                result.append(
                    GmailHistoryChange(history_id, kind, message_id, thread_id, labels)
                )
                if len(result) > _MAX_CHANGES:
                    raise GmailHistoryError("too many changes")
        messages = record.get("messages", [])
        if type(messages) is not list or len(messages) > _MAX_CHANGES:
            raise GmailHistoryError("invalid messages")
        total_generic_messages += len(messages)
        if total_generic_messages > _MAX_CHANGES:
            raise GmailHistoryError("too many generic messages")
        for message in messages:
            message_id, thread_id = _message(message)
            if message_id not in classified:
                raise GmailHistoryError("unclassified message")
            check_thread(message_id, thread_id)
    return GmailHistoryPage(mailbox_id, token, tuple(history_ids), tuple(result))
