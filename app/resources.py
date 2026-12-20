"""Read-only Studio resources in a checkout or an unpacked Python wheel."""

from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
_BUNDLE = _PACKAGE / "_bundle"
BUNDLED = _BUNDLE.is_dir()
ROOT = _BUNDLE if BUNDLED else _PACKAGE.parent
COMPONENT_ROOT = ROOT / "novel" if BUNDLED else ROOT / "components" / "context-novel"
