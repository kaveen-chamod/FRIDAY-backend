import tempfile
import unittest
import json
from datetime import datetime,timezone,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from app.service_status import feed_state,task_state,snapshot


class ServiceStatus(unittest.TestCase):
    def test_lifecycle(self):
        t=Mock()
        t.done.return_value=t.cancelled.return_value=False
        self.assertEqual(task_state(t),"running")
        t.done.return_value=True
        t.exception.return_value=None
        self.assertEqual(task_state(t),"stopped")
        t.exception.return_value=RuntimeError("private")
        self.assertEqual(task_state(t),"failed")
        t.cancelled.return_value=True
        self.assertEqual(task_state(t),"cancelled")
        self.assertEqual(snapshot(SimpleNamespace())["Forex worker"],"unknown")

    def test_feed(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/"market.json"
            now=datetime.now(timezone.utc)
            self.assertEqual(feed_state(path,now),"unknown")
            for age,connected,block,expected in [(46,True,None,"stale"),(-6,True,None,"clock invalid"),
                (1,False,None,"disconnected"),(1,True,"bad","blocked"),(1,True,None,"fresh")]:
                path.write_text(json.dumps(dict(connected=connected,read_utc=(now-timedelta(seconds=age)).isoformat(),
                    calibration={"block":block},reconciliation={"block":None})))
                self.assertEqual(feed_state(path,now),expected)


class Endpoint(unittest.IsolatedAsyncioTestCase):
    async def test_status(self):
        from app.main import app
        from unittest.mock import patch
        import httpx
        with patch("app.main._API_TOKEN","service-status-test-token"):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as c:
                self.assertEqual((await c.get("/api/services/status")).status_code,401)
                res=await c.get("/api/services/status",headers={"Authorization":"Bearer service-status-test-token"})
                self.assertEqual(res.status_code,200)
                self.assertEqual(res.headers["cache-control"],"no-store")
                self.assertIn("MT5 snapshot",res.json())
