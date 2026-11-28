#!/usr/bin/env python3
r"""OmniVoice 本地朗读工具 —— 把任意文本合成为语音。

两种用法：
  python speak.py "要朗读的文本"                      # 生成到临时目录并播放
  python speak.py "要朗读的文本" -o out.wav           # 只生成文件
  python speak.py "..." --voice 中文参考-自动合成      # 指定音色
  python speak.py --list                             # 列出可用音色

桥没起来时会自动拉起（后台常驻，之后的调用就不用再等模型加载了）。
所有路径/端口来自 config.json，与 DSH 插件共用同一份配置。

依赖：只用标准库 + 桥那边的 venv（本脚本用哪个 python 跑都行，
      但自动拉起桥时需要 config.json 里的 pythonExe 是对的）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
BRIDGE = os.path.join(HERE, "tts_bridge.py")


def load_config() -> dict:
    try:
        with open(CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def base_url(cfg: dict, port: int | None) -> str:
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

    # pythonw.exe 是 GUI 子系统解释器，永不创建控制台窗口；用 python.exe 时
    # venv 的启动器进程会一直持有控制台，后台驻留就会留下一个空窗口。
    launch_exe = python_exe
    if os.name == "nt":
        candidate = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
        if os.path.isfile(candidate):
            launch_exe = candidate
    print("[*] 启动语音服务 ...", file=sys.stderr)
    kwargs = {}
    if os.name == "nt":
        # CREATE_NO_WINDOW: 不弹控制台窗口；CREATE_NEW_PROCESS_GROUP: 脱离父进程的信号组，
        # 关掉本命令后桥继续存活。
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


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="OmniVoice 本地朗读工具")
    ap.add_argument("text", nargs="*", help="要朗读的文本")
    ap.add_argument("-f", "--file", help="从文本文件读取内容")
    ap.add_argument("-o", "--output", help="输出 wav 路径（默认临时文件）")
    ap.add_argument("--play", action="store_true", help="生成后立即播放")
    ap.add_argument("--voice", help="音色名（voices 目录下的 .pt 主名）")
    ap.add_argument("--speed", type=float, help="语速，>1 更快")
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
            os.path.splitext(f)[0]
            for f in os.listdir(h["voiceDir"])
            if f.lower().endswith(".pt")
        ) if os.path.isdir(h["voiceDir"]) else []
        print("音色目录:", h["voiceDir"])
        print("按语种映射:", json.dumps(h["voices"], ensure_ascii=False))
        print("可用音色:")
        for n in names:
            print("  -", n)
        return 0

    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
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

    payload = {"text": text}
    if args.voice:
        payload["voice"] = args.voice
    if args.speed is not None:
        payload["speed"] = args.speed
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        url + "/synth", data=body, headers={"content-type": "application/json; charset=utf-8"}
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            data = r.read()
            dur = r.headers.get("X-TTS-Duration")
            lang = r.headers.get("X-TTS-Language")
            voice = r.headers.get("X-TTS-Voice") or ""
    except urllib.error.HTTPError as e:
        print("[!] 合成失败 (%s): %s" % (e.code, e.read().decode("utf-8", "replace")[:400]), file=sys.stderr)
        return 1
    elapsed = time.time() - t0
    from urllib.parse import unquote

    out = args.output
    if not out:
        out = os.path.join(tempfile.gettempdir(), "omnivoice-%d.wav" % int(time.time() * 1000))
    out = os.path.abspath(out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "wb") as f:
        f.write(data)

    print(
        "语种=%s 音色=%s 音频=%ss 耗时=%.2fs -> %s"
        % (lang, unquote(voice), dur, elapsed, out)
    )
    if args.play:
        play(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
