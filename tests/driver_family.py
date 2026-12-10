"""Patch a name on every module of the spine driver's family that binds it.

``spine.driver`` is the facade the tests import, and the git chokepoint, the publish path
and the commit path live in its owner modules (``driver._OWNERS``). Each module binds the
names it reads, such as ``_git``, ``subprocess`` and ``require_pinned``. The facade is a
plain module, so a patch of it alone changes the facade's own binding and leaves the
owners running the real object. A test that fakes one of those names patches it here
instead. ``tests/test_driver_owner_bindings.py`` fails when a test patches through the
facade a name an owner reads and binds.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

import pytest

from auto_improvement.spine import driver


def family() -> tuple[ModuleType, ...]:
    """The facade, then its owner modules, lowest layer first."""
    return (driver, *(sys.modules[name] for name in driver._OWNERS))


def patch_family(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> tuple[str, ...]:
    """Set *name* to *value* on every family module that binds it, through *monkeypatch*,
    so the test's teardown undoes each one, and return those modules' names.

    Raises :class:`AttributeError` when no module binds *name*: a patch that lands nowhere
    would leave the code it meant to fake running for real.
    """
    holders = [module for module in family() if name in vars(module)]
    if not holders:
        raise AttributeError(f"no module of the spine driver's family binds {name!r}")
    for module in holders:
        monkeypatch.setattr(module, name, value)
    return tuple(module.__name__ for module in holders)
