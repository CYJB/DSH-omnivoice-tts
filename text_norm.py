#!/usr/bin/env python3
r"""Text normalisation applied before OmniVoice sees the text.

Two independent layers, both driven by files **outside config.json** so they can
be edited and hot-reloaded without touching the bridge:

1. traditional -> simplified (``t2s.json``)
   The model's Chinese front-end is trained on simplified characters; a
   traditional character is often read with the wrong syllable (發/髮 both look
   like 发, 乾 is 干 or qián, 著 is zhuó or zhe). Converting first removes the
   ambiguity instead of trying to fix it per word.

2. pronunciation overrides (``pronunciation.json``)
   Word-level replacements whose value carries OmniVoice's *inline pinyin
   control syntax* (uppercase pinyin + tone digit, e.g. 银行 -> ``银HANG2``).
   The model substitutes the syllable instead of reading the character, so this
   fixes 多音字 that no character-level rule can fix. Only the ambiguous
   characters are annotated: the remaining Han characters are the model's
   context anchors, and they keep the language detection below from falling
   back to English when a whole segment is a single annotated word.

Both files are re-read when their mtime/size changes (``restartRequired`` is
never involved): edit the JSON, the next request uses it.

File formats
------------
t2s.json::

    {
      "_comment": "free text, ignored",
      "phrases": { "乾隆": "乾隆", "慰藉": "慰藉" },   # applied first, kept verbatim
      "chars":   { "萬": "万", "乾": "干" }            # then char-by-char
    }

``phrases`` runs before ``chars`` and its output is *protected* from the
character map. That is how one char with several readings is split: 乾 defaults
to 干, while 乾隆/乾坤 stay 乾; 著 defaults to 着 (the zhe particle, by far the
most common in prose), while 著名/著作 are listed and keep 著.

pronunciation.json::

    {
      "_comment": "free text, ignored",
      "entries": {
        "银行": "银HANG2",
        "处长": { "say": "CHU4ZHANG3", "note": "长读 zhǎng，不是 cháng" }
      }
    }

Longest key wins, so overlapping words are safe (银行家 -> 银行 + 家). Keys are
normalised with the same traditional->simplified map, so entries may be written
in either script. A value that contains only tones/notes (``""``) disables the
entry, which makes it easy to switch one off without deleting it.
"""
from __future__ import annotations

import json
import os
import re

# ---------------------------------------------------------------- language

KANA = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
HANGUL = re.compile(r"[\uAC00-\uD7AF\u1100-\u11FF]")
HAN = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF]")


def looks_chinese(text: str) -> bool:
    """Han characters and no kana/hangul: the layers only make sense for zh."""
    return bool(text) and bool(HAN.search(text)) and not KANA.search(text) and not HANGUL.search(text)


def guess_language(text: str) -> str:
    if KANA.search(text):
        return "ja"
    if HANGUL.search(text):
        return "ko"
    if HAN.search(text):
        return "zh"
    return "en"


def language_for(raw: str, prepared: str) -> str:
    """Voice language for a *prepared* text, judged against the raw input.

    Pinyin annotations take the place of the characters they fix, so a segment
    made only of annotated words loses every Han character (``银行`` ->
    ``YIN2HANG2``). Judging the language on the prepared text alone would then
    answer "en" and read Chinese with the English voice. The raw text is the
    source of truth: it had Han characters, so the segment is still Chinese.
    """
    lang = guess_language(prepared)
    if lang == "en" and HAN.search(raw or ""):
        return "zh"
    return lang


def resolve(base_dir: str, value: str) -> str:
    if not value:
        return ""
    return value if os.path.isabs(value) else os.path.normpath(os.path.join(base_dir, value))


# ---------------------------------------------------------------- file cache


