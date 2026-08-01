"""Model-backed post-processing of a scraped record."""

from .annotation import Annotator
from .base import ModelError
from .research import Researcher

__all__ = ["Annotator", "ModelError", "Researcher"]
