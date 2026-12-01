# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Team-board boundary: call one tool of the site's MCP server (requests).

A sanctioned ``requests`` import site (REQ-ARC-002). The site's board
(daetotyoma.com) is written only through its MCP endpoint: one stateless
JSON-RPC ``tools/call`` per POST, a role token as the Bearer. The site
signs every note with the token's role, so what the poster writes there is
signed as the poster, and what it reads back carries the signature the
SERVER put on it -- the one thing an approval may be trusted by.

A failure RAISES ``BoardUnreachableError`` naming the tool and the reason
-- never the token -- so the caller, a background worker, logs and tries
again on its next tick instead of reading "no answer" as "no".
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

TIMEOUT_SEC = 30.0
"""Wall-time bound on one call."""
LIMIT_BYTES = 1_000_000
"""A reply larger than this is refused rather than read into memory."""
USER_AGENT = 'minion2-board/1'


class BoardUnreachableError(RuntimeError):
    """The call did not give a result; the message names the tool and why."""


class BoardRefusedError(BoardUnreachableError):
    """The site answered, and the answer is no (``isError``: not found...)."""


@dataclass(frozen=True)
class Endpoint:
    """The MCP address and the role token it is called with."""

    url: str
    token: str = ''

    def __repr__(self) -> str:
        """Name the address only: the token never reaches a log line."""
        return f'Endpoint({self.url!r})'


def call(
    endpoint: Endpoint, tool: str, arguments: dict[str, object]
) -> dict[str, Any]:
    """Return the tool's ``structuredContent`` (its JSON answer)."""
    import requests

    body = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {'name': tool, 'arguments': arguments},
    }
    try:
        with requests.post(
            endpoint.url,
            json=body,
            headers={
                'User-Agent': USER_AGENT,
                'Accept': 'application/json, text/event-stream',
                'Authorization': f'Bearer {endpoint.token}',
            },
            timeout=TIMEOUT_SEC,
            stream=True,
        ) as resp:
            resp.raise_for_status()
            raw = resp.raw.read(LIMIT_BYTES + 1, decode_content=True)
    except requests.RequestException as exc:
        msg = f'{tool}: {type(exc).__name__}'
        raise BoardUnreachableError(msg) from None
    if len(raw) > LIMIT_BYTES:
        msg = f'{tool}: larger than {LIMIT_BYTES} bytes'
        raise BoardUnreachableError(msg)
    return _result(tool, raw)


def _result(tool: str, raw: bytes) -> dict[str, Any]:
    """Unwrap a JSON-RPC reply; a protocol or tool error raises."""
    try:
        reply = json.loads(raw)
    except ValueError:
        msg = f'{tool}: not JSON'
        raise BoardUnreachableError(msg) from None
    result = reply.get('result') if isinstance(reply, dict) else None
    if isinstance(result, dict) and result.get('isError'):
        msg = f'{tool}: refused ({_first_text(result)[:200]})'
        raise BoardRefusedError(msg)
    if not isinstance(result, dict):
        error = reply.get('error') if isinstance(reply, dict) else None
        text = str(error.get('message', '')) if isinstance(error, dict) else ''
        msg = f'{tool}: no result ({text[:200]})'
        raise BoardUnreachableError(msg)
    data = result.get('structuredContent')
    if not isinstance(data, dict):
        msg = f'{tool}: no structured answer'
        raise BoardUnreachableError(msg)
    return data


def _first_text(result: object) -> str:
    """Return the first text block of a tool result, or ''."""
    if not isinstance(result, dict):
        return ''
    for block in result.get('content') or ():
        if isinstance(block, dict) and block.get('type') == 'text':
            return str(block.get('text', ''))
    return ''
