#!/usr/bin/env python3
r"""OmniVoice 本地朗读工具 —— 把任意文本（或一个 txt 文件）合成为语音。

用法：
  python speak.py "要朗读的文本"                      # 生成到临时目录并播放
  python speak.py book.txt                            # 直接给 txt 路径（自动分段读完）
  python speak.py books\\                              # 目录：每个 txt -> 同名 wav
  python speak.py books\\ -o out\\                     # 目录：音频写到 out\\
  python speak.py "..." -o out.wav                    # 只生成文件
  python speak.py book.txt -o out.wav                 # 整篇合成到一个 wav
  python speak.py "..." --voice <音色名> --speed 1.2
  python speak.py --list                              # 列出可用音色

只吃纯文本（.txt）。给 .epub/.mobi/.pdf 这类打包格式会直接提示"不能直接念"，
不会把它的字节当正文念出来——电子书请先用 calibre / pandoc 之类转成 txt，
或解压出里面的 xhtml/txt 再念。

长文本会在上层按标点切成若干段（默认每段 ≤120 字，低于模型内部的切块阈值，
所以模型不会再切第二次）：播放模式边播边合成（最多预取 2 段），写文件模式则把
所有段拼成一个 wav，段间按结尾标点补停顿（句号 0.5 s / 逗号 0.3 s），避免听起来
像吞掉了标点。没有标点的行（章节标题）会自动补一个句号，免得和正文连读。
切段之前会先把整篇文本交给桥做规范化（繁体转简体 + 多音字词表，见
pronunciation.json / t2s.json），所以跨段边界也切不坏一个词。
目录模式逐个文件合成、互不打断，默认写到每个 txt 旁边（<主名>.wav），
单个失败不会中止整批。仅用标准库；TTS 引擎由 config.json 指定。

桥没起来时会自动拉起（后台常驻）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from urllib.parse import unquote

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
BRIDGE = os.path.join(HERE, "tts_bridge.py")

# 每段目标字数：要留在 OmniVoice 内部切块阈值以下。桥里 audio_chunk_threshold=30 s、
# 每块 15 s，实测中文约 4.7 字/秒，也就是超过 ≈140 字模型就会自己再切一次（切在逗号上，
# 每段还多一个 0.3 s 接缝）。这里给到 120 字（≈25 s），上层切完模型不再切。
# --speed < 1 时语速更慢，按比例把 --chunk 调小。
CHUNK_CHARS = 120
MODEL_CHUNK_CHARS = 140

# 断点：句末优先，子句兜底，实在没有标点才硬切（硬切会劈开一个词）。
SENT_ENDS = "。！？!?…；;."
CLAUSE_ENDS = "，,、：:"
CLOSERS = "」』”’）)]】》"  # 补标点时插在这些右引号/右括号之前
# 以破折号收尾的行是"话被打断"，不是一句话说完：不补标点，让它和后一行拼回去。
CONTINUATION_ENDS = "—―–"
# 不超过这个长度的裸行（没标点结尾）按"标题/列表项"处理，补一个句末标点；
# 更长的裸行基本是硬折行，补标点会把一句话拆断，所以并回上一段而不是加标点。
BARE_LINE_MAX = 30

# 切段后拼接时补的停顿（含桥自带的 0.1 s + 0.1 s 首尾 pad）。
# 实测这个音色念逗号约 0.25 s、句号约 0.3~0.5 s，接缝留到同样长才不会像"吞了标点"。
SEAM_SECONDS = {"sentence": 0.5, "clause": 0.3, "hard": 0.3}
BRIDGE_PAD_SECONDS = 0.2
# 目录模式产出的音频扩展名（与桥输出的 wav 一致）
AUDIO_EXT = ".wav"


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


CJK_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF]")
CLOSER_RE = re.compile("[" + re.escape(CLOSERS) + "]+$")


def _wrap_threshold(lines) -> int:
    """猜出这份文本的折行宽度，用来区分"标题"和"硬折行"。

    折行文本里绝大多数行都接近同一个宽度；标题行则明显更短。取最长行的一半
    作为分界（并夹在 8..BARE_LINE_MAX 之间）：折行宽度 40 时门槛 24，短标题照样
    能补标点，而 40 字的折行行不会被误加句号。
    """
    longest = max((len(CLOSER_RE.sub("", line)) for line in lines), default=0)
    return max(8, min(BARE_LINE_MAX, int(longest * 0.6)))


def _with_terminal(line: str, threshold: int = BARE_LINE_MAX):
    """短裸行补一个句末标点（标题、列表项、对白），长裸行视为硬折行。

    返回 (文本, 是否补过标点)；补过标点的行在上层单独成段，好让接缝有明显的停顿。
    """
    bare = CLOSER_RE.sub("", line)
    last = bare[-1:] if bare else ""
    if not last or last in SENT_ENDS or last in CLAUSE_ENDS:
        return line, False
    if last in CONTINUATION_ENDS:
        return line, False
    if len(bare) > threshold:
        return line, False
    term = "。" if CJK_RE.search(line) else "."
    m = CLOSER_RE.search(line)
    return (line[: m.start()] + term + line[m.start():] if m else line + term), True


def _ends_terminal(text: str) -> bool:
    bare = CLOSER_RE.sub("", (text or "").rstrip())
    return bool(bare) and (bare[-1] in SENT_ENDS or bare[-1] in CLAUSE_ENDS)


def _join_lines(prev: str, nxt: str) -> str:
    """把硬折行的两行接回去；中文和破折号不加空格，英文补一个。"""
    a, b = prev[-1:], nxt[:1]
    sep = "" if (CJK_RE.search(a) or CJK_RE.search(b) or a in CONTINUATION_ENDS or b in CONTINUATION_ENDS) else " "
    return prev + sep + nxt


def _groups(text: str):
    """整理成 [(段落, 是否"我们自己补的标点")]。

    - 短裸行（章节标题 / 列表项 / 对白）补一个句末标点：换行本身不产生停顿，
      不加标点的话模型会把标题和正文连成一句念下去（实测连 0.34 s 的缝都没有）。
      补过标点的行会被标成 own=True，单独成段，接缝处才有明显的停顿。
    - 上一行结尾没有标点的，视为硬折行，并回同一段，避免把一句话拆成好几段。
    """
    lines = [(raw or "").strip() for raw in (text or "").splitlines()]
    lines = [line for line in lines if line]
    threshold = _wrap_threshold(lines)
    groups = []
    for line in lines:
        line, own = _with_terminal(line, threshold)
        if groups and not _ends_terminal(groups[-1][0]):
            groups[-1] = (_join_lines(groups[-1][0], line), groups[-1][1])
        else:
            groups.append((line, own))
    return groups


def _best_break(window: str):
    """窗口内最后一个断点；返回 (cut, kind)，cut=0 表示整窗没有标点。"""
    best = 0
    for ch in SENT_ENDS:
        at = window.rfind(ch)
        if at < 0:
            continue
        if ch == "." and at + 1 < len(window) and not window[at + 1].isspace():
            continue  # 3.5 / a.txt / example.com 里的点不算句末
        best = max(best, at + 1)
    if best:
        return best, "sentence"
    for ch in CLAUSE_ENDS:
        at = window.rfind(ch)
        if at >= 0:
            best = max(best, at + 1)
    return (best, "clause") if best else (0, "hard")


def _kind_of(piece: str) -> str:
    """一段结尾属于哪一类，决定拼接时补多长停顿。

    先剥掉右引号/右括号再判断：中文对白几乎都以 `”` 收尾，按最后一个字符直接
    判断会把所有"…。”"当成硬切，句末停顿就退化成 0.3 s。
    """
    piece = CLOSER_RE.sub("", (piece or "").rstrip())
    if not piece:
        return "hard"
    if piece[-1] in SENT_ENDS:
        return "sentence"
    if piece[-1] in CLAUSE_ENDS:
        return "clause"
    return "hard"


def _chunk(text: str, limit: int):
    """把一段文本切成长度 <= limit 的若干段。"""
    pieces = []
    pos = 0
    while len(text) - pos > limit:
        window = text[pos:pos + limit]
        cut, kind = _best_break(window)
        if cut <= 0:
            # 整窗没有标点：英文退到最后一个空格，别切在词中间；中文只能硬切。
            space = window.rfind(" ")
            cut, kind = (space + 1, "hard") if space >= limit // 2 else (limit, "hard")
        # 把紧跟其后的右引号/右括号带上，别让下一段以 ” 开头。
        while pos + cut < len(text) and text[pos + cut] in CLOSERS:
            cut += 1
        piece = text[pos:pos + cut].strip()
        if piece:
            pieces.append((piece, kind))
        pos += cut
    tail = text[pos:].strip()
    if tail:
        pieces.append((tail, _kind_of(tail)))
    return pieces


def split_text_ex(text: str, limit: int = CHUNK_CHARS):
    """切成长度 <= limit 的段，返回 [(文本, 结尾类型)]。

    分成两条流：补过标点的短行（标题、列表项）各自单独成段——这类行本来就该有
    一个明显的停顿；其余普通段落**合并**后按 limit 切。合并很重要：一页对白可能
    有上百行，"一行一次请求"会让每个请求 1.5 s 的固定开销把整本书拖慢一倍。

    断点优先级：句末 > 子句 > 硬切。只有整窗连一个标点都没有时才硬切。
    """
    limit = max(20, int(limit))
    pieces = []
    stream = []

    def flush():
        if stream:
            pieces.extend(_chunk("\n".join(stream), limit))
            stream.clear()

    for group, own in _groups(text):
        if own:
            flush()
            pieces.extend(_chunk(group, limit))
        else:
            stream.append(group)
    flush()
    return pieces



def split_text(text: str, limit: int = CHUNK_CHARS):
    """兼容旧签名：只返回文本列表。"""
    return [piece for piece, _ in split_text_ex(text, limit)]


def seam_seconds(kind: str) -> float:
    """拼接时该补的额外静音 = 目标停顿 − 桥自带的 0.2 s pad。"""
    return max(0.0, SEAM_SECONDS.get(kind, 0.3) - BRIDGE_PAD_SECONDS)


def silent_wav(seconds: float, like: bytes) -> bytes:
    """生成一段参数与 `like` 相同的静音 wav。"""
    with wave.open(io.BytesIO(like), "rb") as r:
        channels, width, rate = r.getnchannels(), r.getsampwidth(), r.getframerate()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x00" * (int(max(0.0, seconds) * rate) * channels * width))
    return buf.getvalue()


def concat_wavs(parts, gaps=None):
    """把多段同参数 wav 字节拼成一个（纯标准库）。

    `gaps[i]` 是第 i 段之后要补的静音秒数，用来把接缝做成该有的标点停顿。
    """
    out = io.BytesIO()
    writer = None
    params = None
    try:
        for i, data in enumerate(parts):
            with wave.open(io.BytesIO(data), "rb") as r:
                if writer is None:
                    params = r.getparams()
                    writer = wave.open(out, "wb")
                    writer.setnchannels(r.getnchannels())
                    writer.setsampwidth(r.getsampwidth())
                    writer.setframerate(r.getframerate())
                writer.writeframes(r.readframes(r.getnframes()))
            if gaps and i < len(gaps) and gaps[i] > 0 and params is not None:
                frames = int(gaps[i] * params.framerate)
                writer.writeframes(b"\x00" * (frames * params.nchannels * params.sampwidth))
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


def normalize_text(url: str, text: str) -> str:
    """繁转简 + 多音字替换，整段文本先规范化再切段。

    放在桥里做（text_norm.py），这里只发一次请求：整篇文本规范化之后才分段，
    这样跨段边界也切不开一个词。桥不支持 /normalize（旧版）或调用失败时原样返回。
    """
    if not text:
        return text
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url + "/normalize", data=body, headers={"content-type": "application/json; charset=utf-8"}
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            payload = json.load(r)
    except Exception as exc:  # noqa: BLE001 —— 规范化是可选的，失败就照原样念
        print("[!] 文本规范化失败（按原文合成）: %s" % exc, file=sys.stderr)
        return text
    out = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(out, str) or not out.strip():
        return text
    if payload.get("changed"):
        print(
            "[*] 文本规范化：繁转简 %d 字，词表命中 %d 处"
            % (payload.get("converted") or 0, len(payload.get("pron") or [])),
            file=sys.stderr,
        )
    return out


class TextInputError(Exception):
    """输入不是可用文本（二进制、电子书容器、加密或损坏的文件）。"""


# 本工具只吃纯文本。这些是"看着像书、其实是容器/二进制"的格式：给一句明确提示，
# 绝不要把它们的字节念出来（曾经把 .epub 当 txt 读，模型念了几十秒 zip 头噪声）。
EBOOK_EXTS = (
    ".epub", ".mobi", ".azw", ".azw3", ".kf8", ".pdf", ".djvu", ".docx", ".doc",
    ".rtf", ".zip", ".rar", ".7z", ".chm", ".txtz",
)
EBOOK_HINT = {
    ".epub": "epub 是打包格式：先用 calibre / pandoc 转成 txt，"
             "或解压出里面的 xhtml/txt 再念",
    ".pdf": "pdf 先转成 txt（calibre 等工具都行）再念",
    ".zip": "zip 先解压，把里面的 .txt 给本工具",
}


def decode_bytes(data: bytes) -> str:
    """按 BOM 猜编码，没 BOM 就当 UTF-8。"""
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8", "replace")


def looks_binary(data: bytes) -> bool:
    """看起来像二进制吗：有 NUL、是 zip、或者替换字符占多数。"""
    if not data:
        return False
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        # 带 BOM 的 UTF-16 每个汉字都夹着 NUL，是文本不是二进制
        text = data.decode("utf-16", "replace")[:32768]
        return text.count("\ufffd") > max(8, len(text) // 20)
    if data[:4] == b"PK\x03\x04":
        return True
    head = data[:65536]
    if b"\x00" in head:
        return True
    text = head.decode("utf-8", "replace")
    if not text:
        return False
    return text.count("\ufffd") > max(8, len(text) // 20)


def read_input_text(path: str) -> str:
    """读一个纯文本文件；其它格式给明确提示，别把二进制念出来。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in EBOOK_EXTS:
        raise TextInputError(
            "这是 %s 文件，不是纯文本，不能直接念；%s"
            % (ext, EBOOK_HINT.get(ext, "请先转成 .txt（UTF-8）再念"))
        )

    with open(path, "rb") as f:
        data = f.read()
    if looks_binary(data):
        hint = "内容像 zip/压缩包，先解压出 .txt" if data[:4] == b"PK\x03\x04" else "先转成 UTF-8 的 .txt"
        raise TextInputError("文件看起来是二进制、不是文本：%s（%s）" % (path, hint))
    return decode_bytes(data)


