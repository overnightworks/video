"""What the operator names, checked against the service's own limits.

Every check runs before any service starts, and each refusal is one line that names
the argument or setting it refuses.
"""

from __future__ import annotations

import os
import wave
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, override

from pydantic import ValidationError

from card_record import present
from video_client.session_wire import BYTES_PER_SAMPLE, PcmFormat
from video_service.config import Settings
from video_service.looks import LookFailure, LookRefusedError, decode_image
from video_service.providers import ProviderName

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

MINIMUM_AUDIO_SECONDS: Final = 1
# The service's own settings name the variables that configure it.
ENVIRONMENT_PREFIX: Final = present(Settings.model_config.get("env_prefix"))
PROVIDER_VARIABLE: Final = f"{ENVIRONMENT_PREFIX}PROVIDER"
FAKE_PROVIDER: Final = MappingProxyType({PROVIDER_VARIABLE: ProviderName.FAKE.value})
_PROVIDER_FIELDS: Final = ("provider_root", "card_memory_mb")


@dataclass(frozen=True)
class Audio:
    """PCM16 mono audio and its rate."""

    rate: int
    pcm: bytes

    @property
    def samples(self) -> int:
        """How many samples the audio holds."""
        return len(self.pcm) // BYTES_PER_SAMPLE

    @property
    def milliseconds(self) -> int:
        """The audio's length."""
        return self.samples * 1000 // self.rate


def read_audio(path: Path) -> Audio:
    """The PCM of a mono 16-bit WAV file of enough length at a rate the wire carries."""
    try:
        with wave.open(str(path)) as source:
            shape = (
                source.getnchannels(),
                source.getsampwidth(),
                source.getframerate(),
            )
            pcm = source.readframes(source.getnframes())
    except (OSError, EOFError, wave.Error) as error:
        # An empty file or one cut inside its header raises an `EOFError` with no text.
        reason = str(error) or "the file ends inside its header"
        message = f"{path}: the audio cannot be read ({reason})"
        raise SystemExit(message) from None
    try:
        PcmFormat(type="audio/pcm", rate=shape[2])
    except ValidationError:
        shape = (0, 0, 0)
    audio = Audio(rate=shape[2], pcm=pcm)
    if shape[:2] != (1, BYTES_PER_SAMPLE) or (
        audio.milliseconds < MINIMUM_AUDIO_SECONDS * 1000
    ):
        message = (
            f"{path}: the audio must be a mono 16-bit WAV of at least "
            f"{MINIMUM_AUDIO_SECONDS} second at a rate the wire carries"
        )
        raise SystemExit(message)
    return audio


def checked_record(path: Path, option: str = "--record") -> Path:
    """The file's absolute path, once it names a file in a writable directory."""
    record = path.resolve()
    directory = record.parent
    if record.is_dir() or not (
        directory.is_dir() and os.access(directory, os.W_OK | os.X_OK)
    ):
        message = (
            f"{option} {path}: it must name a file in an existing writable directory"
        )
        raise SystemExit(message)
    return record


def record_below_start_folder(path: Path) -> Path:
    """The checked record, once it lies below the folder the command started in."""
    record = checked_record(path)
    if not record.is_relative_to(Path.cwd().resolve()):
        message = (
            f"--record {path}: it must lie below the start folder; "
            "start the command in the record's folder"
        )
        raise SystemExit(message)
    return record


def checked_look_image(path: Path) -> bytes:
    """The file's bytes once the service's own limits accept them as a look's image."""
    limits = _GivenSettings(provider=ProviderName.FAKE)
    try:
        data = path.read_bytes()
    except OSError as error:
        message = f"--look-image {path}: it cannot be read ({error.strerror})"
        raise SystemExit(message) from None
    reason = LookFailure.TOO_LARGE.value if len(data) > limits.look_max_bytes else None
    try:
        if reason is None:
            decode_image(data, limits.look_max_pixels)
    except LookRefusedError as refused:
        reason = refused.failure.value
    if reason is not None:
        message = f"--look-image {path}: the service refuses it ({reason})"
        raise SystemExit(message)
    return data


class _GivenSettings(Settings):
    """`Settings` judged from the values given alone, never from the environment."""

    @classmethod
    @override
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


def checked_lags(texts: Sequence[str]) -> list[int]:
    """The lags named, once the service accepts each and none is named twice.

    The refusal is one line that names the argument.
    """
    lags: list[int] = []
    for text in texts:
        try:
            lag = int(text)
            _GivenSettings(provider=ProviderName.FAKE, max_lag_ms=lag)
        except ValueError, ValidationError:
            message = f"--lag-ms {text}: the service takes whole numbers of at least 1"
            raise SystemExit(message) from None
        lags.append(lag)
    if len(set(lags)) != len(lags):
        message = "--lag-ms names a value twice"
        raise SystemExit(message)
    return lags


@dataclass(frozen=True)
class CardProvider:
    """The operator's provider settings, as the service gets them, and the cap."""

    environment: dict[str, str]
    card_memory_mb: int


def card_provider(environ: Mapping[str, str]) -> CardProvider:
    """The operator's two provider settings, once the service's own fields accept them.

    The refusal names the setting alone: the validation error carries the value.
    """
    variables = {
        name: f"{ENVIRONMENT_PREFIX}{name.upper()}" for name in _PROVIDER_FIELDS
    }
    given = {
        name: environ[variable]
        for name, variable in variables.items()
        if variable in environ
    }
    if "provider_root" not in given:
        message = f"{variables['provider_root']} is required without --dry-run"
        raise SystemExit(message)
    try:
        settings = _GivenSettings.model_validate(
            {"provider": ProviderName.FLASHHEAD_LITE, **given}
        )
    except ValidationError as error:
        field_name = str(error.errors()[0]["loc"][0])
        message = f"{ENVIRONMENT_PREFIX}{field_name.upper()} is missing or invalid"
        raise SystemExit(message) from None
    environment = {PROVIDER_VARIABLE: ProviderName.FLASHHEAD_LITE.value} | {
        variables[name]: value for name, value in given.items()
    }
    # The service's settings refuse `flashhead-lite` without its cap.
    return CardProvider(environment, present(settings.card_memory_mb))
