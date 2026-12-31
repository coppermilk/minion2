# Copyright (C) 2026 Artem Herych. All rights reserved.
# Proprietary -- no use without the author's prior approval.
"""Public-feed boundary: read one small JSON document over HTTPS.

A sanctioned ``requests`` import site (REQ-ARC-002). No cookies, no
write: a GET of the site's address, bounded in wall time and in size. A
role token is sent only when the caller passes one (the post feed hides
the plan ahead from a reader without it). A failure RAISES
``FeedUnreachableError`` naming the address and the reason, so the
caller -- a background worker -- logs and waits for its next tick
instead of reading "no feed" as "nothing to do". ``location`` only asks
where an address redirects, and answers '' when it leads nowhere.

The site sits behind Cloudflare, which turns away the stdlib's default
client name (403), so the client says who it is.
"""

from __future__ import annotations

TIMEOUT_SEC = 30.0
"""Wall-time bound on one read."""
LOCATION_TIMEOUT_SEC = 10.0
"""Wall-time bound on asking where an address leads."""
LIMIT_BYTES = 1_000_000
"""A feed larger than this is refused rather than read into memory."""
USER_AGENT = 'minion2-feed/1'


class FeedUnreachableError(RuntimeError):
    """The feed could not be read; the message names the address and why."""


def location(url: str, timeout: float = LOCATION_TIMEOUT_SEC) -> str:
    """Return where ``url`` redirects, not followed; '' = no redirect.

    A HEAD, so nothing is downloaded. A failure is '' as well: the caller
    asks again later either way.
    """
    import requests

    try:
        resp = requests.head(
            url,
            headers={'User-Agent': USER_AGENT},
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException:
        return ''
    return resp.headers.get('Location', '') if resp.is_redirect else ''


def read(url: str, timeout: float = TIMEOUT_SEC, token: str = '') -> str:
    """Return the body at ``url`` as text (UTF-8); ``token`` -- a Bearer."""
    import requests

    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        with requests.get(
            url,
            headers=headers,
            timeout=timeout,
            stream=True,
        ) as resp:
            resp.raise_for_status()
            body = resp.raw.read(LIMIT_BYTES + 1, decode_content=True)
    except requests.RequestException as exc:
        msg = f'{url}: {type(exc).__name__}'
        raise FeedUnreachableError(msg) from None
    if len(body) > LIMIT_BYTES:
        msg = f'{url}: larger than {LIMIT_BYTES} bytes'
        raise FeedUnreachableError(msg)
    try:
        return body.decode('utf-8')
    except UnicodeDecodeError as exc:
        msg = f'{url}: not UTF-8 at byte {exc.start}'
        raise FeedUnreachableError(msg) from None
