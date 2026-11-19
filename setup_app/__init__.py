"""The gigloop installer.

Deliberately stdlib-only: it has to run *before* the package is installed, on a machine
that may have nothing but Python. Everything that needs dependencies happens inside the
virtual environment it creates, never in the interpreter running this code.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