class ReloadableJson:
    """A JSON file that is re-read when its stamp (mtime_ns + size) changes."""

    def __init__(self, path: str = "") -> None:
        self.path = path
        self.stamp = None
        self.data: dict = {}
        self.error: str | None = None
        self.reloads = 0

    def reload(self) -> bool:
        """Re-read if needed. Returns True when the content changed."""
        if not self.path:
            changed = self.stamp is not None
            self.data, self.stamp, self.error = {}, None, None
            return changed
        try:
            st = os.stat(self.path)
        except OSError:
            if self.stamp is not None:
                self.data, self.stamp = {}, None
                self.error = "not found: %s" % self.path
                return True
            self.error = "not found: %s" % self.path
            return False
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self.stamp:
            return False
        # Advance the stamp even on a parse error: a half-written file must not
        # be re-parsed on every request, the next real save will be picked up.
        self.stamp = stamp
        try:
            with open(self.path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("top level must be an object")
        except Exception as exc:  # keep the previous table on a broken edit
            self.error = "bad json: %s" % exc
            return False
        self.data = data
        self.error = None
        self.reloads += 1
        return True


def _section(data: dict, key: str) -> dict:
    """Entries under `key`, or any non-underscore top-level key as a fallback."""
    if not isinstance(data, dict):
        return {}
    inner = data.get(key)
    if isinstance(inner, dict):
        return inner
    return {k: v for k, v in data.items() if not str(k).startswith("_") and isinstance(v, (str, dict))}


# ---------------------------------------------------------------- t2s map


class T2SMap:
    """Traditional -> simplified conversion (phrases first, protected)."""

    def __init__(self, chars: dict | None = None, phrases: dict | None = None) -> None:
        self.chars: dict[str, str] = {}
        for src, dst in (chars or {}).items():
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            if len(src) == 1 and len(dst) == 1 and src != dst:
                self.chars[src] = dst
        self.phrases: list[tuple[str, str]] = []
        for src, dst in (phrases or {}).items():
            # An identity phrase (乾隆 -> 乾隆) is not a no-op: it is the way a
            # word shields a character from the map below, so it must be kept.
            if isinstance(src, str) and isinstance(dst, str) and src and dst:
                self.phrases.append((src, dst))
        # Longest phrase first: "乾隆帝" must win over "乾隆".
        self.phrases.sort(key=lambda kv: (-len(kv[0]), kv[0]))
        self._translate = {ord(src): dst for src, dst in self.chars.items()}
        self._phrase_map = dict(self.phrases)
        self._phrase_re = (
            re.compile("|".join(re.escape(src) for src, _ in self.phrases)) if self.phrases else None
        )

    def __len__(self) -> int:
        return len(self.chars)

    def apply(self, text: str) -> tuple[str, int, int]:
        """Return (converted, chars_converted, phrases_protected)."""
        if not text:
            return text, 0, 0
        protected: list[str] = []
        if self._phrase_re is not None and self._phrase_re.search(text):
            def keep(match: re.Match) -> str:
                protected.append(self._phrase_map[match.group(0)])
                return "\ue000%d\ue001" % (len(protected) - 1)

            text = self._phrase_re.sub(keep, text)
        converted = 0
        if self._translate:
            converted = sum(1 for ch in text if ord(ch) in self._translate)
            text = text.translate(self._translate)
        if protected:
            text = re.sub(r"\ue000(\d+)\ue001", lambda m: protected[int(m.group(1))], text)
        return text, converted, len(protected)


# ---------------------------------------------------------------- pronunciation


class PronMap:
    """Word -> replacement text (typically inline pinyin for OmniVoice)."""

    def __init__(self, entries: dict | None = None) -> None:
        self.entries: dict[str, str] = {}
        for key, value in (entries or {}).items():
            if not isinstance(key, str):
                continue
            say = value.get("say") if isinstance(value, dict) else value
            if not isinstance(say, str) or not say.strip():
                continue
            key = key.strip()
            if key and key != say:
                self.entries[key] = say
        self.keys = sorted(self.entries, key=lambda k: (-len(k), k))
        self._re = re.compile("|".join(re.escape(k) for k in self.keys)) if self.keys else None

    def __len__(self) -> int:
        return len(self.entries)

    def apply(self, text: str) -> tuple[str, list[str]]:
        if self._re is None or not text:
            return text, []
        hits: list[str] = []

        def repl(match: re.Match) -> str:
            hits.append(match.group(0))
            return self.entries[match.group(0)]

        return self._re.sub(repl, text), hits


# ---------------------------------------------------------------- facade


class TextNorm:
    """Owns both tables and applies them in order."""

    def __init__(self, base_dir: str) -> None:
        self.base_dir = base_dir
        self.t2s_file = ReloadableJson()
        self.pron_file = ReloadableJson()
        self.convert = True
        self.t2s = T2SMap()
        self.pron = PronMap()
        self._stamp = (None, None)

    # -- wiring -----------------------------------------------------------
    def configure(self, cfg: dict) -> None:
        """Point at the files named by the config (called on every config load)."""
        self.convert = bool(cfg.get("convertTraditional", True))
        self.t2s_file.path = resolve(self.base_dir, str(cfg.get("t2sFile") or ""))
        self.pron_file.path = resolve(self.base_dir, str(cfg.get("pronunciationFile") or ""))

    def _ensure(self) -> None:
        self.t2s_file.reload()
        self.pron_file.reload()
        stamp = (self.t2s_file.stamp, self.pron_file.stamp)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        t2s_data = self.t2s_file.data
        self.t2s = T2SMap(_section(t2s_data, "chars"), _section(t2s_data, "phrases"))
        # Keys may be written in traditional script: normalise them the same way
        # the text is normalised, otherwise 銀行 would never match again.
        entries = {}
        for key, value in _section(self.pron_file.data, "entries").items():
            if isinstance(key, str):
                key = self.t2s.apply(key)[0] if self.t2s else key
            entries[key] = value
        self.pron = PronMap(entries)

    # -- query ------------------------------------------------------------
    def normalize(self, raw: str) -> dict:
        """Apply both layers; returns a report dict with the resulting text."""
        self._ensure()
        text = raw or ""
        info = {
            "text": text,
            "language": "",
            "converted": 0,
            "phrases": 0,
            "pron": [],
            "changed": False,
        }
        if not looks_chinese(text):
            return info
        if self.convert:
            text, converted, phrases = self.t2s.apply(text)
            info["converted"], info["phrases"] = converted, phrases
        text, hits = self.pron.apply(text)
        info["pron"] = hits
        info["text"] = text
        info["changed"] = bool(info["converted"] or hits)
        return info

    # -- reporting --------------------------------------------------------
    def report(self) -> dict:
        self._ensure()
        return {
            "convertTraditional": self.convert,
            "t2sFile": self.t2s_file.path,
            "t2sChars": len(self.t2s.chars),
            "t2sPhrases": len(self.t2s.phrases),
            "t2sReloads": self.t2s_file.reloads,
            "t2sError": self.t2s_file.error,
            "pronunciationFile": self.pron_file.path,
            "pronunciationEntries": len(self.pron.entries),
            "pronunciationReloads": self.pron_file.reloads,
            "pronunciationError": self.pron_file.error,
        }