def read_text_file(path: str) -> str:
    """兼容旧名字；等价于 read_input_text。"""
    return read_input_text(path)


def ebook_files(directory: str):
    """目录里的电子书容器（.epub/.mobi…），只用来提示"这些不能直接念"。"""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [
        name for name in sorted(names, key=lambda s: s.lower())
        if os.path.splitext(name)[1].lower() in EBOOK_EXTS and os.path.isfile(os.path.join(directory, name))
    ]


def collect_txt_files(directory: str):
    """目录下（不递归）的 .txt，按文件名排序，保证批量顺序稳定。"""
    try:
        names = os.listdir(directory)
    except OSError as exc:
        print("[!] 读不了目录 %s: %s" % (directory, exc), file=sys.stderr)
        return []
    files = []
    for name in sorted(names, key=lambda s: s.lower()):
        path = os.path.join(directory, name)
        if name.lower().endswith(".txt") and os.path.isfile(path):
            files.append(path)
    return files


def synth_to_file(url: str, text: str, args, out_path: str) -> dict:
    """把一段文本分段合成、拼接，写到 out_path。"""
    pieces = split_text_ex(text, max(20, args.chunk))
    parts, gaps, last = [], [], ("", "", "")
    t0 = time.time()
    for i, (ch, kind) in enumerate(pieces, 1):
        data, lang, dur, voice = synth(url, ch, args.voice, args.speed)
        parts.append(data)
        gaps.append(seam_seconds(kind) if i < len(pieces) else 0.0)
        last = (lang, dur, voice)
        if len(pieces) > 1:
            print(
                "  [%d/%d] %-8s +%.2fs  %s"
                % (i, len(pieces), kind, gaps[-1], ch[:24].replace("\n", " ")),
                file=sys.stderr,
            )
    wav = concat_wavs(parts, gaps)
    out = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "wb") as f:
        f.write(wav)
    return {
        "language": last[0],
        "voice": last[2],
        "chunks": len(pieces),
        "chars": len(text),
        "elapsed": time.time() - t0,
        "path": out,
    }


