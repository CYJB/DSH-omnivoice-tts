#!/usr/bin/env python3
"""Tests for speak.py's input handling: only .txt is read, everything else is refused.

No GPU, no bridge: this only exercises file -> text and the guards. Run with
    <venv>\\Scripts\\python.exe -X utf8 -m unittest test_speak_input -v
"""
from __future__ import annotations

import contextlib
import os
import shutil
import time
import unittest
import zipfile

import speak


@contextlib.contextmanager
def workdir():
    """Temp directory inside the workspace (the system temp dir is not writable)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_tmp_%d" % (time.time_ns() % 10**9))
    os.makedirs(path, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_fake_epub(path: str) -> None:
    """A file that *is* a zip (like a real epub) but keeps the .epub name."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", "<container/>")


class TextTests(unittest.TestCase):
    def test_reads_utf8_and_boms(self) -> None:
        with workdir() as tmp:
            plain = os.path.join(tmp, "a.txt")
            with open(plain, "wb") as f:
                f.write("第一章 开始\n夜色渐深。".encode("utf-8"))
            self.assertEqual(speak.read_input_text(plain), "第一章 开始\n夜色渐深。")

            # 记事本写出的 UTF-8 BOM / UTF-16 BOM 都不该把 BOM 念出来
            bom8 = os.path.join(tmp, "b.txt")
            with open(bom8, "wb") as f:
                f.write(b"\xef\xbb\xbf" + "带 BOM 的文本".encode("utf-8"))
            self.assertEqual(speak.read_input_text(bom8), "带 BOM 的文本")

            bom16 = os.path.join(tmp, "c.txt")
            with open(bom16, "wb") as f:
                f.write("UTF-16 的文本".encode("utf-16"))
            self.assertEqual(speak.read_input_text(bom16), "UTF-16 的文本")

    def test_empty_file_is_not_binary(self) -> None:
        with workdir() as tmp:
            path = os.path.join(tmp, "empty.txt")
            open(path, "wb").close()
            self.assertEqual(speak.read_input_text(path), "")

    def test_read_text_file_alias(self) -> None:
        with workdir() as tmp:
            path = os.path.join(tmp, "a.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write("正文")
            self.assertEqual(speak.read_text_file(path), "正文")


class RefusalTests(unittest.TestCase):
    def test_epub_is_refused_with_a_hint(self) -> None:
        """The actual bug: an .epub used to be read as text and spoken as zip noise."""
        with workdir() as tmp:
            path = os.path.join(tmp, "book.epub")
            make_fake_epub(path)
            with self.assertRaises(speak.TextInputError) as ctx:
                speak.read_input_text(path)
            message = str(ctx.exception)
            self.assertIn(".epub", message)
            self.assertIn("不能直接念", message)
            self.assertIn("calibre", message)  # 告诉用户怎么转成 txt

    def test_other_ebook_formats_are_refused(self) -> None:
        with workdir() as tmp:
            for ext in (".mobi", ".azw3", ".pdf"):
                path = os.path.join(tmp, "book" + ext)
                with open(path, "wb") as f:
                    f.write(b"%PDF-1.4" + b"\x00" * 32)
                with self.assertRaises(speak.TextInputError) as ctx:
                    speak.read_input_text(path)
                self.assertIn(ext, str(ctx.exception))
                self.assertIn("不能直接念", str(ctx.exception))

    def test_binary_zip_renamed_to_txt_is_refused(self) -> None:
        """Someone renames an epub to .txt: sniffing the bytes must catch it."""
        with workdir() as tmp:
            path = os.path.join(tmp, "books.txt")
            make_fake_epub(path)
            with self.assertRaises(speak.TextInputError) as ctx:
                speak.read_input_text(path)
            self.assertIn("二进制", str(ctx.exception))
            self.assertIn("解压", str(ctx.exception))

    def test_wav_is_refused(self) -> None:
        with workdir() as tmp:
            path = os.path.join(tmp, "voice.txt")
            with open(path, "wb") as f:
                f.write(b"RIFF" + b"\x00\x01\x02\x03" * 64)
            with self.assertRaises(speak.TextInputError):
                speak.read_input_text(path)


class DirectoryTests(unittest.TestCase):
    def test_collects_only_txt(self) -> None:
        with workdir() as tmp:
            for name in ("a-book.txt", "B-book.TXT", "notes.md"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                    f.write("正文")
            make_fake_epub(os.path.join(tmp, "c-book.epub"))
            with open(os.path.join(tmp, "image.jpg"), "wb") as f:
                f.write(b"\xff\xd8\xff\xe0")
            os.makedirs(os.path.join(tmp, "sub"), exist_ok=True)

            found = [os.path.basename(p) for p in speak.collect_txt_files(tmp)]
            self.assertEqual(found, ["a-book.txt", "B-book.TXT"])

    def test_ebook_files_only_reports_containers(self) -> None:
        with workdir() as tmp:
            make_fake_epub(os.path.join(tmp, "c-book.epub"))
            with open(os.path.join(tmp, "d-book.mobi"), "wb") as f:
                f.write(b"\x00" * 16)
            with open(os.path.join(tmp, "a-book.txt"), "w", encoding="utf-8") as f:
                f.write("正文")
            self.assertEqual(speak.ebook_files(tmp), ["c-book.epub", "d-book.mobi"])

    def test_xhtml_short_lines_survive_chunking(self) -> None:
        # 标题单独成行，切段后应自带句号（复用既有分段规则），不要和正文连读
        text = "第一章 开始\n夜色渐深，雨声越来越密。"
        pieces = speak.split_text_ex(text, 120)
        self.assertGreaterEqual(len(pieces), 2)
        self.assertEqual(pieces[0][0], "第一章 开始。")


if __name__ == "__main__":
    unittest.main(verbosity=2)
