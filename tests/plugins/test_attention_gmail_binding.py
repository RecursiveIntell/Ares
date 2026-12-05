"""Exercise account checks at the synthetic Gmail broker boundary."""

import pytest

from ares_runtime.attention.event_records import StreamScopeV1
from plugins.attention_gmail.history import GmailHistoryError


class SyntheticBroker:
    def __init__(self, *addresses):
        self.addresses = iter(addresses)
        self.calls = []

    def get_profile(self, *, user_id):
        self.calls.append(("profile", user_id))
        return {"emailAddress": next(self.addresses), "historyId": "110"}

    def list_history(self, *, user_id, start_history_id, page_token):
        self.calls.append(("history", user_id, start_history_id, page_token))
        return {"historyId": "110"}


def test_bound_history_checks_profile_and_uses_verified_address():
    from plugins.attention_gmail.binding import BoundGmailHistoryReader

    address = "primary@example.test"
    broker = SyntheticBroker(address)
    scope = StreamScopeV1("gmail", "opaque-primary", "inbox")
    reader = BoundGmailHistoryReader(scope, address, broker)
    assert reader(scope.account_id, "100", "p2") == {"historyId": "110"}
    assert broker.calls == [("profile", "me"), ("history", address, "100", "p2")]


def test_wrong_scope_account_fails_before_broker_call():
    from plugins.attention_gmail.binding import BoundGmailHistoryReader

    broker = SyntheticBroker()
    scope = StreamScopeV1("gmail", "opaque-primary", "inbox")
    reader = BoundGmailHistoryReader(scope, "primary@example.test", broker)
    with pytest.raises(GmailHistoryError, match="stream account mismatch"):
        reader("opaque-secondary", "100", None)
    assert broker.calls == []


@pytest.mark.parametrize(
    "wrong", [None, "secondary@example.test", "Primary@example.test"]
)
def test_missing_or_changed_mailbox_identity_blocks_next_page(wrong):
    from plugins.attention_gmail.binding import BoundGmailHistoryReader

    address = "primary@example.test"
    broker = SyntheticBroker(address, wrong)
    scope = StreamScopeV1("gmail", "opaque-primary", "inbox")
    reader = BoundGmailHistoryReader(scope, address, broker)
    reader(scope.account_id, "100", None)
    with pytest.raises(GmailHistoryError, match="mailbox identity mismatch") as info:
        reader(scope.account_id, "100", "p2")
    assert address not in str(info.value)
    assert broker.calls == [
        ("profile", "me"),
        ("history", address, "100", None),
        ("profile", "me"),
    ]


def test_non_gmail_stream_refuses_binding():
    from plugins.attention_gmail.binding import BoundGmailHistoryReader

    broker = SyntheticBroker()
    scope = StreamScopeV1("not-gmail", "opaque-primary", "inbox")
    with pytest.raises(GmailHistoryError, match="invalid Gmail binding"):
        BoundGmailHistoryReader(scope, "primary@example.test", broker)
    assert broker.calls == []
