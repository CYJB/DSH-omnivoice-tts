#!/usr/bin/env python3
r"""OmniVoice 本地朗读工具 —— 把任意文本（或一个 txt 文件）合成为语音。

用法：
  python speak.py "要朗读的文本"                      # 生成到临时目录并播放
  python speak.py book.txt                            # 直接给 txt 路径（自动分段读完）
  python speak.py "..." -o out.wav                    # 只生成文件
  python speak.py book.txt -o out.wav                 # 整篇合成到一个 wav
  python speak.py "..." --voice <音色名> --speed 1.2
  python speak.py --list                              # 列出可用音色

长文本会自动按句子边界切成若干段：播放模式边播边合成（最多预取 2 段），
写文件模式则把所有段拼成一个 wav。仅用标准库；TTS 引擎由 config.json 指定。

桥没起来时会自动拉起（后台常驻）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
BRIDGE = os.path.join(HERE, "tts_bridge.py")

# 每段目标字数：小于 config 的 maxChars，避免被桥二次截断
CHUNK_CHARS = 400
SENT_BREAKS = "。！？!?…；;\n"


def load_config() -> dict:
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def base_url(cfg: dict, port) -> str:
    host = cfg.get("bridgeHost") or "127.0.0.1"
    p = port or int(cfg.get("bridgePort") or 8712)
    return "http://%s:%d" % (host, p)


def health(url: str, timeout: float = 1.5):
    try:
        with urllib.request.urlopen(url + "/health", timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def start_bridge(cfg: dict, url: str, wait: float = 180.0) -> bool:
    python_exe = cfg.get("pythonExe") or sys.executable
    if not os.path.isfile(python_exe):
        print("[!] config.json 里的 pythonExe 不存在: %s" % python_exe, file=sys.stderr)
        return False

    # pythonw.exe 是 GUI 子系统解释器，永不创建控制台窗口
    launch_exe = python_exe
    if os.name == "nt":
        candidate = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
        if os.path.isfile(candidate):
            launch_exe = candidate

    print("[*] 启动语音服务 ...", file=sys.stderr)
    kwargs = {}
    if os.name == "nt":
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        kwargs["creationflags"] = 0x08000000 | 0x00000200
    log_path = os.path.join(HERE, "bridge.log")
    log = open(log_path, "ab", buffering=0)
    subprocess.Popen(
        [launch_exe, BRIDGE, "--config", CONFIG, "--detach"],
        cwd=HERE,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        close_fds=True,
        **kwargs,
    )
    log.close()
    deadline = time.time() + wait
    while time.time() < deadline:
        if health(url, timeout=1.0) is not None:
            return True
        time.sleep(0.5)
    return False


def play(path: str) -> None:
    if os.name == "nt":
        import winsound

        winsound.PlaySound(path, winsound.SND_FILENAME)
    else:
        for cmd in (["afplay", path], ["aplay", "-q", path], ["ffplay", "-nodisp", "-autoexit", path]):
            try:
                subprocess.run(cmd, check=True)
                return
            except Exception:
                continue
        print("[!] 没有可用的播放器，音频已保存到: %s" % path, file=sys.stderr)


def split_text(text: str, limit: int = CHUNK_CHARS):
    """按句子边界把长文本切成 <= limit 的段；短文本返回单段。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks, pos = [], 0
    while pos < len(text):
        remaining = len(text) - pos
        if remaining <= limit:
            tail = text[pos:].strip()
            if tail:
                chunks.append(tail)
            break
        window = text[pos:pos + limit]
        cut = 0
        for brk in SENT_BREAKS:
            at = window.rfind(brk)
            if at >= 0:
                cut = max(cut, at + 1)
        if cut < limit // 2:  # 断点太靠前就硬切，避免碎段
            cut = limit
        piece = window[:cut].strip()
        if piece:
            chunks.append(piece)
        pos += cut
    return chunks


def concat_wavs(parts):
    """把多段同参数 wav 字节拼成一个（纯标准库）。"""
    out = io.BytesIO()
    writer = None
    try:
        for data in parts:
            with wave.open(io.BytesIO(data), "rb") as r:
                if writer is None:
                    writer = wave.open(out, "wb")
                    writer.setnchannels(r.getnchannels())
                    writer.setsampwidth(r.getsampwidth())
                    writer.setframerate(r.getframerate())
                writer.writeframes(r.readframes(r.getnframes()))
    finally:
        if writer is not None:
            writer.close()
    return out.getvalue()


