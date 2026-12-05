"""Read-only Gmail HTTP boundary; enrollment and refresh belong to the caller's credential owner."""

import json
import re
from collections.abc import Callable
from types import TracebackType
from typing import Self
from urllib.parse import quote

import httpx

from .binding import validate_mailbox_address
from .history import GmailHistoryError, _history_id, _text
from .pagination import GmailAuthRevoked, GmailCursorExpired

_GMAIL_USERS = "https://gmail.googleapis.com/gmail/v1/users"
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_BEARER = re.compile(r"[A-Za-z0-9._~+/=-]{1,8192}")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    raise ValueError("non-JSON constant")


class GmailReadBroker:
    """Request profile and history only, using a trusted per-mailbox token resolver.

    Intended for the credential-owner side. The operation interface does not
    return tokens, but this class is not process isolation. No grant scope is
    inferred here; enrollment must validate scopes and account ownership.
    """

    def __init__(
        self,
        expected_address: str,
        access_token: Callable[[], str],
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._address = validate_mailbox_address(expected_address)
        self._access_token = access_token
        self._client = httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(10.0),
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get_profile(self, *, user_id: str) -> object:
        if type(user_id) is not str or user_id != "me":
            raise GmailHistoryError("mailbox request mismatch")
        return self._get("me/profile", {})

    def list_history(
        self, *, user_id: str, start_history_id: str, page_token: str | None
    ) -> object:
        if type(user_id) is not str or user_id != self._address:
            raise GmailHistoryError("mailbox request mismatch")
        params = {"startHistoryId": _history_id(start_history_id)}
        if page_token is not None:
            params["pageToken"] = _text(page_token)
        return self._get(
            f"{quote(self._address, safe='')}/history", params, history=True
        )

    def _get(
        self, path: str, params: dict[str, str], *, history: bool = False
    ) -> object:
        try:
            token = self._access_token()
        except Exception:
            raise GmailHistoryError("Gmail credential owner unavailable") from None
        if type(token) is not str or not _BEARER.fullmatch(token):
            raise GmailHistoryError(
                "Gmail credential owner returned invalid authorization"
            )
        try:
            with self._client.stream(
                "GET",
                f"{_GMAIL_USERS}/{path}",
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
            ) as response:
                status = response.status_code
                if status == 401:
                    raise GmailAuthRevoked("Gmail authorization unavailable")
                if status == 404 and history:
                    raise GmailCursorExpired("Gmail history anchor unavailable")
                if status != 200:
                    raise GmailHistoryError(f"Gmail read refused (HTTP {status})")
                encoding = response.headers.get("Content-Encoding", "identity")
                if encoding.strip().lower() != "identity":
                    raise GmailHistoryError("unsupported Gmail response encoding")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise GmailHistoryError("Gmail response exceeds byte limit")
                    body.extend(chunk)
        except httpx.HTTPError:
            raise GmailHistoryError("Gmail read failed") from None
        try:
            payload = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except ValueError, RecursionError:
            raise GmailHistoryError("invalid Gmail response") from None
        if type(payload) is not dict:
            raise GmailHistoryError("invalid Gmail response")
        return payload
