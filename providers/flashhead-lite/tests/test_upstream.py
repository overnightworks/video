"""The import owner binds upstream's inference module and its audio encoder works."""

from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

import pytest
import torch
from card_host_import import import_inference_as_a_card_host
from flash_head.audio_analysis.wav2vec2 import Wav2Vec2Model
from transformers import Wav2Vec2Config
from video_provider_flashhead_lite.upstream import import_inference

pytestmark = pytest.mark.integration

_UPSTREAM_ENTRY_POINTS = (
    "get_pipeline",
    "get_base_data",
    "get_infer_params",
    "get_audio_embedding",
    "run_pipeline",
)


@pytest.fixture
def fresh_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "flash_head.inference", raising=False)
    monkeypatch.delattr(sys.modules["flash_head"], "inference", raising=False)


@pytest.mark.usefixtures("fresh_import")
@pytest.mark.parametrize("entry_point", _UPSTREAM_ENTRY_POINTS)
def test_upstream_inference_offers_its_entry_points(
    entry_point: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    inference = import_inference()

    assert callable(getattr(inference, entry_point))


def test_upstream_inference_imports_on_a_host_with_a_card() -> None:
    # A fresh interpreter: a fork would share this one's imported modules.
    host = multiprocessing.get_context("spawn").Process(
        target=import_inference_as_a_card_host,
    )

    host.start()
    host.join()

    assert host.exitcode == 0, "the import failed: its traceback is on stderr"


@pytest.mark.usefixtures("fresh_import")
def test_import_leaves_the_working_directory_as_it_found_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    import_inference()

    assert Path.cwd() == tmp_path


@pytest.mark.usefixtures("fresh_import")
def test_failed_import_leaves_the_working_directory_as_it_found_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callers_directory = tmp_path / "callers"
    callers_directory.mkdir()
    directory_without_the_package = tmp_path / "empty"
    directory_without_the_package.mkdir()
    monkeypatch.chdir(callers_directory)

    with pytest.raises(FileNotFoundError):
        import_inference(directory_without_the_package)

    assert Path.cwd() == callers_directory


def test_audio_encoder_returns_the_hidden_states_of_every_layer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    import_inference()
    # A second import must leave the encoder as the first one did.
    import_inference()

    layers = 2
    hidden_size = 16
    sequence_length = 10
    encoder = Wav2Vec2Model(
        Wav2Vec2Config(
            hidden_size=hidden_size,
            num_hidden_layers=layers,
            num_attention_heads=2,
            intermediate_size=32,
            conv_dim=(8, 8),
            conv_stride=(5, 2),
            conv_kernel=(10, 3),
            num_conv_pos_embeddings=4,
            num_conv_pos_embedding_groups=2,
        ),
    ).eval()

    speech = torch.randn(1, 4000)
    every_layer = encoder.encoder.layers
    outputs_of_shorter_encoders: list[torch.Tensor] = []

    with torch.no_grad():
        output = encoder(speech, seq_len=sequence_length, output_hidden_states=True)
        # State n is what an encoder of the first n layers alone puts out.
        for kept in range(layers + 1):
            encoder.encoder.layers = every_layer[:kept]
            shorter = encoder(speech, seq_len=sequence_length)
            outputs_of_shorter_encoders.append(shorter.last_hidden_state)

    assert output.hidden_states is not None
    assert output.hidden_states[-1].shape == (1, sequence_length, hidden_size)
    for state, expected in zip(
        output.hidden_states, outputs_of_shorter_encoders, strict=True
    ):
        torch.testing.assert_close(state, expected)
