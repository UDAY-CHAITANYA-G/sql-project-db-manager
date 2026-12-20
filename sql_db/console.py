"""Terminal colour, shared by the CLI, the generator and the deployment core."""
import os

_ANSI = {
    "reset": "0", "bold": "1", "dim": "2",
    "red": "31", "green": "32", "yellow": "33",
    "blue": "34", "magenta": "35", "cyan": "36", "grey": "90",
}


def _enable_ansi():
    """Plain text by default so no raw ANSI escape codes (<- [32;1m) ever appear.

    Override with SQL_DB_COLOR=1 if you explicitly want ANSI colors.
    """
    forced = os.environ.get("SQL_DB_COLOR", "").strip().lower()
    return forced in ("1", "on", "true", "yes")


USE_COLOR = _enable_ansi()


def paint(text, *styles):
    """Wrap text in ANSI styles, or return it unchanged when colour is off."""
    if not USE_COLOR or not styles:
        return text
    codes = ";".join(_ANSI[s] for s in styles if s in _ANSI)
    if not codes:
        return text
    return f"\033[{codes}m{text}\033[0m"


def c_ok(t):      return paint(t, "green", "bold")
def c_fail(t):    return paint(t, "red", "bold")
def c_warn(t):    return paint(t, "yellow")
def c_info(t):    return paint(t, "cyan")
def c_dim(t):     return paint(t, "grey")
def c_head(t):    return paint(t, "bold")
def c_base(t):    return paint(t, "magenta")
