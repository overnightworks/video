"""Import upstream's inference module as a host with a card does, without a card.

torch answers that one card is visible, and `xfuser` then imports what it only
imports there. The answers stay for the life of the process, so this is for a
process of its own.
"""

from __future__ import annotations

import torch
from video_provider_flashhead_lite.upstream import import_inference


def import_inference_as_a_card_host() -> None:
    """Answer torch's card questions as such a host does, then import."""
    torch.cuda.is_available = lambda: True
    torch.cuda.device_count = lambda: 1
    torch.cuda.current_device = lambda: 0
    torch.cuda.get_device_name = lambda *_args, **_kwargs: "NVIDIA GeForce RTX 3090"
    import_inference()
