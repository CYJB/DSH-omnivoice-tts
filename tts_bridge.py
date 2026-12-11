#!/usr/bin/env python3
r"""OmniVoice TTS bridge — a standalone local text-to-speech HTTP service.

Roles:
  1. the engine behind the DSH plugin (spawned by the plugin), and
  2. a plain local TTS service for any other program
     (start it with `朗读.bat` / speak.py / this script directly).

Endpoints (loopback only):
  GET  /health                  -> status, effective config, reload counters
  GET  /voices                  -> available voice names (*.pt in voiceDir)
  GET  /normalize?text=...      -> traditional->simplified + 多音字 preview
  POST /normalize {text}        -> same, JSON in/out (used before segmentation)
  POST /synth      {text, voice?, speed?}   -> audio/wav
  POST /v1/audio/speech  {input, voice?, speed?, response_format?}
                                -> OpenAI-compatible TTS endpoint (wav)
  POST /warmup                  -> load the model ahead of the first request

Text handling before synthesis:
  * Markdown syntax is stripped (`**`, backticks, list bullets, headings,
    table pipes, link syntax) so the speaker does not read formatting noise.
  * Traditional Chinese is converted to simplified (`t2s.json`): the model's
    Chinese front-end is tuned on simplified characters and gets traditional
    ones wrong (發/髮, 乾/幹, 著).
  * 多音字 corrections come from `pronunciation.json`, a word -> inline pinyin
    table (e.g. 银行 -> 银HANG2: only the ambiguous character is annotated). Both tables live outside config.json and are
    hot-reloaded by mtime; see text_norm.py for the formats.
  * Fenced code blocks are dropped by default (`skipCodeBlocks`): commands and
    paths are noise when spoken.
  * Text longer than `maxChars` is cut at a sentence boundary, but only when
    that boundary keeps at least `clipAtSentenceRatio` of the budget;
    otherwise it is cut hard at `maxChars`. (Cutting at the last full stop
    inside the window used to throw away most of a list-heavy reply.)

Paths and tuning come from config.json beside this file (or --config).
`voices`, `voiceDir`, `numStep`, `speed`, `maxChars`, `minChars`,
`stripMarkdown`, `skipCodeBlocks`, `clipAtSentenceRatio`, `convertTraditional`,
`t2sFile`, `pronunciationFile`, `clipSuffix`, `clipSuffixMode`, `loudnessTarget`
and `loudnessPeakCeiling` are re-read whenever config.json changes; `model`,
`device`, `pythonExe`, `bridgeHost` and `bridgePort` need a restart (reported as
`restartRequired`).

Usage:
  <venv>\Scripts\python.exe tts_bridge.py [--config config.json] [--port 8712]
"""
from __future__ import annotations

import argparse
import io
import json
import os

import numpy as np
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))

try:  # the normalisation layer is optional: a missing file must not kill TTS
    from text_norm import TextNorm, language_for
except Exception:  # pragma: no cover - defensive
    TextNorm = None
    language_for = None

DEFAULTS = {
    "pythonExe": "",
    "projectDir": "",
    "bridgeHost": "127.0.0.1",
    "bridgePort": 8712,
    "model": "k2-fsa/OmniVoice",
    "device": "cuda:0",
    "numStep": 32,
    "speed": 1.0,
    "voiceDir": "voices",
    "voices": {},
    "maxChars": 600,
    "minChars": 2,
    "stripMarkdown": True,
    "skipCodeBlocks": True,
    "convertTraditional": True,
    "t2sFile": "t2s.json",
    "pronunciationFile": "pronunciation.json",
    "clipAtSentenceRatio": 0.6,
    "clipSuffix": "……后续内容省略。",
    "clipSuffixMode": "always",
    # 负值 = 目标 RMS(dBFS)；0 或正值 = 关闭归一化
    "loudnessTarget": 0,
    "loudnessPeakCeiling": -1.0,
}

# Re-read on every config change.
HOT_KEYS = (
    "voices", "voiceDir", "numStep", "speed", "maxChars", "minChars",
    "stripMarkdown", "skipCodeBlocks", "clipAtSentenceRatio", "clipSuffix",
    "clipSuffixMode", "loudnessTarget", "loudnessPeakCeiling",
    "convertTraditional", "t2sFile", "pronunciationFile",
)
# Need a restart: they decide how the model/process is set up.
COLD_KEYS = ("model", "device", "pythonExe", "bridgeHost", "bridgePort", "projectDir")

