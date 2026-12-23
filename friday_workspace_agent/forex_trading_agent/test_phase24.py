"""Offline mirror invariants. No credentials or network."""
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from forex_trading_agent import cloud_sync as sync,cloud_data as src

class Mirror(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=sync.queue(self.root,"unit")
        self.addCleanup(self.db.close)
        self.row=src.row("signals",1,{"status":"waiting"},datetime.now(timezone.utc))

    def test_dedup(self):
        sync.stage(self.db,[self.row,self.row])
        client=Mock()
        sync.flush(self.db,client)
        sync.stage(self.db,[self.row])
        sync.flush(self.db,client)
        client.push.assert_called_once_with([self.row])

    def test_outage_restart_and_edit(self):
        sync.stage(self.db,[self.row])
        client=Mock()
        client.push.side_effect=ConnectionError
        with self.assertRaises(ConnectionError):
            sync.flush(self.db,client)
        self.db.close()
        with closing(sync.queue(self.root,"unit")) as db:
            self.assertEqual(db.execute("select sum(pending) from mirror").fetchone()[0],1)
            edited=dict(self.row,body={"status":"cancelled"})
            sync.stage(db,[edited])
            client=Mock()
            sync.flush(db,client)
            client.push.assert_called_once_with([edited])

    def test_reconciliation(self):
        sync.stage(self.db,[self.row])
        client=Mock()
        sync.flush(self.db,client)
        client.call.return_value={}
        sync.reconcile(self.db,client)
        self.assertEqual(self.db.execute("select pending from mirror").fetchone()[0],1)

    def test_partial_rollback(self):
        with self.assertRaises(ValueError):
            sync.stage(self.db,[self.row,dict(self.row,body={"price":float('nan')})])
        self.assertEqual(self.db.execute("select count(*) from mirror").fetchone()[0],0)

    def test_bad_host(self):
        with self.assertRaises(ValueError):
            sync.Cloud({"SUPABASE_URL":"https://project.supabase.co.example.com"})

    def test_redaction(self):
        for s in ("OTP 123456","abc@example.com","+94 77 123 4567","API_HASH = x","https://t.me/secret"):
            self.assertNotIn(s,src.redact(s))
        self.assertIn("3456",src.redact("GOLD BUY 3456"))

    def test_no_naive_timestamp(self):
        with self.assertRaises(ValueError):
            src.row("signals",1,{},datetime(2026,1,1))
