"""On-device speech-to-text: a small catalog of open models run by ONNX Runtime.

Adapted from Freefall's ``audio/local_speech.py`` (MIT, walidboulanouar/freefall):
the same model catalog, pinned Hugging Face revisions and SHA-256 checks, and
the same ``onnx-asr`` runtime. Models are installed into a local directory on
first use; after that transcription never leaves this machine.

Specs: ``parakeet:v3``, ``canary:180m-flash``, ``whisper:small``,
``whisper:turbo``. Needs the ``meeting-local-stt`` extra (``onnx-asr``,
``onnxruntime``, ``numpy``). ``onnx-asr`` is imported lazily so importing
``miniclaw2.meeting`` never requires the extra.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import os
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

RATE = 16_000
THREADS = 4  # more is slower for Parakeet on the machines measured
CHUNK = 1 << 20

DEFAULT = "whisper:small"


class LocalSpeechError(RuntimeError):
    """The local speech model cannot run. The message is for the user."""

    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail or message


class LocalSpeechCancelled(LocalSpeechError):
    """An install was cancelled because its model is no longer wanted."""


@dataclass(frozen=True)
class LocalModel:
    folder: str
    repo: str
    revision: str
    files: dict[str, tuple[str, int, str]]  # saved name: (repo name, bytes, sha256)
    kind: str  # onnx-asr's model type
    variant: str  # the file suffix onnx-asr looks for
    languages: tuple[str, ...] = ()  # () detects the language


MODELS: dict[str, LocalModel] = {
    "parakeet:v3": LocalModel(
        "parakeet-tdt-0.6b-v3-int8",
        "istupakov/parakeet-tdt-0.6b-v3-onnx",
        "36f28a2de19134f6ff12d6fe9da639041b92ae7f",
        {
            "config.json": ("config.json", 131, "7bca5613d27a6afbd685bc7fed04a216e75370c5e62db1d14dbd97bbdc8b29cd"),
            "vocab.txt": ("vocab.txt", 93939, "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d"),
            "decoder_joint-model.int8.onnx": (
                "decoder_joint-model.int8.onnx",
                18202004,
                "eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70",
            ),
            "encoder-model.int8.onnx": (
                "encoder-model.int8.onnx",
                652183999,
                "6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09",
            ),
        },
        "nemo-conformer-tdt",
        "int8",
    ),
    # The int8 encoder invents text on CPUs without VNNI (Intel Macs), so this
    # pairs the full-precision encoder with the int8 decoder.
    "canary:180m-flash": LocalModel(
        "canary-180m-flash-mix",
        "istupakov/canary-180m-flash-onnx",
        "a9b578f6113a23995e1e75224ead44db1582e74b",
        {
            "config.json": ("config.json", 193, "9aaa81c1b2c812b338e9ad4fbe008ce5e8f0dea54adcf7730b5409af0e494734"),
            "vocab.txt": ("vocab.txt", 53555, "2dae6fc7815f9640645e0c765522b278ee0cef49b482d91f6913e334628d3e77"),
            "decoder-model.mix.onnx": (
                "decoder-model.int8.onnx",
                85218444,
                "e606b2a5560c1d6f2438c81bca47788ba2a23fa084d2175bb3671d164dc80a2a",
            ),
            "encoder-model.mix.onnx": (
                "encoder-model.onnx",
                497039619,
                "412ba7a5e2c8c4b925ac3a3d7c2447e631c4d19c7908311a0709c3db36eb051f",
            ),
        },
        "nemo-conformer-aed",
        "mix",
        ("en", "de", "es", "fr"),
    ),
    "whisper:small": LocalModel(
        "whisper-small-quantized",
        "onnx-community/whisper-small",
        "36050c46d777d46dc4b5f43f6d90574fc38f8732",
        {
            "config.json": ("config.json", 2227, "457854d452f17661e197d74aee12b8e74fb75ba30ebfaa7426d0d61ea1e08a18"),
            "vocab.json": ("vocab.json", 1036584, "50d6a919f0a0601d56a04eb583c780d18553aa388254ba3158eb6a00f13e2c1a"),
            "added_tokens.json": (
                "added_tokens.json",
                34604,
                "9715fd2243b6f06a5858b5e32950d2853f73dd5bc201aafcf76f5082a2d8acd1",
            ),
            "encoder_model_quantized.onnx": (
                "onnx/encoder_model_quantized.onnx",
                92326160,
                "a43a83f3c5361cd591cfa7c36f14b43cf7cb22f47a415cc14a8d557be800fa92",
            ),
            "decoder_model_merged_quantized.onnx": (
                "onnx/decoder_model_merged_quantized.onnx",
                156750845,
                "ec07c3cbb64172c39791e26ee870a65ac22b458c36722bfe2776b3dbf741e0c9",
            ),
        },
        "whisper",
        "quantized",
    ),
    "whisper:turbo": LocalModel(
        "whisper-large-v3-turbo-quantized",
        "onnx-community/whisper-large-v3-turbo",
        "360ebcde2559d60bb474678be3c1de9ef347d01a",
        {
            "config.json": ("config.json", 1332, "35cd83669f75bc2867f3b3a4461850392d5e308cd6ea951c3700539883c28df1"),
            "vocab.json": ("vocab.json", 1036558, "e2aa043ef015641d363d8288e7c241c85e36a5c761fb303598e0710233344387"),
            "added_tokens.json": (
                "added_tokens.json",
                34648,
                "3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0",
            ),
            "encoder_model_quantized.onnx": (
                "onnx/encoder_model_quantized.onnx",
                644822195,
                "d2f853dc3254fdc0079f55dd4433ea716ac98ec5574d3b475f288f2a77cebba9",
            ),
            "decoder_model_merged_quantized.onnx": (
                "onnx/decoder_model_merged_quantized.onnx",
                439936716,
                "61481bd3be3a445d5a4b9070e8f8b2c6cc4fbbbbdc9f0e7ed048a132b8b84e0d",
            ),
        },
        "whisper",
        "quantized",
    ),
}

MODEL_LABELS: dict[str, str] = {
    "parakeet:v3": "Parakeet TDT 0.6B v3（英文等欧洲语言，约 670 MB）",
    "canary:180m-flash": "Canary 180M Flash（英/德/西/法，约 580 MB）",
    "whisper:small": "Whisper Small（多语言含中文/日文，约 250 MB）",
    "whisper:turbo": "Whisper Large v3 Turbo（多语言，约 1.1 GB）",
}


def is_local(spec: str) -> bool:
    return (spec or "").strip() in MODELS


def models_root() -> Path:
    override = os.environ.get("MINICLAW_MEETING_MODELS_DIR")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MiniClaw2/meeting-models"
    return Path.home() / ".cache/miniclaw2/meeting-models"


def model_dir(spec: str) -> Path:
    return models_root() / MODELS[spec].folder


def python_supported() -> bool:
    return (3, 12) <= sys.version_info[:2] < (3, 14)


def runtime_available() -> bool:
    try:
        return all(
            importlib.metadata.distribution(d).read_text("INSTALLER")
            for d in ("onnx-asr", "onnxruntime", "numpy")
        )
    except importlib.metadata.PackageNotFoundError:
        return False


def installed(spec: str) -> bool:
    if spec not in MODELS:
        return False
    folder = model_dir(spec)
    return all(
        (folder / name).is_file()
        and (folder / name).stat().st_size == size
        for name, (_, size, _) in MODELS[spec].files.items()
    )


def problem(spec: str) -> str | None:
    """Why this model cannot run now, or ``None`` when it can."""
    if spec not in MODELS:
        return f"unknown local speech model: {spec!r}"
    if not python_supported():
        return (
            "on-device speech needs Python 3.12 or 3.13; "
            f"MiniClaw2 runs on {sys.version_info[0]}.{sys.version_info[1]}"
        )
    if not runtime_available():
        return (
            "on-device speech runtime is not installed; install the "
            "meeting-local-stt extra (onnx-asr, onnxruntime, numpy)"
        )
    if not installed(spec):
        return (
            f"speech model {spec} is not downloaded yet; "
            "it will be installed when a meeting starts"
        )
    return None


def model_size(spec: str) -> int:
    return sum(size for _, size, _ in MODELS[spec].files.values())


def catalog(*, runtime: bool | None = None) -> list[dict[str, Any]]:
    """Serializable model list for API/UI selection (no runtime import).

    ``runtime`` lets the caller that runs the meeting process supply its own
    answer instead of this process's import state (the two can differ).
    """
    runtime_ok = (
        runtime if runtime is not None
        else python_supported() and runtime_available()
    )
    info: list[dict[str, Any]] = []
    for spec, model in MODELS.items():
        info.append({
            "spec": spec,
            "label": MODEL_LABELS.get(spec, spec),
            "size_bytes": model_size(spec),
            "languages": list(model.languages),
            "installed": installed(spec),
            "runtime_available": runtime_ok,
        })
    return info


_install_lock = threading.Lock()
_LOCK_POLL_SECONDS = 0.2


def _check_cancel(cancel: threading.Event | None, spec: str) -> None:
    if cancel is not None and cancel.is_set():
        raise LocalSpeechCancelled(f"install of {spec} was cancelled")


def install(
    spec: str,
    progress: Callable[[float], None] = lambda _: None,
    *,
    http: Any | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    """Download a model, verifying every file's size and SHA-256.

    A file appears under its final name only after its hash matched, so a
    stopped download never looks installed. Setting ``cancel`` stops the
    download at the next chunk boundary with :class:`LocalSpeechCancelled`
    and discards the partial file.
    """
    _check_cancel(cancel, spec)
    model = MODELS[spec]
    folder = model_dir(spec)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalSpeechError(
            f"cannot create speech model folder: {exc.strerror or exc}"
        ) from exc
    total = model_size(spec)
    done = 0
    client = http
    owns_client = False
    if client is None:
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - optional extra
            raise LocalSpeechError(
                "httpx is required to download speech models"
            ) from exc
        client = httpx.Client(
            follow_redirects=True, timeout=httpx.Timeout(30.0)
        )
        owns_client = True
    try:
        for name, (remote, size, sha) in model.files.items():
            target = folder / name

            def save(
                chunks: Iterable[bytes],
                target: Path = target,
                size: int = size,
                sha: str = sha,
                done: int = done,
            ) -> bool:
                digest, got = hashlib.sha256(), 0
                fd, temp_path = tempfile.mkstemp(
                    prefix=f"{target.name}.", suffix=".part", dir=folder
                )
                part = Path(temp_path)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        for chunk in chunks:
                            _check_cancel(cancel, spec)
                            got += len(chunk)
                            if got > size:
                                return False
                            handle.write(chunk)
                            digest.update(chunk)
                            progress(min(1.0, (done + got) / total))
                    if digest.hexdigest() != sha:
                        return False
                    part.replace(target)
                    return True
                finally:
                    part.unlink(missing_ok=True)

            try:
                ok = False
                if target.is_file() and target.stat().st_size == size:
                    def read(path: Path = target) -> Iterable[bytes]:
                        with path.open("rb") as handle:
                            while chunk := handle.read(CHUNK):
                                yield chunk

                    ok = save(read())
                if not ok:
                    with client.stream(
                        "GET",
                        f"https://huggingface.co/{model.repo}/resolve/"
                        f"{model.revision}/{remote}",
                    ) as response:
                        response.raise_for_status()
                        ok = save(response.iter_bytes(CHUNK))
            except LocalSpeechCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                raise LocalSpeechError(
                    f"download failed for {name} ({type(exc).__name__}): {exc}"
                ) from exc
            if not ok:
                raise LocalSpeechError(
                    f"downloaded file {name} did not match the expected hash"
                )
            done += size
    finally:
        if owns_client and client is not None:
            client.close()
    return folder


def ensure_installed(
    spec: str,
    progress: Callable[[float], None] = lambda _: None,
    *,
    cancel: threading.Event | None = None,
) -> Path:
    """Install ``spec`` unless it is already present.

    Only one model downloads at a time. A caller waiting for another
    model's download, or running its own, gives up as soon as ``cancel`` is
    set, so a superseded selection neither keeps downloading nor holds the
    install lock against the model that replaced it.
    """
    if spec not in MODELS:
        raise LocalSpeechError(f"unknown local speech model: {spec!r}")
    if installed(spec):
        return model_dir(spec)
    if not runtime_available():
        why = problem(spec)
        raise LocalSpeechError(why or "on-device speech runtime is not installed")
    if cancel is None:
        _install_lock.acquire()
    else:
        while not _install_lock.acquire(timeout=_LOCK_POLL_SECONDS):
            _check_cancel(cancel, spec)
    try:
        if not installed(spec):
            install(spec, progress, cancel=cancel)
    finally:
        _install_lock.release()
    return model_dir(spec)


def language_for_supported(supported: tuple[str, ...], preferred: str = "") -> str:
    """The preferred ISO language when the model lists it, else its first."""
    wanted = [preferred or "", os.environ.get("LANG", "")]
    for tag in wanted:
        code = tag.replace("_", "-").split("-")[0].lower()
        if code in supported:
            return code
    return supported[0]


class Model:
    def __init__(self, spec: str) -> None:
        import numpy as np
        import onnx_asr
        import onnxruntime as ort

        model = MODELS[spec]
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(THREADS, os.cpu_count() or 1)
        options.log_severity_level = 3
        self.np = np
        self.spec = spec
        self.languages = model.languages
        # Whisper detects the language itself; on short or mid-sentence clips
        # that detection often picks the wrong one (or returns nothing), so
        # an explicit session language must be honoured for it.
        self.accepts_language = model.kind == "whisper"
        self.options = {"language": language_for_supported(model.languages)} if model.languages else {}
        self.asr = onnx_asr.load_model(
            model.kind,
            str(model_dir(spec)),
            quantization=model.variant,
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def transcribe(self, pcm: bytes, rate: int, language_hint: str = "") -> str:
        np = self.np
        wave = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
        if rate != RATE and len(wave):
            at = np.arange(int(len(wave) * RATE / rate)) * rate / RATE
            wave = np.interp(at, np.arange(len(wave)), wave).astype(np.float32)
        if len(wave) < RATE // 10:
            return ""
        options = self.options
        if language_hint and (
            self.accepts_language or language_hint in self.languages
        ):
            options = {"language": language_hint}
        return str(self.asr.recognize(wave, sample_rate=RATE, **options)).strip()


_model: Model | None = None
_lock = threading.Lock()


def _run(spec: str, pcm: bytes | None, rate: int = RATE, language_hint: str = "") -> str:
    global _model
    with _lock:
        if _model is None or _model.spec != spec:
            if why := problem(spec):
                raise LocalSpeechError(why)
            _model = None
            _model = Model(spec)
        return _model.transcribe(pcm, rate, language_hint) if pcm is not None else ""


def preload(spec: str) -> None:
    """Load the model in the background so the first request does not wait."""
    if problem(spec) is None:
        threading.Thread(target=_run, args=(spec, None), name="speech-model", daemon=True).start()


class LocalTranscription:
    def __init__(self, spec: str, language_hint: str = "") -> None:
        self.name = spec
        self.language_hint = language_hint
        self.last_ms = 0.0

    async def warm(self) -> None:
        await asyncio.to_thread(_run, self.name, None)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        started = time.perf_counter()
        text = await asyncio.to_thread(
            _run, self.name, pcm, rate, self.language_hint
        )
        self.last_ms = (time.perf_counter() - started) * 1000
        return text


def remove(spec: str) -> None:
    if spec not in MODELS:
        raise LocalSpeechError(f"unknown local speech model: {spec!r}")
    folder = model_dir(spec)
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise LocalSpeechError(
            f"cannot remove speech model: {exc.strerror or exc}"
        ) from exc
