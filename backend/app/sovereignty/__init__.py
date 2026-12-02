"""Data sovereignty: which data may reach which model.

Three levels (public < internal < restricted). Restricted data is only ever handled by the local model; anything else that
may reach a cloud model can first have personal data replaced by stable placeholders that are swapped back locally.
"""

from app.sovereignty.levels import LEVELS, PUBLIC, INTERNAL, RESTRICTED, higher, parse_level  # noqa: F401
from app.sovereignty.masking import DETECTORS, Masker, MaskedLLM, StreamUnmasker  # noqa: F401
