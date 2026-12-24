"""MediaStudio engine base: canonical editing model, MLT multi-track compiler and headless workers.

The package needs nothing beyond the Python standard library and never imports
Qt.  The pinned MLT runtime and its ``mlt7`` binding live outside the default
environment under ``.runtime`` and are loaded only through
:mod:`mediastudio.engines.mlt.runtime`.
"""

__version__ = "0.33.0a0"