def synth(url: str, text: str, voice, speed):
    payload = {"text": text}
    if voice:
        payload["voice"] = voice
    if speed is not None:
        payload["speed"] = speed
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url + "/synth", data=body, headers={"content-type": "application/json; charset=utf-8"}
    )
    with urllib.request.urlopen(req, timeout=600) as r:
        return (
            r.read(),
            r.headers.get("X-TTS-Language"),
            r.headers.get("X-TTS-Duration"),
            r.headers.get("X-TTS-Voice") or "",
        )


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="OmniVoice 本地朗读工具")
    ap.add_argument("text", nargs="*", help="要朗读的文本，或一个 txt 文件路径")
    ap.add_argument("-f", "--file", help="从文本文件读取（等价于直接把路径当参数）")
    ap.add_argument("-o", "--output", help="输出 wav 路径（默认临时文件）")
    ap.add_argument("--play", action="store_true", help="生成后立即播放")
    ap.add_argument("--voice", help="音色名（voices 目录下的 .pt 主名）")
    ap.add_argument("--speed", type=float, help="语速，>1 更快")
    ap.add_argument("--chunk", type=int, default=CHUNK_CHARS, help="分段字数（默认 %(default)s）")
    ap.add_argument("--port", type=int, help="桥的端口（默认取 config.json）")
    ap.add_argument("--no-autostart", action="store_true", help="桥没起时不自动拉起")
    ap.add_argument("--list", action="store_true", help="列出可用音色")
    args = ap.parse_args(argv[1:])

    cfg = load_config()
    url = base_url(cfg, args.port)

    if args.list:
        h = health(url)
        if h is None:
            if args.no_autostart or not start_bridge(cfg, url):
                print("[!] 语音服务没起来", file=sys.stderr)
                return 1
            h = health(url)
        names = sorted(
            os.path.splitext(f)[0] for f in os.listdir(h["voiceDir"]) if f.lower().endswith(".pt")
        ) if os.path.isdir(h["voiceDir"]) else []
        print("音色目录:", h["voiceDir"])
        print("按语种映射:", json.dumps(h["voices"], ensure_ascii=False))
        print("可用音色:")
        for n in names:
            print("  -", n)
        return 0

    # 文本来源：-f 指定，或位置参数本身就是一个存在的文件
    src_file = args.file
    if not src_file and len(args.text) == 1 and os.path.isfile(args.text[0]):
        src_file = args.text[0]

    if src_file:
        if not os.path.isfile(src_file):
            print("[!] 文件不存在: %s" % src_file, file=sys.stderr)
            return 1
        with open(src_file, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    else:
        text = " ".join(args.text)
    text = text.strip()
    if not text:
        ap.print_help()
        return 1

    h = health(url)
    if h is None:
        if args.no_autostart:
            print("[!] 语音服务没起来，且指定了 --no-autostart", file=sys.stderr)
            return 1
        if not start_bridge(cfg, url):
            print("[!] 语音服务启动失败", file=sys.stderr)
            return 1

    chunks = split_text(text, max(20, args.chunk))
    if len(chunks) > 1:
        print(
            "[*] 文本 %d 字，分 %d 段%s" % (len(text), len(chunks), "（边播边合成）" if not args.output else "（合成后拼接）"),
            file=sys.stderr,
        )

    from urllib.parse import unquote

    # ---- 模式一：写文件（所有段拼接成一个 wav）
    if args.output:
        parts, last = [], ("", "", "")
        t0 = time.time()
        for i, ch in enumerate(chunks, 1):
            data, lang, dur, voice = synth(url, ch, args.voice, args.speed)
            parts.append(data)
            last = (lang, dur, voice)
            if len(chunks) > 1:
                print("  [%d/%d] %s" % (i, len(chunks), ch[:24].replace("\n", " ")), file=sys.stderr)
        wav = concat_wavs(parts)
        out = os.path.abspath(args.output)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "wb") as f:
            f.write(wav)
        print(
            "语种=%s 音色=%s 段数=%d 耗时=%.2fs -> %s"
            % (last[0], unquote(last[2]), len(chunks), time.time() - t0, out)
        )
        if args.play:
            play(out)
        return 0

    # ---- 模式二：播放（预取 2 段，边播边合成）
    tmpdir = tempfile.mkdtemp(prefix="omnivoice-")
    q: queue.Queue = queue.Queue(maxsize=2)
    failed = {"n": 0}

    def producer():
        for idx, ch in enumerate(chunks):
            try:
                q.put((idx, synth(url, ch, args.voice, args.speed)[0]))
            except Exception as exc:  # noqa: BLE001
                failed["n"] += 1
                print("[!] 第 %d 段合成失败: %s" % (idx + 1, exc), file=sys.stderr)
                q.put((idx, None))

    worker = threading.Thread(target=producer, daemon=True)
    worker.start()

    played = 0
    while played < len(chunks):
        idx, data = q.get()
        played += 1
        if data is None:
            continue
        path = os.path.join(tmpdir, "seg-%03d.wav" % idx)
        with open(path, "wb") as f:
            f.write(data)
        if len(chunks) > 1:
            print("[%d/%d] 播放中 ..." % (played, len(chunks)), file=sys.stderr)
        play(path)
        try:
            os.remove(path)
        except OSError:
            pass

    print("完成：%d 段%s" % (played, "" if not failed["n"] else "，失败 %d 段" % failed["n"]))
    return 0 if not failed["n"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
