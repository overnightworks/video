import torch
from PIL import Image

def get_cond_image_dict(
    cond_image_path_or_dir: str, use_face_crop: bool
) -> dict[str, Image.Image]: ...

class FlashHeadPipeline:
    person_name: str
    cond_image_dict: dict[str, Image.Image]
    original_color_reference: torch.Tensor
    ref_img_latent: torch.Tensor
    latent_motion_frames: torch.Tensor

    def __init__(
        self,
        checkpoint_dir: str,
        model_type: str,
        wav2vec_dir: str,
        device: str = "cuda",
        param_dtype: torch.dtype = ...,
        use_usp: bool = False,
    ) -> None: ...
    def generate(self, audio_embedding: torch.Tensor) -> torch.Tensor: ...
