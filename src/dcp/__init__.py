"""DCP: Pluggable, high-efficiency, low-storage development control plane."""

def __getattr__(name):
    if name == "__version__":
        from .core.version import __version__
        return __version__
    raise AttributeError(name)
