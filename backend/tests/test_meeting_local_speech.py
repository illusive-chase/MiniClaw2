"""On-device speech models: catalog, pinned download verification, STT specs."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miniclaw2.meeting.audio import local_speech
from miniclaw2.meeting.audio.local_speech import LocalModel
from miniclaw2.meeting.audio.stt import (
    LocalSpeechSTT,
    build_stt,
    voice_stays_local,
)


class _Response:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def raise_for_status(self) -> None:
        return None

    def iter_bytes(self, size: int = 0):
        for start in range(0, len(self.data), size or len(self.data)):
            yield self.data[start:start + (size or len(self.data))]

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _Client:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.urls: list[str] = []

    def stream(self, method: str, url: str) -> _Response:
        self.urls.append(url)
        return _Response(self.data)

    def close(self) -> None:
        return None


class LocalSpeechCatalogTests(unittest.TestCase):
    def test_catalog_specs_are_local_stt_and_send_no_audio_off_machine(self) -> None:
        for spec in ("parakeet:v3", "canary:180m-flash", "whisper:small", "whisper:turbo"):
            self.assertTrue(local_speech.is_local(spec))
            self.assertTrue(voice_stays_local(spec))
            stt = build_stt(spec, language="zh")
            self.assertIsInstance(stt, LocalSpeechSTT)
            self.assertEqual(stt.name, spec)
        catalog = {item["spec"]: item for item in local_speech.catalog()}
        self.assertEqual(set(catalog), set(local_speech.MODELS))
        self.assertGreater(catalog["whisper:small"]["size_bytes"], 0)

    def test_pinned_files_are_sha256_checked(self) -> None:
        data = b"tiny-model-bytes"
        sha = hashlib.sha256(data).hexdigest()
        model = LocalModel(
            "tiny-folder",
            "acme/tiny",
            "rev123",
            {"weights.bin": ("onnx/weights.bin", len(data), sha)},
            "whisper",
            "quantized",
        )
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(
            os.environ, {"MINICLAW_MEETING_MODELS_DIR": raw}
        ), mock.patch.dict(local_speech.MODELS, {"tiny:v1": model}):
            self.assertFalse(local_speech.installed("tiny:v1"))
            progress: list[float] = []
            client = _Client(data)
            folder = local_speech.install(
                "tiny:v1", progress.append, http=client
            )
            self.assertEqual(folder, Path(raw) / "tiny-folder")
            self.assertTrue(local_speech.installed("tiny:v1"))
            self.assertEqual((folder / "weights.bin").read_bytes(), data)
            self.assertEqual(
                client.urls,
                ["https://huggingface.co/acme/tiny/resolve/rev123/onnx/weights.bin"],
            )
            self.assertEqual(progress[-1], 1.0)

            local_speech.remove("tiny:v1")
            self.assertFalse(local_speech.installed("tiny:v1"))
            bad = _Client(b"wrong-bytes")
            with self.assertRaises(local_speech.LocalSpeechError):
                local_speech.install("tiny:v1", http=bad)
            self.assertFalse((folder / "weights.bin").exists())

    def test_unknown_local_model_is_rejected(self) -> None:
        self.assertFalse(local_speech.is_local("unknown:model"))
        self.assertIsNotNone(local_speech.problem("unknown:model"))
        with self.assertRaises(local_speech.LocalSpeechError):
            local_speech.ensure_installed("unknown:model")


try:
    import numpy as _np
except ImportError:  # pragma: no cover - optional meeting-local-stt extra
    _np = None


@unittest.skipUnless(_np is not None, "numpy is part of the local speech extra")
class LocalModelLanguageTests(unittest.TestCase):
    """Whisper must use the session language instead of auto-detecting it."""

    class _Asr:
        def __init__(self) -> None:
            self.options: list[dict[str, object]] = []

        def recognize(self, wave, sample_rate: int, **kwargs: object) -> str:
            self.options.append(kwargs)
            return "ok"

    def _model(
        self,
        languages: tuple[str, ...] = (),
        *,
        accepts_language: bool = False,
        options: dict[str, object] | None = None,
    ) -> tuple[local_speech.Model, "LocalModelLanguageTests._Asr"]:
        model = local_speech.Model.__new__(local_speech.Model)
        model.np = _np
        model.spec = "test"
        model.languages = languages
        model.accepts_language = accepts_language
        model.options = dict(options or {})
        asr = self._Asr()
        model.asr = asr
        return model, asr

    def test_whisper_passes_explicit_language_hint(self) -> None:
        model, asr = self._model(accepts_language=True)
        pcm = (1000).to_bytes(2, "little", signed=True) * 2400
        model.transcribe(pcm, 24000, "zh")
        self.assertEqual(asr.options[-1], {"language": "zh"})
        model.transcribe(pcm, 24000, "")
        self.assertEqual(asr.options[-1], {})

    def test_other_auto_models_ignore_unsupported_hint(self) -> None:
        model, asr = self._model(accepts_language=False)
        pcm = (1000).to_bytes(2, "little", signed=True) * 2400
        model.transcribe(pcm, 24000, "zh")
        self.assertEqual(asr.options[-1], {})

    def test_restricted_models_take_only_supported_languages(self) -> None:
        model, asr = self._model(languages=("en", "de"))
        pcm = (1000).to_bytes(2, "little", signed=True) * 2400
        model.transcribe(pcm, 24000, "zh")
        self.assertEqual(asr.options[-1], {})
        model.transcribe(pcm, 24000, "en")
        self.assertEqual(asr.options[-1], {"language": "en"})


if __name__ == "__main__":
    unittest.main()
