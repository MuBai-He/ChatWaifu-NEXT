"""Streaming keyword detection shared by the terminal and offline evaluation."""

from pathlib import Path

import numpy as np
import sherpa_onnx as sherpa
from audio import RATE, AdaptiveGain

WAKE = "你好宁宁"
HANG_UP = "结束聊天"
DEFAULT_MODEL_SUFFIX = "-epoch-12-avg-2-chunk-16-left-64.int8.onnx"


class KeywordDecoder:
    def __init__(self, config):
        directory = Path(config["model"])
        keywords = Path(config["keywords"])
        suffix = config.get("wake_model_suffix", DEFAULT_MODEL_SUFFIX)
        model = {
            part: str(directory / f"{part}{suffix}") for part in ("encoder", "decoder", "joiner")
        }
        tokens = directory / "tokens.txt"
        for path in (tokens, keywords, *map(Path, model.values())):
            if not path.is_file():
                raise FileNotFoundError(path)
        self.spotter = sherpa.KeywordSpotter(
            tokens=str(tokens),
            keywords_file=str(keywords),
            num_threads=1,
            sample_rate=RATE,
            max_active_paths=6,
            **model,
        )

    def reset(self):
        self.stream = self.spotter.create_stream()

    def decode(self, waveform):
        self.stream.accept_waveform(RATE, waveform)
        while self.spotter.is_ready(self.stream):
            self.spotter.decode_stream(self.stream)
            keyword = self.spotter.get_result(self.stream)
            if keyword:
                self.reset()
                return keyword
        return None


class WakeWords:
    def __init__(self, config):
        self.primary = KeywordDecoder(config)
        extra = config.get("standby_wake_model")
        self.standby_model = KeywordDecoder(extra) if extra is not None else None
        self.use_gain = config.get("wake_gain", True)
        self.denoiser = None
        denoise_model = config.get("wake_denoise_model")
        if denoise_model:
            if not Path(denoise_model).is_file():
                raise FileNotFoundError(denoise_model)
            denoiser_config = sherpa.OnlineSpeechDenoiserConfig(
                model=sherpa.OfflineSpeechDenoiserModelConfig(
                    gtcrn=sherpa.OfflineSpeechDenoiserGtcrnModelConfig(model=denoise_model)
                )
            )
            if not denoiser_config.validate():
                raise ValueError("Invalid GTCRN streaming denoiser configuration")
            self.denoiser = sherpa.OnlineSpeechDenoiser(denoiser_config)
            if self.denoiser.sample_rate != RATE:
                raise ValueError(f"The wake denoiser must use {RATE} Hz")
        self.reset()

    def reset(self):
        self.primary.reset()
        if self.standby_model is not None:
            self.standby_model.reset()
        self.gain = AdaptiveGain() if self.use_gain else None
        if self.denoiser is not None:
            self.denoiser.reset()

    def accept(self, pcm, *, standby):
        if standby and self.gain is not None:
            pcm = self.gain.process(pcm)
        waveform = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768
        if standby and self.denoiser is not None:
            waveform = self.denoiser.run(waveform, RATE).samples
            if len(waveform) == 0:
                return None
        keyword = self.primary.decode(waveform)
        if not standby or self.standby_model is None:
            return keyword
        if keyword == WAKE:
            self.standby_model.reset()
            return WAKE
        if self.standby_model.decode(waveform) == WAKE:
            self.primary.reset()
            return WAKE
        return keyword
