"""Mac 端设备资料扫描测试，仅使用当前 worktree 内的临时目录。"""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import local_scan


DLP = bytes.fromhex("e0a891e7d8f205ac0002000000100000")


class LocalScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "设备资料"
        self.root.mkdir()

    def write(self, rel, data=b"content"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_sorted_manifest_and_streaming(self):
        payload = b"a" * (1024 * 1024) + b"b"
        names = ["机型/3_SOP/资料 1.PDF", "A/文档.docx", "A.pdf"]
        for name in names:
            self.write(name, payload)
        items, _, errors = local_scan.scan(self.root, {})
        self.assertEqual(errors, [])
        self.assertEqual(items, [
            {"rel": rel, "sha": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
            for rel in sorted(names)
        ])
        with local_scan.open_source(self.root, items[-1]) as stream:
            self.assertEqual(stream.read(), payload)

    def test_file_filters(self):
        circuit = "S207DS307E Electrical Circuit Diagram Rev. 1.0 (Volume 1 of 5)"
        keep = ["s.md", "r.txt", "x.doc", "x.docx", "a.xls", "a.XLSX", circuit + "-已融合.pdf"]
        for rel in keep + [
            ".private/doc.md", "~$open.docx", ".hidden.txt", "［Driver］/说明.pdf",
            "drivers/a.pdf", "S307E-RF-ELCIRC-R10-B1-4.pdf", circuit + ".pdf",
            "SE306(FSE &Training+Manual).PDF", "v.mp4", "slides.pptx", "file.csv",
            "有密码的资料.pdf", "credentials/private.txt", "PASSWORD.docx",
        ]:
            self.write(rel)
        os.mkfifo(self.root / "pipe.txt")
        items, _, errors = local_scan.scan(self.root, {})
        self.assertEqual(errors, [])
        self.assertEqual([i["rel"] for i in items], sorted(keep))

    def test_history_excluded_at_every_depth_and_on_reopen(self):
        rel = "项目/_历史版本/子目录/旧记录.xlsx"
        file = self.write(rel)
        self.write("_历史版本/旧资料.pdf")
        self.assertFalse(local_scan.valid_rel(rel))
        self.assertEqual(local_scan.scan(self.root, {}), ([], {}, []))
        self.assertEqual(local_scan.scan(file.parent, {}), ([], {}, []))
        self.assertEqual(list(local_scan.iter_xlsx(file.parent, [])), [])
        with self.assertRaises(ValueError):
            with local_scan.open_source(self.root, {"rel": rel, "size": file.stat().st_size}):
                self.fail("旧版不应重新打开")

    def test_exact_dlp_header_even_with_preexisting_cache(self):
        encrypted = self.write("资料.pdf", DLP + b"payload")
        self.write("记录.xlsx", DLP)
        old_cache = {"资料.pdf": {"sha": "0" * 64, "stamp": local_scan._stamp(encrypted.stat())}}
        with patch.object(local_scan, "_digest", side_effect=AssertionError("加密件不应计算指纹")):
            self.assertEqual(local_scan.scan(self.root, old_cache), ([], {}, []))
        for name, content in (("短前缀.md", DLP[:-1]), ("末位不同.doc", DLP[:-1] + b"x"),
                              ("非开头.txt", b"x" + DLP)):
            self.write(name, content)
        items, _, errors = local_scan.scan(self.root, {})
        self.assertEqual(errors, [])
        self.assertEqual({x["rel"] for x in items}, {"短前缀.md", "末位不同.doc", "非开头.txt"})

    def test_xlsx_scan_only_reads_header_and_rechecks_before_open(self):
        name = "_同事调试履历原件池/记录.XLSX"
        payload = b"PK" + b"x" * 64
        file = self.write(name, payload)
        self.write("其他.pdf")
        self.write("旧表.xls")
        self.write("~$临时.xlsx")
        self.write("_历史版本/旧表.xlsx")
        self.write("项目/加密.xlsx", DLP)
        (self.root / "链接.xlsx").symlink_to(file)
        errors = []
        with patch.object(local_scan, "_digest", side_effect=AssertionError("不应对整表做哈希")), \
                patch.object(os, "pread", wraps=os.pread) as pread:
            items = list(local_scan.iter_xlsx(self.root, errors))
            self.assertEqual([c.args[1:] for c in pread.call_args_list], [(16, 0), (16, 0)])
        self.assertEqual(errors, [])
        self.assertEqual(items, [{"rel": name, "size": len(payload)}])
        with local_scan.open_source(self.root, items[0]) as stream:
            self.assertEqual(stream.read(), payload)
        file.write_bytes(DLP + payload[len(DLP):])
        with self.assertRaisesRegex(OSError, "DLP"):
            with local_scan.open_source(self.root, items[0]):
                self.fail("扫描后才变成加密件也不能传输")

    def test_abort_if_source_replaced_during_parse(self):
        file = self.write("项目/记录.xlsx")
        item = next(local_scan.iter_xlsx(self.root, []))
        with self.assertRaisesRegex(OSError, "读取期间文件已变化"):
            with local_scan.open_source(self.root, item) as stream:
                stream.read()
                self.write("new.tmp", b"changed").replace(file)

    def test_cache_reuse_rehash_update_and_removal(self):
        file = self.write("s.md", b"before")
        original = file.stat()
        items, cache, _ = local_scan.scan(self.root, {})
        cache = json.loads(json.dumps(cache))
        with patch.object(local_scan, "_digest", wraps=local_scan._digest) as digest:
            self.assertEqual(local_scan.scan(self.root, cache)[0], items)
            digest.assert_not_called()
            local_scan.scan(self.root, cache, rehash=True)
            digest.assert_called_once()
        # 替换文件，即使大小和修改时间相同也应重新计算指纹。
        self.write("new.tmp", b"after!").replace(file)
        os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
        changed, cache, _ = local_scan.scan(self.root, cache)
        self.assertEqual(changed[0]["sha"], hashlib.sha256(b"after!").hexdigest())
        file.unlink()
        self.assertEqual(local_scan.scan(self.root, cache), ([], {}, []))

    def test_unstable_and_empty_files_retry(self):
        self.write("empty.txt", b"")
        changing = self.write("busy.pdf")
        self.write("ok.md")
        source = local_scan._source

        def replace_during_read(folder, name, size):
            if name == changing.name:
                self.write("new.tmp", b"changed").replace(changing)
            return source(folder, name, size)

        with patch.object(local_scan, "_source", side_effect=replace_during_read):
            items, cache, errors = local_scan.scan(self.root, {})
        self.assertEqual([i["rel"] for i in items], ["ok.md"])
        self.assertEqual(list(cache), ["ok.md"])
        self.assertEqual(len(errors), 2)
        self.write("empty.txt", b"ready")
        self.assertEqual(len(local_scan.scan(self.root, cache)[0]), 3)

    def test_reject_symlinks_and_path_escape_at_upload(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "a.pdf").write_bytes(b"private")
        (self.root / "alias").symlink_to(outside)
        (self.root / "link.pdf").symlink_to(outside / "a.pdf")
        self.write("folder/a.pdf")
        items, _, _ = local_scan.scan(self.root, {})
        self.assertEqual([i["rel"] for i in items], ["folder/a.pdf"])
        (self.root / "folder").rename(self.root / "moved")
        (self.root / "folder").symlink_to(outside)
        for rel in ("folder/a.pdf", "link.pdf", "../outside/a.pdf", str(outside / "a.pdf")):
            with self.subTest(rel=rel), self.assertRaises((OSError, ValueError)):
                with local_scan.open_source(self.root, dict(items[0], rel=rel)):
                    self.fail("不应打开目录外文件")
        for root in (self.root / "absent", self.root / "alias"):
            with self.subTest(root=root), self.assertRaises(OSError):
                local_scan.scan(root, {})

    def test_reject_changed_size_or_fifo_at_upload(self):
        file = self.write("s.txt")
        item = local_scan.scan(self.root, {})[0][0]
        file.write_bytes(b"modified")
        for kind in ("different size", "fifo"):
            if kind == "fifo":
                file.unlink()
                os.mkfifo(file)
            with self.subTest(kind=kind), self.assertRaises(OSError):
                with local_scan.open_source(self.root, item):
                    self.fail("不应传输变动文件或管道")
