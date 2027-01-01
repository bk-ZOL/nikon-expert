"""飞书现场工作日志按日期切块的离线回归测试。"""
import unittest

from scripts.feishu_client import parse_worklog


class WorklogParserTests(unittest.TestCase):
    def test_original_formats(self):
        for header, expected in [
            ("2026/08/5", "2026-08-05"),
            ("2026-08-03", "2026-08-03"),
            ("2026.8.3", "2026-08-03"),
            ("2026/10/03 苏州星钥光子 S207D（8632018）", "2026-10-03"),
            ("2026/8/5　现场记录", "2026-08-05"),
            ("2026-8-5\t现场记录", "2026-08-05"),
        ]:
            with self.subTest(header=header):
                self.assertEqual(parse_worklog(header), [{"date": expected, "text": header}])

    def test_pipe_titles(self):
        for header, expected in [
            ("2026/12/05｜苏州星钥光子 S207D（8632018）", "2026-12-05"),
            ("2026-11-06|现场记录", "2026-11-06"),
            ("2026/12/05 ｜ 现场记录", "2026-12-05"),
            ("2026.11.6　| 现场记录", "2026-11-06"),
        ]:
            with self.subTest(header=header):
                self.assertEqual(parse_worklog(header), [{"date": expected, "text": header}])

    def test_compact_dates(self):
        for suffix in ("", " 标题", "｜标题", "|标题", " ｜ 标题", " | 标题"):
            header = "20251011" + suffix
            with self.subTest(header=header):
                self.assertEqual(parse_worklog(header), [{"date": "2025-10-11", "text": header}])

    def test_invalid_dates_and_non_headers_stay_in_body(self):
        lines = [
            "86320180", "202510110", "20251011正文", "2026-11-061 标题",
            "19991231｜旧记录", "2100/1/1", "20261345", "20260230|错误日期",
            "2026/02/30", "2026/13/40", "2025.2.29", "20250001", "20250100",
            "复核 20251011｜记录", "上次检查 2026/10/03 苏州星钥光子",
        ]
        for line in lines:
            with self.subTest(line=line):
                text = f"2026/12/05\n{line}\n继续调试"
                self.assertEqual(parse_worklog(text), [{"date": "2026-12-05", "text": text}])

    def test_no_valid_header(self):
        self.assertEqual(parse_worklog("86320180\n20260230\n复核日期 2026-11-06"), [])

    def test_mixed_blocks_keep_order_and_full_text(self):
        first = "2026/12/05｜苏州星钥光子 S207D（8632018）\n校准完成\n\n  复测正常"
        second = "20251011\n鹏程现场记录"
        third = "2026-11-06｜现场调试\n记录机台号 86320180"
        content = f"工作日志\n　{first}\n\n{second}\n{third}\n"
        self.assertEqual(parse_worklog(content), [
            {"date": "2026-12-05", "text": first},
            {"date": "2025-10-11", "text": second},
            {"date": "2026-11-06", "text": third},
        ])

    def test_leap_day_keeps_separate_entries_on_same_date(self):
        content = "20240229｜早班\n2024/2/29|晚班"
        self.assertEqual(parse_worklog(content), [
            {"date": "2024-02-29", "text": "20240229｜早班"},
            {"date": "2024-02-29", "text": "2024/2/29|晚班"},
        ])


    def test_extra_title_separators(self):
        content = "\n".join([
            "2026/12/06·苏州星钥 1",
            "2026/12/07：苏州星钥 2",
            "2026/12/08:苏州星钥 3",
            "20261209：紧凑日期加冒号",
        ])
        days = parse_worklog(content)
        self.assertEqual([d["date"] for d in days], [
            "2026-12-06", "2026-12-07", "2026-12-08", "2026-12-09",
        ])

if __name__ == "__main__":
    unittest.main()
