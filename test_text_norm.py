#!/usr/bin/env python3
"""Tests for text_norm.py + the tables (no GPU, no bridge needed).

Run:  <venv>\\Scripts\\python.exe -m unittest test_text_norm -v
   or <venv>\\Scripts\\python.exe test_text_norm.py
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import time
import unittest

import text_norm

HERE = os.path.dirname(os.path.abspath(__file__))


def load_table(name: str) -> dict:
    with open(os.path.join(HERE, name), "r", encoding="utf-8-sig") as f:
        return json.load(f)


@contextlib.contextmanager
def workdir():
    """Temp directory inside the workspace (the system temp dir is not writable)."""
    path = os.path.join(HERE, "_test_tmp_%d" % (time.time_ns() % 10**9))
    os.makedirs(path, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


class TableShapeTests(unittest.TestCase):
    """The shipped t2s.json must stay a clean 1:1 character map."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.data = load_table("t2s.json")
        cls.chars = cls.data["chars"]
        cls.phrases = cls.data["phrases"]

    def test_entries_are_single_characters(self) -> None:
        for src, dst in self.chars.items():
            self.assertEqual(len(src), 1, "key is not one char: %r" % src)
            self.assertEqual(len(dst), 1, "value is not one char: %r -> %r" % (src, dst))

    def test_no_identity_pairs(self) -> None:
        same = [k for k, v in self.chars.items() if k == v]
        self.assertEqual(same, [], "a pair maps a character to itself")

    def test_no_chains(self) -> None:
        # A -> B where B is itself a key makes the result depend on the number
        # of passes. Broken pairs like 龍->龍 or a modern/simplified char used
        # as a value show up here.
        chains = [(k, v, self.chars[v]) for k, v in self.chars.items() if v in self.chars]
        self.assertEqual(chains, [], "chained mapping: %r" % (chains[:5],))

    def test_values_are_cjk(self) -> None:
        bad = [
            (k, v)
            for k, v in self.chars.items()
            if not ("\u4e00" <= v <= "\u9fff" or "\u3400" <= v <= "\u4dbf")
        ]
        self.assertEqual(bad, [])

    def test_phrases_are_simplified(self) -> None:
        # Phrase output is protected from the character map, so it must already
        # be simplified: converting it again must not change anything.
        t2s = text_norm.T2SMap(self.chars, self.phrases)
        for key, value in self.phrases.items():
            converted, chars, _ = t2s.apply(value)
            self.assertEqual(converted, value, "phrase %r -> %r is not simplified" % (key, value))
            self.assertEqual(chars, 0, "phrase %r -> %r still converts" % (key, value))

    def test_coverage(self) -> None:
        # Coverage guard: if a future edit drops a huge block, this fails.
        self.assertGreaterEqual(len(self.chars), 1800)
        self.assertGreaterEqual(len(self.phrases), 30)


class ConversionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        data = load_table("t2s.json")
        cls.t2s = text_norm.T2SMap(data["chars"], data["phrases"])

    def convert(self, text: str) -> str:
        return self.t2s.apply(text)[0]

    def test_sentences(self) -> None:
        cases = {
            "他走進房間，順手關上了門。": "他走进房间，顺手关上了门。",
            "這件事對他來說非常重要。": "这件事对他来说非常重要。",
            "她輕輕嘆了口氣，說道：「其實我早就知道了。」": "她轻轻叹了口气，说道：「其实我早就知道了。」",
            "老闆告訴我們，明天早上八點鐘在車站集合，千萬不要遲到。":
                "老板告诉我们，明天早上八点钟在车站集合，千万不要迟到。",
            "這裡的風景真漂亮，我們去拍照吧。": "这里的风景真漂亮，我们去拍照吧。",
            "他是一個很有經驗的醫生。": "他是一个很有经验的医生。",
        }
        for traditional, expected in cases.items():
            self.assertEqual(self.convert(traditional), expected)

    def test_double_reading_characters(self) -> None:
        # 乾 defaults to 干, names stay 乾.
        self.assertEqual(self.convert("乾淨的杯子"), "干净的杯子")
        self.assertEqual(self.convert("餅乾很好吃"), "饼干很好吃")
        self.assertEqual(self.convert("乾隆皇帝"), "乾隆皇帝")
        self.assertEqual(self.convert("扭轉乾坤"), "扭转乾坤")
        # 幹 is always 干.
        self.assertEqual(self.convert("他是幹部"), "他是干部")
        self.assertEqual(self.convert("樹幹很粗"), "树干很粗")
        # 著 defaults to 着 (the zhe particle), zhù words keep 著.
        self.assertEqual(self.convert("他坐著看書"), "他坐着看书")
        self.assertEqual(self.convert("這本書很著名"), "这本书很著名")
        self.assertEqual(self.convert("著作權法"), "著作权法")
        self.assertEqual(self.convert("顯著提升"), "显著提升")
        # 藉 keeps only in phrase form.
        self.assertEqual(self.convert("狼藉一片"), "狼藉一片")
        self.assertEqual(self.convert("憑藉經驗"), "凭借经验")
        # 瞭 default 了, 瞭望 keeps 瞭; 臺 still converts inside the phrase.
        self.assertEqual(self.convert("瞭解情況"), "了解情况")
        self.assertEqual(self.convert("在瞭望臺上"), "在瞭望台上")
        # 發/髮 both 发, 麵 面, 臺/檯/颱 台.
        self.assertEqual(self.convert("頭髮和發現"), "头发和发现")
        self.assertEqual(self.convert("吃麵包"), "吃面包")
        self.assertEqual(self.convert("臺北的颱風"), "台北的台风")
        # 麼 / 什麽.
        self.assertEqual(self.convert("甚麼都沒有"), "什么都没有")
        self.assertEqual(self.convert("你怎麼了"), "你怎么了")

    def test_simplified_input_is_stable(self) -> None:
        # Running the map on already-simplified text must not damage it, even
        # for the characters that are keys (著/乾/藉/瞭 keep their words).
        for text in [
            "他坐着看书，这本书很著名，著作权法也很显著。",
            "乾隆皇帝和干净的杯子。",
            "慰藉、狼藉、瞭望。",
            "银行、长大、重庆。",
        ]:
            self.assertEqual(self.convert(text), text)

    def test_idempotent(self) -> None:
        once = self.convert("他說：「這裡的風景真是美極了，我們明天再來吧。」")
        twice = self.convert(once)
        self.assertEqual(once, twice)

    def test_non_chinese_untouched(self) -> None:
        norm = text_norm.TextNorm(HERE)
        norm.configure({"convertTraditional": True, "t2sFile": "t2s.json", "pronunciationFile": ""})
        # Japanese kana and plain English are left alone.
        self.assertEqual(norm.normalize("これはテストです。")["text"], "これはテストです。")
        self.assertEqual(norm.normalize("Hello 世界")["text"], "Hello 世界")


