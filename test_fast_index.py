import unittest, tempfile, os
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import query_memory as q

class IndexTest(unittest.TestCase):
    def setUp(self):
        self.days=[{"workday":"2026-12-01","work_items":[{"project":"test","scope":s} for s in ("work","personal")]}]
        self.catalog=q.ProjectCatalog(self.days,{"projects":[{"project":"test","paths":["~/Desktop/My Folder"]}]})

    def test_paths(self):
        with tempfile.TemporaryDirectory() as t:
            for key in ["~/Desktop/My Folder",os.path.expanduser("~/Desktop/My Folder/")]:
                self.assertEqual(q.query_project_timeline(self.days,key,data_dir=t,catalog=self.catalog)["total_matches"],2)

    def test_one_pass_per_scope(self):
        with tempfile.TemporaryDirectory() as t, patch.object(q,"aggregate_projects",wraps=q.aggregate_projects) as agg:
            r=q.generate_memory_index(self.days,str(Path(t)/"index.md"))
            self.assertEqual((r["work_projects"],r["personal_projects"]),(1,1))
            self.assertEqual(agg.call_count,2)

    def test_parallel_publish(self):
        with tempfile.TemporaryDirectory() as t, ThreadPoolExecutor(5) as pool:
            p=Path(t)/"index.md"
            list(pool.map(lambda i:q.generate_memory_index(self.days,str(p)),range(12)))
            self.assertTrue(p.read_text().startswith("# MEMORY_INDEX"))
            self.assertEqual(list(Path(t).iterdir()),[p])
