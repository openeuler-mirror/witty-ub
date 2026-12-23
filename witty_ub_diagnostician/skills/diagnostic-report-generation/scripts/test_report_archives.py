import gzip
import io
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

import report_archives
import report_logs


class ReportArchivesTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "file_upload").mkdir()
        self.archive = self.root / "file_upload/demo.zip"
        self.payload = {"basic_info": {"kb_id": "kb", "trace_scope": {}}}
        self.record = b"2026-01-01T00:00:00 | E | src | ip | pid | t | cluster | data\n"
        self.row = dict(id="demo", file_path=str(self.archive))
        lookup = patch.object(report_logs, "_lookup", return_value=[self.row])
        lookup.start()
        self.addCleanup(lookup.stop)
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("pod/a.log", self.record)
            z.writestr("pod/b.log.gz", gzip.compress(self.record))
            z.writestr("pod/config.ini", "skip")

    def logs(self):
        return report_logs.resolve_logs(self.payload, self.root, None, "http://backend", {"t"})

    def test_external_zip(self):
        self.row["file_path"] = str(self.archive.rename(self.root / "demo.zip"))
        self.archive = Path(self.row["file_path"])
        with self.logs() as (path, audit):
            self.assertEqual(audit["log_ids"], ["demo"])
            self.assertEqual((path / "pod/a.log").read_bytes(), self.record)
            self.assertEqual(gzip.decompress((path / "pod/b.log.gz").read_bytes()), self.record)
            self.assertFalse((path / "pod/config.ini").exists())
        self.assertFalse(path.exists())
        self.assertTrue(self.archive.exists())

    def test_read_only_shared_preprocessing(self):
        cache = self.root / "report-logs/demo"
        (cache / "logs").mkdir(parents=True)
        (cache / "logs/mixed.txt_split_access.log").write_bytes(self.record)
        (cache / "revision").write_text("ready")
        with patch("report_archives.build_opener") as opener, patch.dict(os.environ, WITTY_DIR=str(self.root)):
            response = io.BytesIO(b'{"revision":"ready"}')
            response.status = 200
            opener.return_value.open.return_value = response
            with self.logs() as (path, _):
                self.assertNotEqual(path, cache / "logs")
                self.assertEqual((path / "mixed.txt_split_access.log").read_bytes(), self.record)
            self.assertFalse(path.exists())
            self.assertTrue((cache / "logs").exists())
            self.assertIn("local=1", opener.return_value.open.call_args.args[0])
            response = io.BytesIO(b'{"revision":"old"}')
            response.status = 200
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(ValueError, "不一致"):
                with self.logs():
                    pass

    def test_remote_preprocessed_stream_and_truncation(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            member = tarfile.TarInfo("pod/mixed.txt_split_runtime.log")
            member.size = len(self.record)
            tar.addfile(member, io.BytesIO(self.record))
        with patch("report_archives.build_opener") as opener, patch.dict(os.environ, WITTY_REMOTE_UPLOADS="1"):
            response = io.BytesIO(buf.getvalue())
            response.status = 200
            opener.return_value.open.return_value = response
            with self.logs() as (path, _):
                self.assertEqual((path / "pod/mixed.txt_split_runtime.log").read_bytes(), self.record)
            self.assertFalse(path.exists())
            self.assertEqual(opener.return_value.open.call_args.args[0],
                             "http://backend/case_library/report_logs/demo?kb_id=kb&local=0")
            short = io.BytesIO(buf.getvalue()[:-1])
            short.status = 200
            opener.return_value.open.return_value = short
            with self.assertRaises(ValueError):
                with self.logs():
                    pass

    def test_tar_scoped_to_trace(self):
        self.archive = self.root / "demo.tar.gz"
        self.row["file_path"] = str(self.archive)
        self.payload["basic_info"]["trace_scope"] = {"operation": "GET"}
        text = "".join(f"2026-01-01T00:00:00 | E | src | ip | pid | {t} | cluster | error\n"
                       for t in ["t", "other"])
        with tarfile.open(self.archive, "w:gz") as archive:
            member = tarfile.TarInfo("pod.log")
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text.encode()))
        with self.logs() as (path, _):
            self.assertEqual(next(path.rglob("*.log")).read_text(), text.splitlines(True)[0])

    def test_reject_unsafe_archive_names_and_empty_input(self):
        for name in ("../outside.log", "/absolute.log", "empty.txt"):
            with self.subTest(name=name):
                with zipfile.ZipFile(self.archive, "w") as z:
                    z.writestr(name, "data")
                with self.assertRaises(ValueError):
                    report_archives.extract(self.archive, self.root / "extract")
                self.assertFalse((self.root / "outside.log").exists())
