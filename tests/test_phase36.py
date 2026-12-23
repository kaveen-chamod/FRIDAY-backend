import asyncio
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch, AsyncMock

from docx import Document
from openpyxl import Workbook
from PyPDF2 import PdfWriter
from PyPDF2.generic import DictionaryObject,NameObject,DecodedStreamObject
from app import private_memory
from app.digital_workspace import Workspace
from memory.private_context import Vault


class WorkspaceTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/"workspace"
        self.root.mkdir()
        self.store=Vault(Path(tmp.name)/"private")
        self.now=100
        self.ws=Workspace(self.root,self.store,lambda:self.now)

    def file(self,path,content):
        p=self.root/path
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(content,encoding="utf-8")
        return p

    def ask(self,command):
        return self.ws.answer("workspace "+command)

    def stage(self,command):
        reply=self.ask(command)
        self.assertIn("workspace approve",reply)
        return re.search("approve ([a-f0-9]{12})",reply)[1]

    def test_init(self):
        self.ws=Workspace(self.root/"new",self.store)
        self.assertIn("ready",self.ask("init"))
        self.assertTrue((self.root/"new").is_dir())

    def test_search(self):
        self.file("Alpha Budget.txt","blue lake")
        self.file("Q4/Other.md","Alpha Budget")
        self.file("config/private.txt","Alpha Budget")
        result=self.ask("find alpha budget")
        self.assertLess(result.index("Alpha Budget.txt"),result.index("Q4/Other.md"))
        self.assertNotIn("private",result)
        self.assertIn("Other.md",self.ask("find othr"))

    def test_docx(self):
        doc=Document()
        doc.add_heading("Annual update",0)
        doc.add_table(rows=1,cols=1).cell(0,0).text="Target 450"
        doc.save(self.root/"draft.docx")
        self.assertIn("Target 450",self.ask("summary draft.docx"))

    def test_xlsx(self):
        wb=Workbook()
        wb.active.title="Tasks"
        wb.active.append(["Item","Quantity"])
        wb.active.append(["Book",15,"=100+5"])
        wb.create_sheet("Hidden").sheet_state="hidden"
        wb.save(self.root/"sample.xlsx")
        wb.close()
        result=self.ask("summary sample.xlsx")
        self.assertIn("Book",result)
        self.assertIn("15",result)
        self.assertNotIn("Hidden",result)
        self.assertNotIn("100+5",result)

    def test_pdf(self):
        writer=PdfWriter()
        writer.add_blank_page(width=300,height=300)
        page=writer.pages[0]
        font=DictionaryObject({NameObject("/Type"):NameObject("/Font"),NameObject("/Subtype"):NameObject("/Type1"),
                               NameObject("/BaseFont"):NameObject("/Helvetica")})
        page[NameObject("/Resources")]=DictionaryObject({NameObject("/Font"):DictionaryObject({NameObject("/F1"):font})})
        stream=DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 240 Td (Quarterly report) Tj ET")
        page[NameObject("/Contents")]=stream
        with (self.root/"demo.pdf").open("wb") as f:
            writer.write(f)
        self.assertIn("Quarterly report",self.ask("summary demo.pdf"))

    def test_blank_pdf(self):
        writer=PdfWriter()
        writer.add_blank_page(width=300,height=300)
        with (self.root/"empty.pdf").open("wb") as f:
            writer.write(f)
        self.assertIn("No readable text",self.ask("summary empty.pdf"))

    def test_compare(self):
        self.file("A.txt","Team plans 20 units")
        self.file("B.csv","Team,production,40")
        self.file("C.md","Team ordered 15")
        result=self.ask("compare A.txt | B.csv | C.md")
        for word in ("team","plans","40","ordered"):
            self.assertIn(word,result)

    def test_duplicate(self):
        self.file("x.txt","same")
        self.file("a/b.txt","same")
        self.file("c.txt","diff")
        result=self.ask("duplicates")
        self.assertIn("Identical groups · 1",result)
        self.assertNotIn("c.txt",result)
        self.assertTrue((self.root/"x.txt").exists())

    def test_structure(self):
        self.file("demo/package.json",'{"dependencies":{"react":"1.0"},"scripts":{"start":"never execute"}}')
        self.file("demo/main.py","raise AssertionError()")
        self.file("demo/node_modules/main.js","throw 'error'")
        result=self.ask("project demo")
        self.assertIn("main.py",result)
        self.assertIn("package.json",result)
        self.assertIn("react",result)
        self.assertNotIn("never execute",result)
        self.assertNotIn("main.js",result)

    def test_reversible_organization(self):
        p=self.file("notes.txt","data")
        key=self.stage("organize")
        self.assertTrue(p.exists())
        self.assertIn("done",self.ask("approve "+key))
        self.assertFalse(p.exists())
        self.ws=Workspace(self.root,self.store)
        self.assertIn("undone",self.ask("undo "+key))
        self.assertEqual(p.read_text(),"data")
        self.assertIn("undone",self.ask("approve "+key))
        self.assertTrue(p.exists())

    def test_stale_and_collision(self):
        p=self.file("a.txt","original")
        key=self.stage("organize")
        p.write_text("changed")
        self.assertIn("blocked",self.ask("approve "+key))
        p.write_text("original")
        target=self.file("Text/a.txt","protected")
        self.assertIn("blocked",self.ask("approve "+key))
        self.assertEqual(target.read_text(),"protected")
        self.assertTrue(p.exists())

    def test_modified_undo(self):
        p=self.file("a.txt","original")
        key=self.stage("organize")
        self.ask("approve "+key)
        self.file("Text/a.txt","edited")
        self.assertIn("blocked",self.ask("undo "+key))
        self.assertFalse(p.exists())

    def test_expired_and_cancelled(self):
        p=self.file("unchanged.txt","yes")
        key=self.stage("organize")
        self.now+=300
        self.assertIn("expired",self.ask("approve "+key))
        key=self.stage("organize")
        self.ask("cancel "+key)
        self.assertIn("cancelled",self.ask("approve "+key))
        self.assertTrue(p.exists())

    def test_word_report(self):
        self.file("data.csv","Item,Qty\nChairs,9")
        self.file("memo.md","Chairs 10")
        key=self.stage("report data.csv | memo.md")
        self.assertIn("done",self.ask("approve "+key))
        doc=self.root/"Reports"/f"Friday-{key}.docx"
        self.assertIn("Comparison",[p.text for p in Document(doc).paragraphs])
        self.assertIn("undone",self.ask("undo "+key))
        self.assertTrue((self.root/"Undone"/doc.name).exists())

    def test_guard(self):
        self.file("credentials.txt","hidden")
        self.file("bad.pdf","invalid")
        self.file("sample.py","print(0)")
        for path in ("../outside.txt","C:/x.txt","x.txt:ads","credentials.txt","bad.pdf","sample.py"):
            self.assertIn("blocked",self.ask("summary "+path))
        self.assertNotIn("credentials",self.ask("list"))

    def test_hardlink(self):
        p=self.file("public.txt","private")
        os.link(p,self.root/"other.txt")
        self.assertIn("blocked",self.ask("summary public.txt"))

    def test_recover_interrupted_move(self):
        self.file("a.txt","one")
        self.file("b.txt","two")
        key=self.stage("organize")
        original=self.ws.move
        def move(src,*args):
            if src=="b.txt":
                raise OSError()
            original(src,*args)
        with patch.object(self.ws,"move",side_effect=move):
            self.assertIn("blocked",self.ask("approve "+key))
        self.assertIn("partial",self.ask("history"))
        self.assertIn("undone",self.ask("undo "+key))
        self.assertEqual((self.root/"a.txt").read_text(),"one")
        self.assertEqual((self.root/"b.txt").read_text(),"two")

    def test_owner_and_route(self):
        self.assertTrue(private_memory.command("Friday, workspace find contract"))
        self.assertFalse(private_memory.command("workspaceX list"))
        with patch("app.digital_workspace.reply",new_callable=AsyncMock,return_value="ok") as reply, \
                patch("app.access_control.get_configured_telegram_owner_id",return_value=12):
            result=asyncio.run(private_memory.telegram(SimpleNamespace(),None,13,"workspace list"))
            self.assertIn("Private owner",result)
            reply.assert_not_called()
            self.assertEqual("ok",asyncio.run(private_memory.chat_answer("workspace list",("web","a"),"web")))