# ---------------------------------------------------------------- config


def resolve_path(value: str, base: str) -> str:
    if not value:
        return value
    return value if os.path.isabs(value) else os.path.normpath(os.path.join(base, value))


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in cfg.items() if not k.startswith("_")})
    base = os.path.dirname(os.path.abspath(path))
    merged["projectDir"] = resolve_path(merged.get("projectDir", ""), base)
    voice_dir = resolve_path(merged.get("voiceDir", "voices"), merged["projectDir"] or base)
    merged["voiceDir"] = voice_dir
    return merged


# ---------------------------------------------------------------- language

KANA = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
HANGUL = re.compile(r"[\uAC00-\uD7AF\u1100-\u11FF]")
HAN = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF]")


def guess_language(text: str) -> str:
    if KANA.search(text):
        return "ja"
    if HANGUL.search(text):
        return "ko"
    if HAN.search(text):
        return "zh"
    return "en"


def preferred_language(raw: str, prepared: str) -> str:
    """Voice language for the prepared text, with the raw text as a fallback.

    Inline pinyin replaces Han characters, so a segment that is a single
    annotated word ends up as pure pinyin (``银行`` -> ``YIN2HANG2``). Judging
    that alone would answer "en" and hand Chinese to the English voice; the raw
    text tells us it is still Chinese.
    """
    if language_for is not None:
        return language_for(raw, prepared)
    return guess_language(prepared)


# ---------------------------------------------------------------- text prep

# Control characters (other than tab/newline/carriage return) never appear in
# real prose; a file read as text with errors="replace" (a .epub, a .mobi, a
# wav) is full of them plus U+FFFD. Speaking that costs a full model run and
# produces 30 s of noise, so callers get a 400 instead.
RE_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def looks_binary_text(text: str) -> bool:
    if not text:
        return False
    if RE_CONTROL.search(text):
        return True
    return text.count("\ufffd") > max(8, len(text) // 10)


RE_FENCE = re.compile(r"```[^\n]*\n.*?```|```.*?```", re.S)
RE_INLINE_CODE = re.compile(r"`([^`\n]*)`")
RE_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
RE_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
RE_AUTOLINK = re.compile(r"<((?:https?|mailto):[^>\s]+)>")
RE_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]{0,80}>")
RE_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.M)
RE_BULLET = re.compile(r"^[ \t]*(?:[-*+]|\d{1,3}[.)])[ \t]+", re.M)
RE_BLOCKQUOTE = re.compile(r"^[ \t]*>[ \t]?", re.M)
RE_TABLE_SEP = re.compile(r"^[ \t]*\|?[ \t:|-]{3,}\|[ \t:|-]*$", re.M)
RE_RULE = re.compile(r"^[ \t]*([-*_])[ \t]*(?:\1[ \t]*){2,}$", re.M)
RE_EMPHASIS = re.compile(r"[*_~]{1,3}")
RE_HTML_ENT = re.compile(r"&(nbsp|amp|lt|gt|quot|#39);")


def strip_markdown(text: str, skip_code: bool = True) -> str:
    """Turn assistant Markdown into something worth reading aloud."""
    if not text:
        return ""
    out = text

    if skip_code:
        # Fenced blocks are commands, paths and tables of symbols: drop them.
        out = RE_FENCE.sub("\n", out)
    else:
        out = RE_FENCE.sub(lambda m: re.sub(r"^```[^\n]*\n?|\n?```$", "", m.group(0)), out)

    out = RE_IMAGE.sub("", out)
    out = RE_LINK.sub(r"\1", out)
    out = RE_AUTOLINK.sub(r"\1", out)
    out = RE_HTML_TAG.sub("", out)
    out = RE_TABLE_SEP.sub("", out)
    out = RE_RULE.sub("", out)
    out = RE_HEADING.sub("", out)
    out = RE_BULLET.sub("", out)
    out = RE_BLOCKQUOTE.sub("", out)
    out = RE_INLINE_CODE.sub(r"\1", out)
    out = out.replace("|", " ")
    out = RE_EMPHASIS.sub("", out)
    out = RE_HTML_ENT.sub(lambda m: {"nbsp": " ", "amp": "&", "lt": "<", "gt": ">",
                                     "quot": '"', "#39": "'"}.get(m.group(1), ""), out)

    # Collapse the whitespace the removals left behind, keep paragraph breaks.
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = "\n".join(line.strip() for line in out.splitlines())
    return out.strip()


