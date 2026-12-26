"""The two risk consents live in a masked file of their own, moved out of ``config.json`` once."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import pytest

from auto_improvement.backend import _host, consents, hooks, legacy_bots, pr_watchers, routes, runner
from auto_improvement.backend import store
from .app_corpus import APP_ROOT

BOTH_ON = {consents.UNSANDBOXED_AGENT: True, consents.WATCHER_EGRESS: True}


def _config(payload: dict[str, Any]) -> None:
    store.write_json_atomic(store.config_path(), payload)


def _on_disk() -> dict[str, Any]:
    return store.read_json(store.config_path(), {})


def _accepted() -> tuple[bool, bool]:
    return runner._unsandboxed_agent_accepted(), pr_watchers._watcher_egress_accepted()


def test_the_folder_is_the_declared_credential_mask() -> None:
    manifest = json.loads((APP_ROOT / "app.json").read_text(encoding="utf-8"))
    assert manifest["credentialMasks"] == [f"{consents.DIRNAME}/"]
    assert consents.path().parent == store.data_dir() / consents.DIRNAME


def test_what_was_set_is_carried_over_once(caplog: pytest.LogCaptureFixture) -> None:
    _config({"maxCycles": 4, **BOTH_ON})
    with caplog.at_level(logging.INFO, logger=consents.logger.name):
        assert _accepted() == (True, True)
        assert _accepted() == (True, True)
    assert _on_disk() == {"maxCycles": 4}
    assert caplog.text.count("carried over") == 1
    assert routes._config_as_used() == {"maxCycles": 4, **BOTH_ON}
    if os.name == "posix":
        assert consents.path().stat().st_mode & 0o777 == 0o600


def test_nothing_set_still_marks_the_move_done() -> None:
    _config({"maxCycles": 4})
    assert _accepted() == (False, False)
    assert consents.path().exists()
    _config({"maxCycles": 4, **BOTH_ON})
    assert _accepted() == (False, False)


@pytest.mark.parametrize("value", ["true", 1, None, False])
def test_a_value_that_was_not_the_json_true_is_carried_over_as_off(value: Any) -> None:
    _config({consents.WATCHER_EGRESS: value})
    assert _accepted() == (False, False)


def test_a_failed_write_changes_nothing_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config(BOTH_ON)

    def _full(_changes: dict[str, bool]) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as scoped:
        scoped.setattr(consents, "write", _full)
        assert _accepted() == (False, False)
        assert _on_disk() == BOTH_ON
        assert not consents.path().exists()
    assert _accepted() == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [True, False])
async def test_a_replaced_config_changes_no_consent_and_a_start_cleans_it(
    monkeypatch: pytest.MonkeyPatch, stored: bool
) -> None:
    """Whatever ``config.json`` is replaced with, the consents stay what the owner set."""

    async def _no_bots(_ctx: Any) -> None:
        return None

    monkeypatch.setattr(legacy_bots, "start", _no_bots)
    consents.write(dict.fromkeys(consents.KEYS, stored))
    _config({"maxCycles": 9, **dict.fromkeys(consents.KEYS, not stored)})
    assert _accepted() == (stored, stored)
    assert routes._config_as_used() == {"maxCycles": 9, **dict.fromkeys(consents.KEYS, stored)}
    await hooks.on_startup(_host.bound())
    assert _on_disk() == {"maxCycles": 9}
    assert _accepted() == (stored, stored)
    _config({})
    assert _accepted() == (stored, stored)


@pytest.mark.parametrize("damaged", [b"{", b"[]", b"\xff", b"x" * 5000])
def test_an_unreadable_file_reads_as_off_and_adopts_nothing(damaged: bytes) -> None:
    consents.write(BOTH_ON)
    consents.path().write_bytes(damaged)
    _config(BOTH_ON)
    assert _accepted() == (False, False)


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_a_linked_file_reads_as_off(link: Any) -> None:
    consents.write(BOTH_ON)
    real = store.data_dir() / "elsewhere.json"
    consents.path().rename(real)
    link(real, consents.path())
    assert _accepted() == (False, False)