class PronTests(unittest.TestCase):
    def test_longest_match(self) -> None:
        pron = text_norm.PronMap({"银行": "银HANG2", "行长": "HANG2ZHANG3"})
        # 银行 is a prefix of a longer word: the rest is left alone.
        self.assertEqual(pron.apply("银行家")[0], "银HANG2家")
        self.assertEqual(pron.apply("那位行长")[0], "那位HANG2ZHANG3")
        self.assertEqual(pron.apply("银行和行长")[1], ["银行", "行长"])

    def test_single_pass_no_rescan(self) -> None:
        # A replacement is never scanned again, otherwise chained keys (甲->乙,
        # 乙->丙) would loop or depend on table order.
        pron = text_norm.PronMap({"甲": "乙", "乙": "丙"})
        self.assertEqual(pron.apply("甲乙")[0], "乙丙")

    def test_overlapping_keys_longest_wins(self) -> None:
        pron = text_norm.PronMap({"折": "ZHE2", "折腾": "ZHE1TENG5"})
        self.assertEqual(pron.apply("他在折腾")[0], "他在ZHE1TENG5")
        self.assertEqual(pron.apply("打折")[0], "打ZHE2")

    def test_disabled_and_object_entries(self) -> None:
        pron = text_norm.PronMap(
            {
                "便宜": {"say": "PIAN2YI5", "note": "pián"},
                "银行": {"say": "", "note": "disabled"},
                "假的": "  ",
            }
        )
        self.assertEqual(len(pron), 1)
        self.assertEqual(pron.apply("便宜又银行")[0], "PIAN2YI5又银行")

    def test_keys_normalised_to_simplified(self) -> None:
        # Table keys may be written in traditional script; the loader converts
        # them so they still match after the text is converted.
        with workdir() as tmp:
            t2s_path = os.path.join(tmp, "t2s.json")
            pron_path = os.path.join(tmp, "pronunciation.json")
            with open(os.path.join(HERE, "t2s.json"), "r", encoding="utf-8") as f:
                table = json.load(f)
            with open(t2s_path, "w", encoding="utf-8") as f:
                json.dump(table, f, ensure_ascii=False)
            with open(pron_path, "w", encoding="utf-8") as f:
                json.dump(
                    {"entries": {"銀行": "银HANG2", "長大": "长ZHANG3大"}}, f, ensure_ascii=False
                )
            norm = text_norm.TextNorm(tmp)
            norm.configure(
                {"convertTraditional": True, "t2sFile": "t2s.json", "pronunciationFile": "pronunciation.json"}
            )
            info = norm.normalize("他去銀行存錢，孩子也長大了。")
            self.assertEqual(info["text"], "他去银HANG2存钱，孩子也长ZHANG3大了。")
            # Hits report the normalised (simplified) key that matched.
            self.assertEqual(info["pron"], ["银行", "长大"])
            self.assertTrue(info["changed"])


class FileReloadTests(unittest.TestCase):
    def test_pronunciation_file_hot_reload(self) -> None:
        with workdir() as tmp:
            pron_path = os.path.join(tmp, "pronunciation.json")
            norm = text_norm.TextNorm(tmp)
            norm.configure({"convertTraditional": False, "t2sFile": "", "pronunciationFile": "pronunciation.json"})
            self.assertEqual(norm.normalize("银行")["text"], "银行")

            with open(pron_path, "w", encoding="utf-8") as f:
                json.dump({"entries": {"银行": "银HANG2"}}, f, ensure_ascii=False)
            # Force a different stamp even on a coarse filesystem clock.
            os.utime(pron_path, (1, 1))
            self.assertEqual(norm.normalize("银行")["text"], "银HANG2")

            with open(pron_path, "w", encoding="utf-8") as f:
                json.dump({"entries": {"银行": "银XING2"}}, f, ensure_ascii=False)
            os.utime(pron_path, (2, 2))
            self.assertEqual(norm.normalize("银行")["text"], "银XING2")
            self.assertGreaterEqual(norm.report()["pronunciationReloads"], 2)

    def test_broken_json_keeps_previous_table(self) -> None:
        with workdir() as tmp:
            pron_path = os.path.join(tmp, "pronunciation.json")
            with open(pron_path, "w", encoding="utf-8") as f:
                json.dump({"entries": {"银行": "银HANG2"}}, f, ensure_ascii=False)
            norm = text_norm.TextNorm(tmp)
            norm.configure({"convertTraditional": False, "t2sFile": "", "pronunciationFile": "pronunciation.json"})
            self.assertEqual(norm.normalize("银行")["text"], "银HANG2")

            with open(pron_path, "w", encoding="utf-8") as f:
                f.write("{ broken")
            os.utime(pron_path, (3, 3))
            self.assertEqual(norm.normalize("银行")["text"], "银HANG2")
            self.assertIn("bad json", norm.report()["pronunciationError"] or "")

    def test_missing_files_are_not_fatal(self) -> None:
        with workdir() as tmp:
            norm = text_norm.TextNorm(tmp)
            norm.configure({"convertTraditional": True, "t2sFile": "nope.json", "pronunciationFile": "nope2.json"})
            info = norm.normalize("繁體字")
            self.assertEqual(info["text"], "繁體字")
            self.assertFalse(info["changed"])
            report = norm.report()
            self.assertIn("not found", report["t2sError"])
            self.assertIsNotNone(report["pronunciationError"])


