import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import decisions
import multi_machine
import query_memory as query
import search_fts
import write_excel
from server import app as hub


class ConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.master = self.root / "summary_all_history.json"
        self.month = self.root / "months" / "summary_2026-12.json"
        self.day = {"workday": "2026-12-01", "work_items": [
            {"project": "demo", "scope": "work", "summary": "syntheticXYZ"}],
            "life_items": [{"topic": "syntheticXYZ", "summary": "syntheticXYZ"}]}

    def cli(self, *args):
        argv = ["query_memory.py", "--local", "--json", "--data-dir", str(self.root),
                "--remote-config", str(self.root / "no-remote.json"),
                "--index-output", str(self.root / "preview.md"), *args]
        output = io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(query, "load_config", return_value={}), redirect_stdout(output):
            query.main()
        return json.loads(output.getvalue())

    def test_existing_invalid_store_never_replaced(self):
        path = self.root / "decisions.json"
        for text in ('{"decisions":', '{}', '{"decisions": [null]}', '{"decisions": [[]]}',
                     '{"decisions":[],"version":"broken"}'):
            with self.subTest(text=text), redirect_stderr(io.StringIO()) as err:
                path.write_text(text)
                with self.assertRaises(SystemExit) as result:
                    self.cli("--global-decision", "new value")
                self.assertEqual(result.exception.code, 2)
                self.assertIn("decisions.json", err.getvalue())
                self.assertEqual(path.read_text(), text)

    def test_io_error_does_not_initialize_store(self):
        with patch("builtins.open", side_effect=PermissionError):
            with self.assertRaises(decisions.DecisionStoreError):
                decisions.load_decisions_store(self.root)

    def test_forget_then_live_does_not_certify_stale_index(self):
        write_excel.sync_json_indexes([self.day], self.root)
        item = decisions.add_decision(self.root, [], text="forgetXYZ", scope="global")
        self.assertEqual(len(self.cli("--keyword", "forgetXYZ")["decisions"]), 1)
        decisions.forget_decision(self.root, item["id"])
        search_fts.sync_live_to_fts(self.root, {"workday": "2026-12-02", "notes": [{"text": "hello"}]})
        self.assertEqual(search_fts.search(self.root, "forgetXYZ", auto_sync_structured=False), [])
        self.assertTrue(search_fts.ensure_structured_index(self.root))
        self.assertEqual(self.cli("--keyword", "forgetXYZ")["decisions"], [])

    def test_only_live_change_keeps_fast_path(self):
        write_excel.sync_json_indexes([self.day], self.root)
        search_fts.ensure_structured_index(self.root)
        live = {"workday": "2026-12-02", "notes": [{"text": "liveXYZ"}]}
        multi_machine.atomic_write_json(self.root / "live" / "live_2026-12-02.json", live)
        search_fts.sync_live_to_fts(self.root, live)
        self.assertFalse(search_fts.ensure_structured_index(self.root))
        self.assertTrue(search_fts.search(self.root, "liveXYZ"))

    def test_empty_date_filter_is_not_all_archive(self):
        write_excel.sync_json_indexes([self.day], self.root)
        hit = self.cli("--keyword", "syntheticXYZ", "--date", "2026-12-01")
        self.assertEqual(hit["search_mode"], "fts5")
        self.assertEqual({item["kind"] for item in hit["hits"]}, {"life_item", "work_item"})
        for flags in [("--date", "2026-12-10"), ("--from", "2026-12-02"), ("--to", "2026-11-30")]:
            with self.subTest(flags=flags):
                self.assertEqual(self.cli("--keyword", "syntheticXYZ", *flags)["hits"], [])

    def test_master_corruption_recovers_read_only(self):
        write_excel.sync_json_indexes([self.day], self.root)
        for damaged in ("{", "{}", '{"days": [null]}'):
            self.master.write_text(damaged)
            with redirect_stderr(io.StringIO()) as msg:
                self.assertEqual(query.load_all_days(self.root), [self.day])
            self.assertIn("[recovery]", msg.getvalue())
            with self.assertRaises(ValueError):
                write_excel.sync_json_indexes([{"workday": "2026-12-02"}], self.root)
            self.assertEqual(self.master.read_text(), damaged)
            self.assertEqual(query.read_summary_days(self.month), [self.day])
        self.month.unlink()
        with self.assertRaises(ValueError):
            query.load_all_days(self.root)

    def test_interrupted_replace_and_month_repair(self):
        write_excel.sync_json_indexes([self.day], self.root)
        changed = dict(self.day, headline="changed")
        original_replace = os.replace
        for path in (self.master, self.month):
            def interrupted(src, dst):
                if Path(dst) == path:
                    raise OSError("injected interruption")
                original_replace(src, dst)

            with patch.object(os, "replace", side_effect=interrupted), self.assertRaises(OSError):
                write_excel.sync_json_indexes([changed], self.root)
            expected = self.day if path == self.master else changed
            self.assertEqual(query.load_all_days(self.root), [expected])
            self.assertEqual(query.read_summary_days(self.month), [self.day])
            self.assertFalse(list(self.root.rglob("*.part")))
        write_excel.sync_json_indexes([{"workday": "2027-01-01"}], self.root)
        self.assertEqual(query.read_summary_days(self.month), [changed])
        self.assertEqual(query.load_all_days(self.root)[0], changed)

    def test_month_only_legacy_data_survives(self):
        multi_machine.atomic_write_json(self.month, [self.day])
        self.assertEqual(query.load_all_days(self.root), [self.day])
        write_excel.sync_json_indexes([{"workday": "2027-01-01"}], self.root)
        self.assertEqual(len(query.read_summary_days(self.master)), 2)

    def test_corrupt_store_does_not_replace_client_cache(self):
        state = hub.HubState(storage_root=str(self.root), read_token="", write_token="",
                             enable_auto_summarize=False)
        path = Path(state.data_dir) / "decisions.json"
        path.write_text("{")
        cls = hub.make_handler(state)
        handler = cls.__new__(cls)
        for endpoint in ("/api/v1/decisions", "/api/v1/bundle"):
            handler.path = endpoint
            with patch.object(handler, "_guard", return_value=True), patch.object(handler, "_send_json") as send:
                handler.do_GET()
                self.assertEqual(send.call_args.args[0], 409)
                self.assertEqual(send.call_args.args[1]["error"], "decision_store_invalid")
        self.assertEqual(path.read_text(), "{")