def ensure_bridge(cfg: dict, url: str, args) -> bool:
    """桥没起就拉起；--no-autostart 时直接放弃。"""
    if health(url) is not None:
        return True
    if args.no_autostart:
        print("[!] 语音服务没起来，且指定了 --no-autostart", file=sys.stderr)
        return False
    if not start_bridge(cfg, url):
        print("[!] 语音服务启动失败", file=sys.stderr)
        return False
    return True


def run_directory(url: str, args, src_dir: str) -> int:
    """目录模式：每个 txt 合成一个同名 wav，默认写在 txt 旁边。"""
    src_dir = os.path.abspath(src_dir)
    files = collect_txt_files(src_dir)
    if not files:
        print("[!] 目录里没有 .txt 文件: %s" % src_dir, file=sys.stderr)
        books = ebook_files(src_dir)
        if books:
            print(
                "[!] 但有 %d 个电子书文件（%s）：本工具只念 .txt，先用 calibre 等工具 "
                "或解压/转换成 txt" % (len(books), "、".join(books[:3])),
                file=sys.stderr,
            )
        return 1

    if args.output:
        out_dir = os.path.abspath(args.output)
        if os.path.splitext(out_dir)[1].lower() in (".wav", ".mp3", ".flac", ".ogg", ".m4a"):
            print(
                "[!] 输入是目录时 -o 要指向输出目录（例如 -o out），不是音频文件: %s" % out_dir,
                file=sys.stderr,
            )
            return 1
    else:
        out_dir = src_dir
    os.makedirs(out_dir, exist_ok=True)

    print(
        "[*] 目录 %s：%d 个 txt -> %s" % (src_dir, len(files), out_dir),
        file=sys.stderr,
    )

    ok = skipped = failed = 0
    t0 = time.time()
    for i, src in enumerate(files, 1):
        base = os.path.splitext(os.path.basename(src))[0]
        out = os.path.join(out_dir, base + AUDIO_EXT)
        tag = "[%d/%d] %s" % (i, len(files), os.path.basename(src))

        if args.skip_existing and os.path.isfile(out):
            skipped += 1
            print("%s -> 已存在，跳过" % tag, file=sys.stderr)
            continue

        try:
            text = read_input_text(src).strip()
        except TextInputError as exc:
            failed += 1
            print("%s -> 跳过：%s" % (tag, exc), file=sys.stderr)
            continue
        except OSError as exc:
            failed += 1
            print("%s -> 读文件失败: %s" % (tag, exc), file=sys.stderr)
            continue
        if not text:
            skipped += 1
            print("%s -> 空文件，跳过" % tag, file=sys.stderr)
            continue

        text = normalize_text(url, text)

        try:
            st = synth_to_file(url, text, args, out)
        except Exception as exc:  # noqa: BLE001 —— 单个失败不拖垮整批
            failed += 1
            print("%s -> 合成失败: %s" % (tag, exc), file=sys.stderr)
            continue

        ok += 1
        print(
            "%s -> %s  语种=%s 段数=%d 耗时=%.2fs"
            % (tag, st["path"], st["language"], st["chunks"], st["elapsed"]),
            file=sys.stderr,
        )
        if args.play:
            play(st["path"])

    print(
        "完成：成功 %d，跳过 %d，失败 %d，总耗时 %.1fs -> %s"
        % (ok, skipped, failed, time.time() - t0, out_dir),
        file=sys.stderr,
    )
    return 0 if failed == 0 else 1


