#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手机路径与命名的纯函数测试（不依赖真机）。"""

import unittest
from pathlib import Path

import phone_source as phone


class PhonePathTests(unittest.TestCase):
    def test_prefix_helpers(self):
        self.assertTrue(phone.is_phone_path("手机:/sdcard/a"))
        self.assertFalse(phone.is_phone_path(r"A:\novel"))
        self.assertEqual(phone.remote_of("手机:/sdcard/我的文件"), "/sdcard/我的文件")
        self.assertEqual(phone.phone_path("/sdcard/a.txt"), "手机:/sdcard/a.txt")

    def test_parent_and_join(self):
        self.assertEqual(phone.parent_of("/sdcard/我的文件/书"), "/sdcard/我的文件")
        self.assertEqual(phone.parent_of("/sdcard"), "/")
        self.assertEqual(phone.join_remote("/sdcard", "Download"), "/sdcard/Download")
        self.assertEqual(phone.join_remote("/", "sdcard"), "/sdcard")

    def test_folder_label(self):
        self.assertEqual(phone.folder_label("/sdcard/我的文件/"), "我的文件")
        self.assertEqual(phone.folder_label("/"), "手机存储")

    def test_normalize_dir(self):
        self.assertEqual(phone.normalize_dir(""), "/sdcard")
        self.assertEqual(phone.normalize_dir("/"), "/sdcard")
        self.assertEqual(phone.normalize_dir("/system"), "/sdcard")
        self.assertEqual(phone.normalize_dir("/storage/emulated/0/Download"),
                         "/sdcard/Download")
        self.assertEqual(phone.normalize_dir("/storage/self/primary/我的文件"),
                         "/sdcard/我的文件")
        self.assertEqual(phone.normalize_dir("/sdcard/../sdcard/DCIM"), "/sdcard/DCIM")
        self.assertEqual(phone.normalize_dir("sdcard/Download"), "/sdcard/Download")

    def test_display_label(self):
        self.assertEqual(phone.display_label("/sdcard"), "内部存储")
        self.assertEqual(phone.display_label("/sdcard/Download/"), "下载")
        self.assertEqual(phone.display_label("/sdcard/别的地方"), "")

    def test_chinese_folders_sort_first(self):
        ordered = sorted(["Alarms", "我的文件", "Download", "下载"], key=phone._name_key)
        self.assertEqual(ordered, ["下载", "我的文件", "Alarms", "Download"])


class SafeNameTests(unittest.TestCase):
    def test_replaces_windows_illegal_chars(self):
        self.assertEqual(phone.safe_name('a:b?c*d"e'), "a_b_c_d_e")
        self.assertEqual(phone.safe_name("正常名字.txt"), "正常名字.txt")
        self.assertEqual(phone.safe_name("..."), "未命名")

    def test_unique_local(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            target = folder / "a.txt"
            self.assertEqual(phone._unique_local(target), target)
            target.write_text("x", encoding="utf-8")
            self.assertEqual(phone._unique_local(target), folder / "a (2).txt")


if __name__ == "__main__":
    unittest.main()
