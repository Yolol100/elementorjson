import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import plan_native_migration as m

def fixture():
    return {"version":"0.4","type":"page","title":"Synthetic","page_settings":[],
            "content":[{"id":"aaa0001","elType":"container","settings":{},"elements":[
                {"id":"aaa0002","elType":"widget","widgetType":"heading",
                 "settings":{"title":"Example & test","header_size":"h3"},"elements":[]},
                {"id":"aaa0003","elType":"widget","widgetType":"text-editor",
                 "settings":{"editor":"Plain paragraph"},"elements":[]}]}]}

class NativeMigration(unittest.TestCase):
    def test_content_candidate(self):
        report, markup, mapping = m.plan(fixture())
        self.assertEqual(report["status"],"CONTENT_CANDIDATE_ONLY")
        self.assertIn('<!-- wp:heading {"level":3} -->',markup)
        self.assertIn('Example &amp; test',markup)
        self.assertIn('<!-- wp:paragraph -->',markup)
        self.assertEqual(len(mapping),3)
        self.assertFalse(report["render_observed"])
        self.assertFalse(report["production_go"])
        self.assertEqual(report["editor_roundtrip"],"NOT_RUN")
        self.assertNotIn("Example",json.dumps(report))
    def test_block_on_loss(self):
        for change in (
            lambda d: d["content"][0]["settings"].update({"gap":20}),
            lambda d: d["content"][0]["elements"][0]["settings"].update({"align":"center"}),
            lambda d: d["content"][0]["elements"][1]["settings"].update({"editor":"<p>Rich</p>"}),
            lambda d: d["content"][0]["elements"][1]["settings"].update({"editor":"[shortcode]"}),
            lambda d: d["content"][0]["elements"][1]["settings"].update({"__dynamic__":{"editor":"unknown"}}),
            lambda d: d["content"][0]["elements"][1].update({"widgetType":"form"}),
            lambda d: d["content"][0].update({"styles":{}}),
            lambda d: d.update({"page_settings":{"hide_title":"yes"}}),
            lambda d: d.update({"version":"4.0"}),
            lambda d: d.update({"custom_fields":{"acf":1}}),
        ):
            d=fixture(); change(d)
            with self.subTest(d=d):
                report, markup, mapping=m.plan(d)
                self.assertEqual(report["status"],"MANUAL_MIGRATION_REQUIRED")
                self.assertIsNone(markup)
                self.assertEqual(mapping,[])
    def test_entity_ambiguity_and_title_preservation(self):
        for value in ("Example &amp; test", "Example &#38; test", "Example &copy; test", "\ud800"):
            d=fixture()
            d["content"][0]["elements"][0]["settings"]["title"]=value
            self.assertIsNone(m.plan(d)[1])
        d=fixture();d["title"]={"invalid":True}
        self.assertIsNone(m.plan(d)[1])
        d=fixture();d["title"]="Example &copy; title"
        self.assertIsNone(m.plan(d)[1])
    def test_invalid_layout_and_no_empty_candidate(self):
        d=fixture();d["content"][0]["elType"]="section"
        self.assertIsNone(m.plan(d)[1])
        d=fixture();d["content"][0]["elType"]="column"
        self.assertIsNone(m.plan(d)[1])
        d=fixture();d["content"][0]["elements"]=[]
        self.assertIsNone(m.plan(d)[1])
    def test_complete_topology(self):
        def layout(kind, identity, children):
            return {"id":identity,"elType":kind,"settings":{},"elements":children}
        d=fixture()
        d["content"]=d["content"][0]["elements"]
        self.assertIsNone(m.plan(d)[1]) # root widgets
        for parent, child in (("container","column"),("container","section"),
                              ("column","column"),("column","container"),("section","section")):
            d=fixture(); widgets=d["content"][0]["elements"]
            candidate=layout(parent,"aaa0001",[layout(child,"aaa0004",widgets)])
            if parent=="column":
                candidate=layout("section","aaa0005",[candidate])
            d["content"]=[candidate]
            self.assertIsNone(m.plan(d)[1],(parent,child))
        d=fixture(); widgets=d["content"][0]["elements"]
        d["content"]=[layout("section","aaa0001",[layout("column","aaa0004",widgets)])]
        self.assertEqual(m.plan(d)[0]["status"],"CONTENT_CANDIDATE_ONLY")
        d=fixture(); widgets=d["content"][0]["elements"]
        d["content"]=[layout("container","aaa0001",[layout("container","aaa0004",widgets)])]
        self.assertEqual(m.plan(d)[0]["status"],"CONTENT_CANDIDATE_ONLY")
    def test_private_source_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"repo";root.mkdir()
            source=root/"private.json";source.write_text(json.dumps(fixture()))
            with patch.object(m,"ROOT",root.resolve()),patch.dict(os.environ,{},clear=True),contextlib.redirect_stderr(io.StringIO()):
                with patch.object(m,"load_source",side_effect=AssertionError("read forbidden")):
                    self.assertEqual(m.main([str(source)]),2)
                if os.name=="posix":
                    alias=Path(tmp)/"alias.json";alias.symlink_to(source)
                    with self.assertRaises(m.Blocked):
                        m.outside_checkout(alias)
                    outside=Path(tmp)/"outside.json";outside.write_text("{}")
                    inside=root/"alias.json";inside.symlink_to(outside)
                    with self.assertRaises(m.Blocked):
                        m.outside_checkout(inside)
    def test_failed_write_leaves_no_candidate_or_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.json";source.write_text(json.dumps(fixture()))
            out=Path(tmp)/"candidate.json"
            def partial(payload,handle,**kwargs):
                handle.write("{")
                raise OSError("synthetic disk full")
            with patch.dict(os.environ,{},clear=True),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                with patch.object(m.json,"dump",side_effect=partial):
                    self.assertEqual(m.main([str(source),"--output",str(out),"--confirm-private-output"]),2)
                self.assertEqual(set(Path(tmp).iterdir()),{source})
                self.assertEqual(m.main([str(source),"--output",str(out),"--confirm-private-output"]),0)
                self.assertEqual(set(Path(tmp).iterdir()),{source,out})
    def test_atomic_publish_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/"candidate.json";out.write_text("existing")
            with self.assertRaises(FileExistsError):
                m.publish_candidate(out,{"new":True})
            self.assertEqual(out.read_text(),"existing")
            self.assertEqual(set(Path(tmp).iterdir()),{out})
    def test_duplicate_and_shape(self):
        with self.assertRaises(m.Blocked):m.load_source(b'{"x":1,"x":2}')
        with self.assertRaises(m.Blocked):m.load_source(b'{"x":NaN}')
        d=fixture();d["content"][0]["elements"][1]["id"]="aaa0002"
        with self.assertRaises(m.Blocked):m.plan(d)
        d=fixture();d["content"][0]["elements"]=None
        with self.assertRaises(m.Blocked):m.plan(d)
    def test_heading_default(self):
        d=fixture();d["content"][0]["elements"][0]["settings"]["header_size"]="h2"
        self.assertIn("<!-- wp:heading -->",m.plan(d)[1])
    def test_output_and_ci(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"source.json";source.write_text(json.dumps(fixture()))
            out=Path(tmp)/"candidate.json"
            with patch.dict(os.environ,{"CI":"true"}),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(m.main([str(source)]),2)
            with patch.dict(os.environ,{},clear=True),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(m.main([str(source),"--output",str(out)]),2)
                self.assertFalse(out.exists())
                self.assertEqual(m.main([str(source),"--output",str(out),"--confirm-private-output"]),0)
                self.assertTrue(out.exists())
                self.assertEqual(json.loads(out.read_text())["source_title"],"Synthetic")
                self.assertEqual(m.main([str(source),"--output",str(out),"--confirm-private-output"]),2)
