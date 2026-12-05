"""Exercise the Gmail HTTP boundary with httpx.MockTransport, not Google."""

import httpx
import pytest

from ares_runtime.attention.event_records import StreamScopeV1
from plugins.attention_gmail.binding import BoundGmailHistoryReader
from plugins.attention_gmail.history import GmailHistoryError
from plugins.attention_gmail.pagination import GmailAuthRevoked, GmailCursorExpired

ADDRESS = "primary+alias@example.test"


def make_broker(handler, access_token=lambda: "synthetic-token"):
    from plugins.attention_gmail.transport import GmailReadBroker

    return GmailReadBroker(
        ADDRESS, access_token, transport=httpx.MockTransport(handler)
    )


def test_bound_reader_uses_fixed_get_endpoints_and_unfiltered_history():
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "GET" and request.content == b""
        assert (
            request.url.scheme == "https" and request.url.host == "gmail.googleapis.com"
        )
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": ADDRESS})
        return httpx.Response(200, json={"historyId": "110"})

    with make_broker(handle) as broker:
        scope = StreamScopeV1("gmail", "opaque-primary", "inbox")
        reader = BoundGmailHistoryReader(scope, ADDRESS, broker)
        assert reader(scope.account_id, "100", "opaque+&page") == {"historyId": "110"}
    profile, history = calls
    assert profile.url.path == "/gmail/v1/users/me/profile"
    assert history.url.path == f"/gmail/v1/users/{ADDRESS}/history"
    assert dict(history.url.params) == {
        "startHistoryId": "100",
        "pageToken": "opaque+&page",
    }


def test_reject_wrong_mailbox_before_resolving_auth_or_transport():
    def unexpected(*args):
        pytest.fail("auth and transport must not be used")

    with make_broker(unexpected, unexpected) as broker:
        with pytest.raises(GmailHistoryError, match="mailbox request mismatch"):
            broker.list_history(
                user_id="other@example.test", start_history_id="100", page_token=None
            )
        with pytest.raises(GmailHistoryError, match="mailbox request mismatch"):
            broker.get_profile(user_id=ADDRESS)


@pytest.mark.parametrize("status", [302, 401, 403, 404, 429, 503])
def test_http_errors_are_typed_without_body_or_redirect(status):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            status,
            text="private provider error",
            headers={"location": "https://redirect.example.test/"},
        )

    error = {401: GmailAuthRevoked, 404: GmailCursorExpired}.get(
        status, GmailHistoryError
    )
    with make_broker(handle) as broker:
        with pytest.raises(error) as exc:
            broker.list_history(
                user_id=ADDRESS, start_history_id="100", page_token=None
            )
        assert type(exc.value) is error
        assert "private provider error" not in str(exc.value)
        assert "synthetic-token" not in str(exc.value)
        if status == 404:
            with pytest.raises(GmailHistoryError) as profile:
                broker.get_profile(user_id="me")
            assert type(profile.value) is GmailHistoryError
    assert len(calls) == (2 if status == 404 else 1)


@pytest.mark.parametrize(
    "body",
    [b"not JSON", b'{"historyId":"105","historyId":"110"}', b"[1]", b'{"x":NaN}'],
)
def test_malformed_success_cannot_be_an_empty_complete_response(body):
    with make_broker(lambda _: httpx.Response(200, content=body)) as broker:
        with pytest.raises(GmailHistoryError, match="invalid Gmail response"):
            broker.get_profile(user_id="me")


def test_stream_stops_on_size_limit(monkeypatch):
    from plugins.attention_gmail import transport

    monkeypatch.setattr(transport, "_MAX_RESPONSE_BYTES", 8)

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield b"12345"
            yield b"67890"
            pytest.fail("read past the size limit")

    with make_broker(lambda _: httpx.Response(200, stream=Body())) as broker:
        with pytest.raises(GmailHistoryError, match="response exceeds byte limit"):
            broker.get_profile(user_id="me")


def test_transport_timeout_is_redacted_and_not_retried():
    calls = []

    def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("private exception text", request=request)

    with make_broker(handle) as broker:
        with pytest.raises(GmailHistoryError, match="Gmail read failed") as exc:
            broker.get_profile(user_id="me")
    assert len(calls) == 1
    assert "private exception text" not in str(exc.value)
