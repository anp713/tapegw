"""tapegw: S3 gateway to LTFS tape."""
import os as _os


def _read_version() -> str:
    """The VERSION file next to the package: /opt/tapegw/VERSION when installed, the checkout's otherwise."""
    try:
        with open(_os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "VERSION")) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


__version__ = _read_version()
