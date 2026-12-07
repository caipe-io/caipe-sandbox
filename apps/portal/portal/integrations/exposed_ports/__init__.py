"""Owner-only application previews."""

from . import panel as panel
from .profile import ExposedPortsProfile

key = "exposedPorts"
profile_model = ExposedPortsProfile


def validate_provider(provider):
    if not callable(getattr(provider.Integration, "preview_target", None)):
        raise ValueError(f"{provider.key} does not support exposedPorts")
