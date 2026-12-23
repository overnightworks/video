"""The card-free environment the FlashHead lite tests share."""

from __future__ import annotations

import os

# Importing upstream already asks torch for a card, through xfuser, and the CUDA
# driver reads this once: it is set before pytest imports any test module.
os.environ["CUDA_VISIBLE_DEVICES"] = ""