class ShippedTableTests(unittest.TestCase):
    """The shipped files together: traditional text + polyphones."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.norm = text_norm.TextNorm(HERE)
        cls.norm.configure(
            {
                "convertTraditional": True,
                "t2sFile": "t2s.json",
                "pronunciationFile": "pronunciation.json",
            }
        )
        cls.pron = load_table("pronunciation.json")["entries"]

    def test_shipped_pronunciation_file_loads(self) -> None:
        report = self.norm.report()
        self.assertIsNone(report["pronunciationError"])
        self.assertGreaterEqual(report["pronunciationEntries"], 40)

    def test_traditional_plus_polyphone(self) -> None:
        # 銀行 -> 银行 -> 银HANG2 : conversion first, then the word table.
        info = self.norm.normalize("他去年在銀行存了一大筆錢。")
        self.assertEqual(info["text"], "他去年在银HANG2存了一大笔钱。")
        self.assertEqual(info["pron"], ["银行"])

    def test_prepare_like_flow(self) -> None:
        # Text longer than the entry must keep the rest untouched.
        info = self.norm.normalize("這批貨物打折出售後他嚴重折本了，再也經不起折騰了。")
        self.assertEqual(info["text"], "这批货物打ZHE2出售后他严重SHE2本了，再也经不起ZHE1TENG5了。")

    def test_annotation_replaces_characters_one_for_one(self) -> None:
        # A value is the word rewritten in place: every character is either kept
        # (a Han character) or replaced by exactly one pinyin syllable. A count
        # mismatch means an annotation landed on the wrong character.
        for key, item in self.pron.items():
            say = item["say"] if isinstance(item, dict) else item
            if not say:
                continue
            hanzi = [c for c in say if "\u4e00" <= c <= "\u9fff"]
            syls = re.findall(r"[A-Z]+[1-5]", say)
            self.assertEqual(
                len(hanzi) + len(syls), len(key),
                "%r -> %r: %d 汉字 + %d 音节 != %d 字"
                % (key, say, len(hanzi), len(syls), len(key)),
            )

    def test_values_are_simplified(self) -> None:
        # The value is substituted *after* the character map, so any Han
        # character inside it must already be simplified.
        t2s = text_norm.T2SMap(load_table("t2s.json")["chars"], load_table("t2s.json")["phrases"])
        for key, item in self.pron.items():
            say = item["say"] if isinstance(item, dict) else item
            hanzi = "".join(c for c in say if "\u4e00" <= c <= "\u9fff")
            self.assertEqual(t2s.apply(hanzi)[0], hanzi, "%r -> %r is not simplified" % (key, say))

    def test_polyphones_keep_their_context(self) -> None:
        # Only the ambiguous characters are annotated; the rest stay Han so the
        # model still sees Chinese (and so the segment stays "zh").
        self.assertEqual(self.pron["银行"]["say"], "银HANG2")
        self.assertEqual(self.pron["重庆"]["say"], "CHONG2庆")
        self.assertEqual(self.pron["打折"]["say"], "打ZHE2")
        # Words whose every character is a polyphone may stay all-pinyin, but
        # they must be the exception: everything else keeps at least one Han.
        plain = [k for k, v in self.pron.items()
                 if not any("\u4e00" <= c <= "\u9fff" for c in (v["say"] if isinstance(v, dict) else v))]
        self.assertLessEqual(len(plain), 15, "整词注音太多: %r" % plain)
        self.assertNotIn("银行", plain)

    def test_pinyin_only_entry_still_uses_chinese_voice(self) -> None:
        # 银行 -> 银HANG2 keeps a Han character, so this is only about the raw
        # fallback: a segment that ends up pure pinyin is still Chinese.
        self.assertEqual(text_norm.language_for("银行", "YIN2HANG2"), "zh")
        self.assertEqual(text_norm.language_for("行長", "HANG2ZHANG3"), "zh")
        self.assertEqual(text_norm.language_for("Hello", "Hello"), "en")
        self.assertEqual(text_norm.language_for("こんにちは", "こんにちは"), "ja")
        info = self.norm.normalize("银行")
        self.assertTrue(text_norm.looks_chinese(info["text"]))
        self.assertEqual(text_norm.language_for("银行", info["text"]), "zh")


if __name__ == "__main__":
    unittest.main(verbosity=2)
