"""Compatibility namespace for the application-owned core package.

The implementation lives only in :mod:`apps.core`.  This package keeps
existing `core.*` imports working while the application remains organized
under `apps/core`.
"""
from pathlib import Path

__path__ = [str(Path(__file__).resolve().parent.parent / "apps" / "core")]
