"""Exercise CATIA ownership, layout and PDF selection without Windows COM."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from catia_mcp.batch.catia_drawing import _layout, _pdf_page, _private_document, run_drawing_job


class Document:
    def __init__(self, path):
        self.FullName, self.Name = str(path), path.name
        self.Saved = True
        self.Close = Mock()
        self.Activate = Mock()
        self.ExportData = Mock()


class DrawingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name).resolve()
        self.source = self.directory / "saved.CATDrawing"
        self.source.write_bytes(b"drawing")
        self.snapshot = self.directory / "input.CATDrawing"
        self.snapshot.write_bytes(self.source.read_bytes())
        self.items = [Document(self.source)]
        self.docs = SimpleNamespace(Count=1, Item=lambda i: self.items[i-1], Open=Mock())
        self.app = SimpleNamespace(Documents=self.docs, ActiveDocument=self.items[0])
        self.params = dict(catia_path=str(self.source), sheet_index=1, dpi=400)

    def run_export(self):
        return run_drawing_job(self.app, "catia_export_tif", self.params, self.directory)

    def test_reject_unsaved_or_differently_named_open_copy(self):
        original = self.items[0]
        original.Saved = False
        with self.assertRaisesRegex(ValueError, "unsaved"):
            self.run_export()
        original.Saved = True
        original.FullName = str(self.snapshot)
        with self.assertRaisesRegex(ValueError, "byte-identical"):
            self.run_export()
        original.Close.assert_not_called()
        original.ExportData.assert_not_called()
        self.docs.Open.assert_not_called()

    def test_changed_source_or_existing_output_stops_before_catia(self):
        self.snapshot.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.run_export()
        tif = self.directory / "drawing.tif"
        tif.write_bytes(b"existing")
        with self.assertRaisesRegex(ValueError, "fresh"):
            self.run_export()
        self.assertEqual(tif.read_bytes(), b"existing")
        self.items[0].ExportData.assert_not_called()

    def test_reuse_clean_document_without_closing_it_on_export_error(self):
        with patch("catia_mcp.batch.catia_drawing._export_pdf", side_effect=RuntimeError("export")) as export:
            with self.assertRaisesRegex(RuntimeError, "export"):
                self.run_export()
        export.assert_called_once_with(self.items[0], self.directory / "print.pdf", 1)
        self.items[0].Close.assert_not_called()
        self.docs.Open.assert_not_called()

    def test_open_alias_is_never_used_or_closed(self):
        self.docs.Open.return_value = self.items[0]
        with self.assertRaisesRegex(RuntimeError, "private"):
            with _private_document(self.docs, self.snapshot):
                self.fail("alias was accepted")
        self.items[0].Close.assert_not_called()

    def test_close_only_the_owned_clean_snapshot_on_failure_and_restore_focus(self):
        original = self.items[0]
        original.FullName = "other.CATPart"
        private = Document(self.snapshot)

        def open_file(path):
            self.items.append(private)
            self.docs.Count += 1
            self.app.ActiveDocument = private
            return private

        self.docs.Open.side_effect = open_file
        with patch("catia_mcp.batch.catia_drawing._export_pdf", side_effect=RuntimeError("export")):
            with self.assertRaisesRegex(RuntimeError, "export"):
                self.run_export()
        private.Close.assert_called_once()
        original.Close.assert_not_called()
        original.Activate.assert_called_once()

    def test_first_angle_alignment_ignores_model_origin(self):
        boxes = [(1000, 1080, -611, -561), (0, 35, 0, 50), (20, 100, 0, 35), (5, 110, 0, 90)]
        scale, centers = _layout(420, 297, boxes)
        self.assertEqual(scale, 1.)
        front, left, top, iso = centers
        self.assertEqual(front[0], top[0])
        self.assertEqual(front[1], left[1])
        self.assertGreater(left[0], front[0])
        self.assertGreater(front[1], top[1])
        self.assertEqual(iso, (left[0], top[1]))

    def test_split_pdf_uses_names_instead_of_directory_order(self):
        pdf = self.directory / "print.pdf"
        names = ["图纸.1", "B", "A"]
        for name in ("A", "图纸_1", "B"):
            pdf.with_name(f"print_{name}.pdf").touch()
        self.assertEqual(_pdf_page(pdf, names, 2), (pdf.with_name("print_B.pdf"), 1, 1))
        with self.assertRaisesRegex(RuntimeError, "uniquely"):
            _pdf_page(pdf, ["图纸.1", "图纸_1", "A"], 2)
        with self.assertRaisesRegex(RuntimeError, "uniquely"):
            _pdf_page(pdf, names + ["missing"], 3)

    def test_single_pdf_retains_sheet_index_and_page_count(self):
        pdf = self.directory / "print.pdf"
        pdf.touch()
        self.assertEqual(_pdf_page(pdf, ["A", "B"], 2), (pdf, 2, 2))
