"""Bind a Gmail history reader to the exact mailbox returned by its broker.

The broker owns OAuth, request transport, and status classification. This
module has no credential interface, network client, or durable state. Broker
implementation and real Google account verification are separate gates.
"""

from dataclasses import dataclass, field
from typing import Protocol, cast

from ares_runtime.attention.event_records import StreamScopeV1

from .history import GmailHistoryError, _history_id, _text


class GmailHistoryBroker(Protocol):
    """Read operations served using one independently configured credential."""

    def get_profile(self, *, user_id: str) -> object: ...

    def list_history(
        self, *, user_id: str, start_history_id: str, page_token: str | None
    ) -> object: ...


@dataclass(frozen=True)
class BoundGmailHistoryReader:
    scope: StreamScopeV1
    expected_address: str = field(repr=False)
    broker: GmailHistoryBroker = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1 or self.scope.provider_id != "gmail":
            raise GmailHistoryError("invalid Gmail binding")
        address = _text(self.expected_address)
        local, sep, domain = address.partition("@")
        if (
            not sep
            or not local
            or not domain
            or "@" in domain
            or any(c.isspace() for c in address)
        ):
            raise GmailHistoryError("invalid Gmail binding address")

    def __call__(
        self, account_id: str, start_history_id: str, page_token: str | None
    ) -> object:
        if type(account_id) is not str or account_id != self.scope.account_id:
            raise GmailHistoryError("stream account mismatch")
        anchor = _history_id(start_history_id)
        token = None if page_token is None else _text(page_token)
        profile = self.broker.get_profile(user_id="me")
        if type(profile) is not dict:
            raise GmailHistoryError("mailbox identity mismatch")
        address = cast(dict[str, object], profile).get("emailAddress")
        if type(address) is not str or address != self.expected_address:
            raise GmailHistoryError("mailbox identity mismatch")
        # Do not use the mutable `me` alias for the data request itself.
        return self.broker.list_history(
            user_id=address, start_history_id=anchor, page_token=token
        )
