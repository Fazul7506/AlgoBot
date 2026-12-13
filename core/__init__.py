"""Compatibility namespace for the relocated core Django application.

The application implementation lives in ``apps/core`` while existing Django
settings and internal imports use the stable ``core.*`` module path. Point this
package at the single implementation directory; do not duplicate application
code or load a second copy of the app.
"""
from pathlib import Path

__path__ = [str(Path(__file__).resolve().parent.parent / "apps" / "core")]
