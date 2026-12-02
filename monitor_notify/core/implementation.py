"""Implementation loader.

An implementation is a Python package under `implementations/<name>/`
that exposes three (optionally four) module-level functions:

    build_sources() -> list[SourceProfile]
    build_adapters(session_manager) -> dict[str, BaseAdapter]
    build_evaluators() -> dict[str, BaseEvaluator]
    build_discovery_modules(*, database, adapters) -> list[BaseDiscovery]
        (optional; omit if the implementation has no discovery UI)

The loader imports the package by name and validates the shape of its
exports. Everything the framework needs is by convention; there is no
registration step beyond having these functions.
"""
from __future__ import annotations

import importlib
import logging

from .config import IMPLEMENTATION
from .exceptions import ConfigError

logger = logging.getLogger(__name__)


REQUIRED_FUNCTIONS = (
    "build_sources",
    "build_adapters",
    "build_evaluators",
)
OPTIONAL_FUNCTIONS = ("build_discovery_modules",)


def load_implementation(name: str | None = None):
    """Import the implementation package and validate its exports.

    Returns the module object. Raises ConfigError with a clear message
    if the package is missing or does not export the required shape.
    """
    name = (name or IMPLEMENTATION or "").strip()
    if not name:
        raise ConfigError(
            "IMPLEMENTATION is not set. Set it to the name of a package "
            "under implementations/."
        )

    module_path = f"implementations.{name}"
    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ConfigError(
            f"Could not import {module_path}: {exc}. Ensure the package "
            f"exists and is on the Python path."
        ) from exc

    for attr in REQUIRED_FUNCTIONS:
        if not callable(getattr(module, attr, None)):
            raise ConfigError(
                f"Implementation {name!r} is missing a callable {attr}(). "
                f"See docs/writing_an_adapter.md."
            )

    for attr in OPTIONAL_FUNCTIONS:
        if getattr(module, attr, None) is not None and not callable(
            getattr(module, attr)
        ):
            raise ConfigError(
                f"Implementation {name!r} exports {attr} but it is not "
                f"callable."
            )

    logger.info("Loaded implementation: %s", module_path)
    return module