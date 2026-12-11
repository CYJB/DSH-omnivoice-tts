#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 Whisper 反向识别验证"念出来的到底是什么"（CPU 即可，不占显存）。

用法：
  python asr_check.py "他去年在银行存了一大笔钱，这批货物打了折。"   # 先合成再识别
  python asr_check.py a.wav b.wav                                  # 只识别现成的 wav

为什么要它：多音字表改完以后，肉眼看 `/normalize` 的输出只能确认"注了什么音"，
不能确认"模型真的按那个音念了"。这里把合成结果丢给 whisper 转录一遍，
把原文和转录并排打出来——`银HANG2` 应该转回「银行」，转成「引航／银航」就是注音没生效。

依赖：whisper-large-v3-turbo 在 HF 缓存里（默认指向 OmniVoice 的 `.cache/huggingface`），
transformers + torch + soundfile 都是 OmniVoice 虚拟环境里现成的。CPU 推理，
一段短句十几秒；桥没起时合成会报错退出，只能识别现成 wav。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HF = os.path.join(os.path.dirname(HERE), "OmniVoice", ".cache", "huggingface")
MODEL = "openai/whisper-large-v3-turbo"


def bridge(text: str, timeout: int = 600) -> bytes:
    """Synthesize through the bridge; raises on any HTTP trouble."""
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:8712/synth",
        data=body,
        headers={"content-type": "application/json; charset=utf-8"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def load_asr():
    if os.path.isdir(DEFAULT_HF):
        os.environ.setdefault("HF_HOME", DEFAULT_HF)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    import torch
    from transformers import pipeline

    return pipeline(
        "automatic-speech-recognition",
        model=MODEL,
        device=-1,
        dtype=torch.float32,
    )


def transcribe(asr, path: str) -> str:
    import soundfile as sf

    audio, rate = sf.read(path, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    out = asr(
        {"array": audio, "sampling_rate": rate},
        generate_kwargs={"language": "zh", "task": "transcribe"},
    )
    return (out or {}).get("text", "").strip()


def plain(text: str) -> str:
    """忽略标点/空白的比较口径：同音字差异仍是"不一致"，但标点不该算。"""
    return "".join(ch for ch in text if ch.isalnum())


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="Whisper ASR check for OmniVoice pronunciation")
    ap.add_argument("items", nargs="+", help="文本（不是文件路径时按文本合成）或 .wav 路径")
    ap.add_argument("--keep", action="store_true", help="保留中间 wav 并打印路径")
    args = ap.parse_args(argv[1:])

    asr = load_asr()
    for index, item in enumerate(args.items):
        if os.path.isfile(item):
            path, source = item, ""
        else:
            source = item
            try:
                data = bridge(item)
            except Exception as exc:  # noqa: BLE001 - report and stop
                print("[!] 合成失败（桥没起？）: %s" % exc, file=sys.stderr)
                return 1
            # 写在工作目录里（`_*.wav` 已被 .gitignore 忽略）：系统临时目录可能不可写。
            path = os.path.join(HERE, "_asr_%d.wav" % index)
            with open(path, "wb") as f:
                f.write(data)

        heard = transcribe(asr, path)
        print("原文: %s" % (source or item))
        print("听到: %s" % heard)
        if source and plain(heard) != plain(source):
            print("      ^ 与原文不完全一致：同音字差异正常；读音整个不对说明注音没生效")
        if args.keep:
            print("      wav: %s" % path)
        print()
        if source and not args.keep:
            try:
                os.remove(path)
            except OSError:
                pass  # 删不掉也无所谓，文件名已被 .gitignore 忽略
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