RE_ASCII_SENT_END = re.compile(r"[.!?](?=\s|$)")


def clip_text(text: str, max_chars: int, ratio: float, suffix: str = "",
              always: bool = False) -> str:
    """Cut to `max_chars`, preferring a sentence boundary near the end.

    A boundary is only honoured when it keeps at least `ratio` of the budget;
    otherwise a markdown-light reply full of list items would collapse to its
    first sentence.
    """
    if not max_chars or len(text) <= max_chars:
        return text
    cut = text[:max_chars]

    best = 0
    for sep in ("\u3002", "\uff01", "\uff1f", "\n"):  # 。！？ and newline
        idx = cut.rfind(sep)
        if idx >= 0:
            best = max(best, idx + 1)
    # ASCII sentence end only when followed by whitespace, so decimals and
    # file names are not treated as sentence breaks.
    for m in RE_ASCII_SENT_END.finditer(cut):
        best = max(best, m.end())

    if best and best >= int(max_chars * float(ratio)):
        body = cut[:best].rstrip()
        return body + suffix if (always and suffix) else body
    # Hard cut: the listener must know the answer continues.
    body = cut.rstrip()
    return body + suffix if suffix else body


# ---------------------------------------------------------------- engine


class TTS:
    """Owns the OmniVoice model; serialises GPU access with a lock."""

    def __init__(self, cfg: dict, config_path: str) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self.model = None
        self.lock = threading.Lock()
        self.cfg_lock = threading.Lock()
        self.prompts: dict = {}
        self.load_error = None
        self.load_seconds = None
        self.reload_count = 0
        self.restart_required = []
        self.config_stamp = self._stamp()
        # Text normalisation (traditional -> simplified + pronunciation table);
        # the tables themselves are hot-reloaded inside TextNorm.
        self.norm = TextNorm(os.path.dirname(os.path.abspath(config_path))) if TextNorm else None
        if self.norm is not None:
            self.norm.configure(self.cfg)

    # -- config hot reload ------------------------------------------------
    def _stamp(self):
        try:
            st = os.stat(self.config_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _maybe_reload(self) -> None:
        stamp = self._stamp()
        if stamp is None or stamp == self.config_stamp:
            return
        with self.cfg_lock:
            if stamp == self.config_stamp:  # another thread already did it
                return
            self.config_stamp = stamp
            try:
                fresh = load_config(self.config_path)
            except Exception as exc:  # keep running on a broken edit
                self.load_error = "config reload failed: %s" % exc
                return
            for key in HOT_KEYS:
                if key in fresh:
                    self.cfg[key] = fresh[key]
            if self.norm is not None:
                self.norm.configure(self.cfg)
            self.restart_required = [k for k in COLD_KEYS if self.cfg.get(k) != fresh.get(k)]
            self.reload_count += 1
            sys.stderr.write(
                "[bridge] config reloaded (#%d)%s\n"
                % (
                    self.reload_count,
                    "" if not self.restart_required
                    else "  restart needed for: " + ", ".join(self.restart_required),
                )
            )

    # -- text pipeline ----------------------------------------------------
    def normalize_only(self, raw: str) -> dict:
        """Traditional -> simplified and 多音字 corrections, without clipping."""
        self._maybe_reload()  # /normalize is often the first call after a config edit
        if self.norm is None:
            return {"ok": True, "text": raw or "", "changed": False, "converted": 0,
                    "phrases": 0, "pron": [], "language": ""}
        info = self.norm.normalize(raw or "")
        info["ok"] = True
        info["language"] = (
            preferred_language(raw or "", info["text"]) if info["text"].strip() else ""
        )
        return info

    def prepare(self, raw: str) -> str:
        """Markdown-strip, normalise (t2s + pronunciation), then clip."""
        source = raw or ""
        text = source.strip()
        if self.cfg.get("stripMarkdown", True):
            text = strip_markdown(text, skip_code=bool(self.cfg.get("skipCodeBlocks", True)))
        if self.norm is not None:
            text = self.norm.normalize(text)["text"]
        return clip_text(
            text,
            int(self.cfg.get("maxChars") or 0),
            float(self.cfg.get("clipAtSentenceRatio", 0.6)),
            suffix=self._clip_suffix(preferred_language(source, text)),
            always=str(self.cfg.get("clipSuffixMode", "hard")).lower() == "always",
        )

    def _clip_suffix(self, lang: str) -> str:
        """Spoken tail for a hard cut; accepts a string or a per-language map."""
        raw = self.cfg.get("clipSuffix")
        if not raw:
            return ""
        if isinstance(raw, str):
            return raw
        if isinstance(raw, dict):
            return raw.get(lang) or raw.get("default") or ""
        return ""

    # -- voices -----------------------------------------------------------
    def voice_names(self):
        try:
            names = sorted(
                os.path.splitext(f)[0]
                for f in os.listdir(self.cfg["voiceDir"])
                if f.lower().endswith(".pt")
            )
        except OSError:
            names = []
        return names

    def _voice_path(self, name: str):
        if not name:
            return None
        if os.path.isabs(name) and os.path.isfile(name):
            return name
        candidate = os.path.join(self.cfg["voiceDir"], name + ".pt")
        return candidate if os.path.isfile(candidate) else None

    def _pick_voice(self, lang: str, override: str | None = None) -> str:
        if override and self._voice_path(override):
            return override
        voices = self.cfg.get("voices") or {}
        return voices.get(lang) or voices.get("default") or ""

    # -- model ------------------------------------------------------------
    def ensure_model(self):
        if self.model is not None:
            return self.model
        import torch  # imported lazily so /health answers before torch is ready
        from omnivoice import OmniVoice

        t0 = time.time()
        self.model = OmniVoice.from_pretrained(
            self.cfg["model"],
            device_map=self.cfg["device"],
            dtype=torch.float16,
        )
        self.load_seconds = time.time() - t0
        return self.model

    def _prompt(self, lang: str, override: str | None = None):
        from omnivoice import VoiceClonePrompt

        name = self._pick_voice(lang, override)
        path = self._voice_path(name)
        if path is None:
            return None, None
        # Key the cache on the file's mtime too: build_voices.py overwrites
        # .pt in place, and a stale in-memory prompt would keep cloning the
        # old audio for the rest of the process lifetime.
        try:
            stamp = os.stat(path).st_mtime_ns
        except OSError:
            stamp = 0
        cached = self.prompts.get(path)
        if cached is None or cached[0] != stamp:
            self.prompts[path] = (stamp, VoiceClonePrompt.load(path))
        return self.prompts[path][1], name

    def synth(self, text: str, voice: str | None = None, speed: float | None = None,
              language: str | None = None):
        """Return (wav_bytes, language, voice_name, audio_seconds)."""
        import soundfile as sf

        self._maybe_reload()
        text = (text or "").strip()
        if len(text) < int(self.cfg.get("minChars", 2)):
            raise ValueError("text too short")

        lang = language or guess_language(text)
        with self.lock:
            model = self.ensure_model()
            prompt, voice_name = self._prompt(lang, voice)
            kwargs = dict(
                text=text,
                language=lang,
                num_step=int(self.cfg.get("numStep", 32)),
                speed=float(speed if speed is not None else self.cfg.get("speed", 1.0)),
            )
            if prompt is not None:
                kwargs["voice_clone_prompt"] = prompt
            audio = model.generate(**kwargs)

        wav = np.asarray(audio[0], dtype=np.float32)
        wav, gain_db = self._apply_loudness(wav)
        buf = io.BytesIO()
        sf.write(buf, wav, 24000, format="WAV", subtype="PCM_16")
        return buf.getvalue(), lang, voice_name or "", len(wav) / 24000, gain_db

    def _apply_loudness(self, wav):
        """Normalise RMS to `loudnessTarget` dBFS, peaking under the ceiling.

        Returns the scaled samples and the applied gain in dB (0 when off).
        """
        target = float(self.cfg.get("loudnessTarget") or 0)
        if target >= 0 or wav.size == 0:
            return wav, 0.0

        rms = float(np.sqrt(np.mean(np.square(wav))))
        if rms < 1e-6:
            return wav, 0.0

        gain = (10.0 ** (target / 20.0)) / rms
        ceiling = float(self.cfg.get("loudnessPeakCeiling", -1.0))
        if ceiling < 0:
            peak = float(np.abs(wav).max())
            if peak > 0:
                gain = min(gain, (10.0 ** (ceiling / 20.0)) / peak)
        return (wav * gain).astype(np.float32), 20.0 * np.log10(gain)

    def health(self) -> dict:
        self._maybe_reload()
        voices = self.cfg.get("voices") or {}
        resolved = {lang: self._voice_path(name) is not None for lang, name in voices.items()}
        payload = {
            "ok": True,
            "model": self.cfg["model"],
            "device": self.cfg["device"],
            "modelLoaded": self.model is not None,
            "loadSeconds": self.load_seconds,
            "loadError": self.load_error,
            "voices": voices,
            "voicesResolved": resolved,
            "voiceDir": self.cfg["voiceDir"],
            "maxChars": self.cfg.get("maxChars"),
            "numStep": self.cfg.get("numStep"),
            "speed": self.cfg.get("speed"),
            "stripMarkdown": self.cfg.get("stripMarkdown"),
            "skipCodeBlocks": self.cfg.get("skipCodeBlocks"),
            "clipAtSentenceRatio": self.cfg.get("clipAtSentenceRatio"),
            "clipSuffix": self.cfg.get("clipSuffix"),
            "clipSuffixMode": self.cfg.get("clipSuffixMode"),
            "loudnessTarget": self.cfg.get("loudnessTarget"),
            "loudnessPeakCeiling": self.cfg.get("loudnessPeakCeiling"),
            "configReloads": self.reload_count,
            "restartRequired": self.restart_required,
        }
        if self.norm is not None:
            payload.update(self.norm.report())
        else:
            payload["textNorm"] = "unavailable (text_norm.py missing)"
        return payload


# ---------------------------------------------------------------- http


def make_handler(tts: TTS):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep the console quiet
            sys.stderr.write("[bridge] " + (fmt % args) + "\n")

        def _json(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def _send_wav(self, data, lang, voice, dur, elapsed, chars, gain_db=0.0):
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-TTS-Language", lang)
            # Header values are latin-1; voice names can be Chinese, so percent-encode.
            self.send_header("X-TTS-Voice", quote(voice, safe=""))
            self.send_header("X-TTS-Duration", "%.2f" % dur)
            self.send_header("X-TTS-Elapsed", "%.2f" % elapsed)
            # Characters actually synthesized (after markdown strip + clip).
            self.send_header("X-TTS-Chars", str(chars))
            self.send_header("X-TTS-Gain", "%.1f" % gain_db)
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self):  # CORS preflight, in case a browser calls directly
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "content-type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/health"):
                try:
                    self._json(200, tts.health())
                except Exception as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
            elif self.path.startswith("/normalize"):
                # GET /normalize?text=... : no GPU, handy for checking the tables.
                query = parse_qs(urlparse(self.path).query)
                text = (query.get("text") or [""])[0]
                if self._reject_binary(text):
                    return
                try:
                    self._json(200, tts.normalize_only(text))
                except Exception as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
            elif self.path.startswith("/voices"):
                tts._maybe_reload()
                self._json(200, {
                    "voiceDir": tts.cfg["voiceDir"],
                    "voices": tts.voice_names(),
                    "byLanguage": tts.cfg.get("voices"),
                })
            else:
                self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            path = self.path.split("?")[0]

            if path.startswith("/shutdown"):
                # Let another GPU tool (e.g. audio-lrc) take the whole card: the
                # plugin re-spawns the bridge (≈7 s + model load) on the next
                # synth, so this is safe to call at any time.
                self._json(200, {"ok": True, "message": "bridge exiting"})
                threading.Timer(0.3, lambda: os._exit(0)).start()
                return

            if path.startswith("/normalize"):
                # Text-level only (no GPU): the whole answer is normalised here
                # before the host splits it, so a word is never cut in half by a
                # segment boundary and left unmatched.
                try:
                    payload = self._read_json()
                except Exception as exc:
                    self._json(400, {"ok": False, "error": "bad json: %s" % exc})
                    return
                try:
                    raw = payload.get("text") or payload.get("input") or ""
                    if self._reject_binary(raw):
                        return
                    self._json(200, tts.normalize_only(raw))
                except Exception as exc:
                    self._json(500, {"ok": False, "error": str(exc)})
                return

            if path.startswith("/warmup"):
                try:
                    tts._maybe_reload()
                    with tts.lock:
                        tts.ensure_model()
                    self._json(200, {"ok": True, "loadSeconds": tts.load_seconds})
                except Exception as exc:
                    tts.load_error = str(exc)
                    self._json(500, {"ok": False, "error": str(exc),
                                     "trace": traceback.format_exc()[-1500:]})
                return

            if path.startswith("/synth"):
                self._handle_synth()
                return

            if path.startswith("/v1/audio/speech"):
                self._handle_openai_speech()
                return

            self._json(404, {"ok": False, "error": "not found"})

        # -- request handlers ---------------------------------------------
        def _reject_binary(self, text: str) -> bool:
            """400 instead of speaking binary garbage. Returns True when rejected."""
            if not looks_binary_text(text):
                return False
            self._json(400, {
                "ok": False,
                "error": "text looks binary (control characters / U+FFFD); "
                         "reading a .epub or another binary as text is the usual cause",
            })
            return True

        def _handle_synth(self):
            try:
                payload = self._read_json()
            except Exception as exc:
                self._json(400, {"ok": False, "error": "bad json: %s" % exc})
                return

            raw = payload.get("text") or ""
            if self._reject_binary(raw):
                return
            text = tts.prepare(raw)
            speed = payload.get("speed")
            t0 = time.time()
            try:
                data, lang, voice, dur, gain_db = tts.synth(
                    text,
                    voice=payload.get("voice"),
                    speed=float(speed) if speed not in (None, "") else None,
                    language=preferred_language(raw, text),
                )
            except Exception as exc:
                tts.load_error = str(exc)
                self._json(500, {"ok": False, "error": str(exc),
                                 "trace": traceback.format_exc()[-1500:]})
                return
            self._send_wav(data, lang, voice, dur, time.time() - t0, len(text), gain_db)

        def _handle_openai_speech(self):
            """OpenAI-compatible /v1/audio/speech.

            `voice` is treated as a .pt file name from voiceDir; an unknown
            name (alloy/echo/...) falls back to the per-language mapping.
            """
            try:
                payload = self._read_json()
            except Exception as exc:
                self._json(400, {"error": {"message": "bad json: %s" % exc}})
                return

            fmt = (payload.get("response_format") or "wav").lower()
            if fmt not in ("wav", "pcm"):
                self._json(
                    400,
                    {"error": {
                        "message": "response_format '%s' is not supported without ffmpeg; "
                                   "use 'wav'." % fmt,
                        "type": "invalid_request_error",
                    }},
                )
                return

            raw_voice = payload.get("voice")
            voice = raw_voice if raw_voice and tts._voice_path(raw_voice) else None
            speed = payload.get("speed")
            raw = payload.get("input") or payload.get("text") or ""
            if self._reject_binary(raw):
                return
            text = tts.prepare(raw)

            t0 = time.time()
            try:
                data, lang, used, dur, gain_db = tts.synth(
                    text,
                    voice=voice,
                    speed=float(speed) if speed not in (None, "") else None,
                    language=preferred_language(raw, text),
                )
            except Exception as exc:
                tts.load_error = str(exc)
                self._json(500, {"error": {"message": str(exc), "type": "server_error"}})
                return
            self._send_wav(data, lang, used, dur, time.time() - t0, len(text), gain_db)

    return Handler


def _detach_console():
    """Drop the console window, keeping logs on the inherited handles."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass
    try:
        sys.stdout = os.fdopen(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
        sys.stderr = os.fdopen(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
    except Exception:
        pass


def main(argv):
    ap = argparse.ArgumentParser(description="OmniVoice TTS bridge (standalone service)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--detach", action="store_true",
                    help="detach from the console (background service mode)")
    args = ap.parse_args(argv[1:])

    if args.detach:
        _detach_console()

    config_path = os.path.abspath(args.config)
    cfg = load_config(config_path)
    port = args.port or int(cfg.get("bridgePort") or 8712)
    host = cfg.get("bridgeHost") or "127.0.0.1"

    tts = TTS(cfg, config_path)
    server = ThreadingHTTPServer((host, port), make_handler(tts))
    print(
        "[bridge] listening on http://%s:%d  model=%s  device=%s  voiceDir=%s"
        % (host, port, cfg["model"], cfg["device"], cfg["voiceDir"]),
        flush=True,
    )
    print("[bridge] POST /synth {\"text\": \"...\"}  |  POST /v1/audio/speech {\"input\": \"...\"}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
