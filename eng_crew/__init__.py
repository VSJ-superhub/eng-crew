from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from eng_crew.config import Settings, load_settings, settings

__version__ = "0.1.0"

__all__ = [
    "Settings",
    "load_settings",
    "settings",
    "__version__",
]


def __getattr__(name: str) -> Any:
    """The settings, read at first use: a wrong value in .env must not stop the
    import of the package, or `eng-crew` could not say what is wrong."""
    if name in ("Settings", "load_settings", "settings"):
        from eng_crew import config

        return getattr(config, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
