"""Owner-only application previews."""

from . import panel as panel
from .profile import IngressProfile

key = "ingresses"
profile_model = IngressProfile


def validate_provider(provider):
    if not callable(getattr(provider.Integration, "preview_target", None)):
        raise ValueError(f"{provider.key} does not support ingresses")
