"""Opt-in strictness: CI sets DANTE_REQUIRE_INTEGRATION=1 so that integration
coverage which would skip fails instead."""

import importlib
import os

import pytest


def required() -> bool:
    return os.environ.get("DANTE_REQUIRE_INTEGRATION") == "1"


def importorskip(name: str):
    return importlib.import_module(name) if required() else pytest.importorskip(name)