def main(argv) -> int:
    ap = argparse.ArgumentParser(description="OmniVoice 本地朗读工具")
    ap.add_argument("text", nargs="*", help="要朗读的文本，或一个 txt 文件 / 目录路径")
    ap.add_argument("-f", "--file", help="从文本文件或目录读取（等价于直接把路径当参数）")
    ap.add_argument(
        "-o",
        "--output",
        help="输出 wav 路径；输入是目录时表示输出目录（默认写在各 txt 旁边）",
    )
    ap.add_argument("--play", action="store_true", help="生成后立即播放（目录模式为逐个播放）")
    ap.add_argument("--voice", help="音色名（voices 目录下的 .pt 主名）")
    ap.add_argument("--speed", type=float, help="语速，>1 更快")
    ap.add_argument(
        "--chunk",
        type=int,
        default=CHUNK_CHARS,
        help="调试用：分段字数（默认 %d，已按模型切块阈值调好，一般不用改）" % CHUNK_CHARS,
    )
    ap.add_argument("--port", type=int, help="桥的端口（默认取 config.json）")
    ap.add_argument("--no-autostart", action="store_true", help="桥没起时不自动拉起")
    ap.add_argument("--skip-existing", action="store_true", help="目录模式：已有同名音频就跳过")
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

    # 输入来源：-f 指定，或位置参数本身就是一个存在的文件 / 目录
    src_path = args.file
    if not src_path and len(args.text) == 1 and os.path.exists(args.text[0]):
        src_path = args.text[0]

    # 以 / 或 \ 结尾的路径一定是想指目录，不存在就直说，别当文本念出来
    if not src_path and len(args.text) == 1 and args.text[0][-1:] in ("\\", "/"):
        print("[!] 目录不存在: %s" % args.text[0], file=sys.stderr)
        return 1

    # ---- 模式零：目录（每个 txt 一个同名 wav）
    if src_path and os.path.isdir(src_path):
        if not ensure_bridge(cfg, url, args):
            return 1
        return run_directory(url, args, src_path)

    if src_path:
        if not os.path.isfile(src_path):
            print("[!] 文件不存在: %s" % src_path, file=sys.stderr)
            return 1
        try:
            text = read_input_text(src_path)
        except TextInputError as exc:
            print("[!] %s" % exc, file=sys.stderr)
            return 1
    else:
        text = " ".join(args.text)
    text = text.strip()
    if not text:
        ap.print_help()
        return 1

    if not ensure_bridge(cfg, url, args):
        return 1

    # 先整段规范化（繁转简 / 多音字），再切段：跨段边界也不会切断一个词。
    text = normalize_text(url, text)

    pieces = split_text_ex(text, max(20, args.chunk))
    chunks = [ch for ch, _ in pieces]
    kinds = [kind for _, kind in pieces]
    if args.chunk > MODEL_CHUNK_CHARS:
        print(
            "[!] --chunk %d > %d：模型会自己再切一次（切在逗号上，每段多一个停顿），"
            "建议 --chunk <= %d" % (args.chunk, MODEL_CHUNK_CHARS, MODEL_CHUNK_CHARS),
            file=sys.stderr,
        )
    if len(chunks) > 1:
        print(
            "[*] 文本 %d 字，分 %d 段%s" % (len(text), len(chunks), "（边播边合成）" if not args.output else "（合成后拼接）"),
            file=sys.stderr,
        )

    # ---- 模式一：写文件（所有段拼接成一个 wav）
    if args.output:
        st = synth_to_file(url, text, args, args.output)
        print(
            "语种=%s 音色=%s 段数=%d 耗时=%.2fs -> %s"
            % (st["language"], unquote(st["voice"]), st["chunks"], st["elapsed"], st["path"])
        )
        if args.play:
            play(st["path"])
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
        # 段与段之间按结尾标点补停顿，否则拼接处只靠桥的 0.2 s pad，
        # 听起来像逗号/句号被吞掉了。
        extra = seam_seconds(kinds[idx]) if idx < len(chunks) - 1 else 0.0
        if extra > 0:
            data = concat_wavs([data, silent_wav(extra, data)])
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
