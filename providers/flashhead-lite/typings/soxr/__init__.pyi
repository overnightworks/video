from numpy import float32
from numpy.typing import NDArray

class ResampleStream:
    def __init__(
        self, in_rate: float, out_rate: float, num_channels: int, dtype: str
    ) -> None: ...
    def resample_chunk(
        self, x: NDArray[float32], last: bool = False
    ) -> NDArray[float32]: ...
