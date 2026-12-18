"""Exercise the shared drawing COM operations with offline stand-ins."""

import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from catia_mcp.batch import catia_drawing as batch
from catia_mcp.tools.drawing import DraftingTools


def test_interactive_creation_and_private_ownership_check():
    drawing = SimpleNamespace(
        Name="Existing.CATDrawing", Sheets=SimpleNamespace(ActiveSheet=Mock(Name="A"), Count=1),
        Close=Mock(),
    )
    docs = SimpleNamespace(Add=Mock(return_value=drawing), Count=1, Item=lambda _: drawing)
    tools = DraftingTools(Mock(documents=docs))
    assert drawing.Name in tools._new_drawing()
    with pytest.raises(RuntimeError, match="private"):
        with batch._private_document(docs, Path("drawing.CATDrawing"), create=True):
            pytest.fail("An existing drawing must never be used as a new private document")
    assert docs.Add.call_args_list == [call("Drawing"), call("Drawing")]
    drawing.Close.assert_not_called()


def test_interactive_views_retain_links_and_position_before_update():
    sheet, part, drawing = Mock(Name="A"), Mock(Name="P.CATPart"), Mock(Name="D.CATDrawing")
    drawing.Sheets.ActiveSheet = sheet
    conn = Mock()
    conn.app.ActiveDocument = drawing
    conn.documents.Count = 1
    conn.documents.Item.return_value = part
    tools = DraftingTools(conn)
    front, face = Mock(), Mock()
    sheet.Views.Add.side_effect = [front, face]
    positions = []
    front.GenerativeBehavior.Update.side_effect = lambda: positions.append((front.x, front.y))
    face.GenerativeBehavior.Update.side_effect = lambda: positions.append((face.x, face.y, face.Angle))
    tools._add_view({"plane": "yz"})
    assert front.GenerativeBehavior.Document is part
    front.GenerativeBehavior.DefineFrontView.assert_called_once_with(0, 1, 0, 0, 0, 1)
    front.Isolate.assert_not_called()
    with patch.object(tools, "_face_plane", return_value=[30, 50, 8, 1, 0, 0, 0, 0, 1]):
        tools._add_view({"face": "Face.1", "body_name": "B", "x": 40, "y": 60, "angle": 90})
    part.Activate.assert_called_once()
    drawing.Activate.assert_called_once()
    assert face.GenerativeBehavior.Document is part.Part.Bodies.Item.return_value
    face.GenerativeBehavior.SetProjectionPlane.assert_called_once_with(1, 0, 0, 0, 0, 1)
    face.GenerativeBehavior.DefineFrontView.assert_not_called()
    face.Isolate.assert_not_called()
    assert positions == [(300, 150), (40, 60, math.pi / 2)]


def test_batch_updates_then_isolates_four_first_angle_views():
    model, sheet = object(), Mock()
    sheet.GetPaperWidth.return_value = 420
    sheet.GetPaperHeight.return_value = 297
    views = [Mock(xAxisData=0, yAxisData=0) for _ in batch.VIEWS]
    sheet.Views.Count = 2
    sheet.Views.Add.side_effect = views
    for view in views:
        view.IsGenerative.side_effect = [True, False]
        view.GeometricElements.Count = 5
        view.Texts.Count = 0
    with patch.object(batch, "_box", return_value=(-80, 80, -40, 40)), patch.object(batch, "_frame"):
        scale, centers, counts = batch._build_views(None, sheet, model, {"paper_size": "A3"}, "P")
    assert sheet.ProjectionMethod == 0 and counts == [5] * 4
    for view, (name, _, axes), center in zip(views, batch.VIEWS, centers):
        assert view.GenerativeBehavior.Document is model
        behavior = call.GenerativeBehavior
        define = behavior.DefineIsometricView if name == "Isometric" else behavior.DefineFrontView
        view.assert_has_calls([
            define(*axes), behavior.Update(), call.IsGenerative(), call.Isolate(),
        ])
        assert view.Scale2 == scale and (view.xAxisData, view.yAxisData) == center
    sheet.Update.assert_called_once()
