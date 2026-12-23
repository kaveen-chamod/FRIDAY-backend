import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

if __package__:
    from .performance import stats,day,breakdown
else:
    from performance import stats,day,breakdown


class Performance(TestCase):
    def test_gross_separate_from_net(self):
        trades=[dict(method="direct",symbol="GOLD",net_usd=n,gross_usd=g)
                for n,g in [(4,5),(-3,-2)]]
        t=breakdown(trades)["total"]
        self.assertEqual((t["gross_profit_usd"],t["gross_loss_usd"],t["net_usd"]),(5,-2,1))
        trades[0].pop("gross_usd")
        self.assertNotIn("gross_profit_usd",breakdown(trades)["total"])

    def test_curve(self):
        data=stats([dict(net_usd=v) for v in (4,-3,0,-2,1)])
        self.assertEqual(data["closed_drawdown_usd"],5)
        self.assertEqual(data["win_rate_pct"],40)
        self.assertEqual(data["break_even"],1)
        self.assertEqual(data["net_usd"],0)

    def test_midnight(self):
        self.assertEqual(day("2026-12-16T18:29:59+00:00"),"2026-12-16")
        self.assertEqual(day("2026-12-16T18:30:00+00:00"),"2026-12-17")

    def test_plugin(self):
        path=Path(__file__).resolve().parents[2]/"plugins"/"forex_report.py"
        spec=importlib.util.spec_from_file_location("fixture_report",path)
        plugin=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        with TemporaryDirectory() as folder:
            plugin.ROOT=Path(folder)
            data=dict(generated_utc="2020-01-01T00:00:00+00:00",all_time=dict(net_usd=4))
            report=plugin.ROOT/"demo-latest.json"
            report.write_text(json.dumps(data))
            self.assertIn("stale",plugin.run({}))
            now=datetime.now(timezone.utc)
            data.update(generated_utc=now.isoformat(),day_colombo=day(now.isoformat()))
            report.write_text(json.dumps(data))
            self.assertIn('"net_usd": 4',plugin.run({"period":"all_time"}))
            self.assertIn("unavailable",plugin.run({"period":"../other"}))
