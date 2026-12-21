"""Outbound redaction through the backend SDK's ``scrub_outbound``.

The one place the app names that SDK function. :func:`redact` runs the same pass
as ``ctx.scrub.outbound``: the gateway's credential pass, then the host's active
credential policy (an edition's extra patterns), then a suspicious link replaced
whole. It needs no app context, so the run's worker threads, the PR watcher
threads and the stdio MCP server use it as the backend does.

It raises when the pass cannot run: below the App Kit level this app needs, or
``PlatformCompositionError`` on a host whose policy could not be composed. Every
caller keeps its own fail-closed answer for that, so unscanned text never leaves.
The operational log lines in ``backend/``, ``spine/`` and ``profiles/`` take the
SDK's ``redact_log_line`` instead: the gateway's own pass for its log lines, by
reference, which runs the credential pass whatever the owner's redaction setting
says and withholds a line it cannot scan rather than raise.
"""

from __future__ import annotations

from . import _host

scrub_outbound = _host.need_sdk("scrub_outbound")


def redact(text: str) -> str:
    """*text* redacted for leaving the machine. Raises when the pass cannot run.

    Bound the result, never the input: a credential cut in half before the pass is a
    fragment no pattern matches.
    """
    return scrub_outbound(text).text


def credential_findings(text: str) -> int:
    """How many credentials the gateway's credential pass found in *text*.

    For a gate that refuses rather than rewrites (the push secret scan). Only the
    count leaves: the redacted text and the findings stay here. Raises when the pass
    cannot run.
    """
    return int(scrub_outbound(text).credentials_removed)
