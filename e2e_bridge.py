"""End-to-end checks against the running bridge (text layer + one real synth)."""
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8712"
HERE = os.path.dirname(os.path.abspath(__file__))
PRON = os.path.join(HERE, "pronunciation.json")
CONFIG = os.path.join(HERE, "config.json")

fails = []


def check(name, got, want):
    ok = got == want
    print("%-46s %s" % (name, "ok" if ok else "FAIL  got=%r want=%r" % (got, want)))
    if not ok:
        fails.append(name)


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.load(r)


def post(path, payload, timeout=600):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=body, headers={"content-type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r, json.loads(r.read().decode("utf-8")) if r.headers.get("content-type", "").startswith("application/json") else {}


def health():
    return get("/health")


# ------------------------------------------------------------- text layer
print("== /normalize ==")
q = urllib.parse.quote("他去年在銀行存了一大筆錢，這批貨物打折出售，他嚴重折本了。")
info = get("/normalize?text=" + q)
check(
    "GET /normalize converts traditional",
    info["text"],
    "他去年在银HANG2存了一大笔钱，这批货物打ZHE2出售，他严重SHE2本了。",
)
check("GET /normalize language", info["language"], "zh")
check("GET /normalize pron hits", info["pron"], ["银行", "打折", "折本"])
check("GET /normalize changed", info["changed"], True)

_, info = post("/normalize", {"text": "他坐著看書，這本書很著名。"})
check("POST /normalize (著->着, 著名 kept)", info["text"], "他坐着看书，这本书很著名。")

_, info = post("/normalize", {"text": "Hello world, nothing to do here."})
check("POST /normalize leaves English alone", info["text"], "Hello world, nothing to do here.")

_, info = post("/normalize", {"text": "これは日本語のテストです。"})
check("POST /normalize leaves Japanese alone", info["text"], "これは日本語のテストです。")

# A binary file decoded as text (the .epub read-as-text bug) must be refused.
binary = "".join(chr(i) for i in range(1, 33)) + "PK\x03\x04mimetypeapplication/epub+zip"
for name, call in (
    ("POST /normalize rejects binary", lambda: post("/normalize", {"text": binary})),
    ("POST /synth rejects binary", lambda: post("/synth", {"text": binary})),
):
    try:
        call()
        check(name, "accepted", "400")
    except urllib.error.HTTPError as exc:
        check(name, exc.code, 400)

# ------------------------------------------------------------- hot reload
print("\n== hot reload ==")
before = health()["pronunciationReloads"]
original = open(PRON, "rb").read()
try:
    data = json.loads(original.decode("utf-8"))
    data["entries"]["測試詞"] = "CE4SHI4CI2"
    open(PRON, "w", encoding="utf-8").write(json.dumps(data, ensure_ascii=False, indent=2))
    info = post("/normalize", {"text": "這是測試詞。"})[1]
    check("new entry picked up without restart", info["text"], "这是CE4SHI4CI2。")
    check("reload counter increased", health()["pronunciationReloads"] > before, True)

    # Broken JSON must not take the table down (previous content keeps working).
    open(PRON, "w", encoding="utf-8").write("{ not json")
    info = post("/normalize", {"text": "這是測試詞。"})[1]
    check("broken json keeps previous table", info["text"], "这是CE4SHI4CI2。")
    check("broken json is reported", bool(health()["pronunciationError"]), True)
finally:
    open(PRON, "wb").write(original)
    time.sleep(0.2)
    info = post("/normalize", {"text": "這是測試詞。"})[1]
    check("restored file drops the test entry", info["text"], "这是测试词。")

# ------------------------------------------------------------- config switch
print("\n== config hot key: convertTraditional ==")
cfg_original = open(CONFIG, "rb").read()
try:
    cfg = json.loads(cfg_original.decode("utf-8"))
    cfg["convertTraditional"] = False
    open(CONFIG, "w", encoding="utf-8").write(json.dumps(cfg, ensure_ascii=False, indent=2))
    time.sleep(0.3)
    info = post("/normalize", {"text": "繁體字不動。"})[1]
    check("convertTraditional=false disables conversion", info["text"], "繁體字不動。")
finally:
    open(CONFIG, "wb").write(cfg_original)
    time.sleep(0.3)
    info = post("/normalize", {"text": "繁體字。"})[1]
    check("config restored reconverts", info["text"], "繁体字。")

# ------------------------------------------------------------- real synth
print("\n== /synth (loads the model once) ==")
t0 = time.time()
_, info = post("/warmup", {}, timeout=600)
print("warmup:", info, "%.1fs" % (time.time() - t0))


def synth(text):
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + "/synth", data=body, headers={"content-type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return r.headers, r.read()


h, wav = synth("他去年在銀行存了一大筆錢，還打了折。")
check("traditional synth returns wav", wav[:4], b"RIFF")
check("traditional synth language", h.get("X-TTS-Language"), "zh")
print("   chars=%s duration=%ss bytes=%d" % (h.get("X-TTS-Chars"), h.get("X-TTS-Duration"), len(wav)))

h, wav = synth("他去年在YIN2HANG2存了一大笔钱。")
check("pinyin text still synthesizes", wav[:4], b"RIFF")
print("   chars=%s duration=%ss" % (h.get("X-TTS-Chars"), h.get("X-TTS-Duration")))

# 参差 is annotated as pure pinyin (every character is a polyphone): the voice
# must still be Chinese, otherwise the English voice reads CEN1CI1.
h, wav = synth("参差")
check("all-pinyin entry keeps the Chinese voice", h.get("X-TTS-Language"), "zh")
print("   chars=%s duration=%ss" % (h.get("X-TTS-Chars"), h.get("X-TTS-Duration")))

h, wav = synth("**加粗** `代码` 和 [链接](http://example.com) 都要清掉。")
check("markdown still stripped", wav[:4], b"RIFF")
print("   chars=%s (should exclude markup)" % h.get("X-TTS-Chars"))

print("\n%s (%d failure(s))" % ("ALL OK" if not fails else "FAILURES: " + ", ".join(fails), len(fails)))
sys.exit(1 if fails else 0)
