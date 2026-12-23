"""Synthetic messages and ticks only. No live API calls."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

if __package__:
    from .test_replay import WAIT, MANIFEST, msg, tick, pair
    from .history_import import events
    from .replay import Replay, tick_digest
    from .paper_service import PaperMonitor
else:
    from test_replay import WAIT, MANIFEST, msg, tick, pair
    from history_import import events
    from replay import Replay, tick_digest
    from paper_service import PaperMonitor


class Decisions(unittest.TestCase):
    def sim(self, rows, message_only=False):
        s = Replay(events(rows), ticks=[tick(0),tick(2,103)],
                   mode="message" if message_only else "full",
                   manifest=MANIFEST, provenance="synthetic")
        self.addCleanup(s.close)
        s.run()
        return s

    def test_explicit_signal(self):
        s = self.sim([msg(1,0),msg(2,1,"Signal #1 ACTIVATED"),msg(3,2,"#1 Close now")])
        self.assertEqual(s.report()["wins"],1)

    def test_two_same_symbol(self):
        s = self.sim(pair()+pair(3)+[msg(5,2,"#3 GOLD close now")])
        self.assertEqual(len(s.market.positions),1)
        self.assertEqual(s.market.results[0]["root"],s.ids["3"])
        self.assertIn(s.ids["1"],s.market.positions)

    def test_ambiguous_same_symbol(self):
        s = self.sim(pair()+pair(3)+[msg(5,2,"GOLD close now")])
        self.assertEqual(s.report()["review_reasons"],{"ambiguous_target":1})
        self.assertEqual(len(s.market.positions),2)
        self.assertEqual(len(s.market.uncertain),2)

    def test_alias_and_admin_command(self):
        for name in ("XAU/USD", "GOLD", "XAUUSD"):
            with self.subTest(name=name):
                s = self.sim(pair()+[msg(3,2,name+" BE ALL ENTRIES NOW")])
                self.assertEqual(s.book.portfolio.load(2,2).stop,101)
                self.assertEqual(s.report()["symbol_links"],1)

    def test_message_link_only(self):
        s = self.sim(pair()+[msg(3,2,"Move SL to 99",2)], True)
        self.assertEqual(s.report()["instructions_linked"],1)
        self.assertEqual(s.report()["simulated_trades"],0)

    def test_reference_conflicts(self):
        for text in ("#2 close now","EURJPY close now"):
            s = self.sim(pair()+[msg(3,2,text,1)])
            self.assertEqual(s.report()["review_reasons"],{"reference_conflict":1})
            self.assertFalse(s.market.results)

    def test_no_parent_and_unknown_id(self):
        for text in ("close now", "#912 close now", "if price drops close now"):
            s = self.sim(pair()+[msg(3,2,text)])
            self.assertEqual(s.report()["owner_review"],1)
            self.assertFalse(s.market.results)

    def test_cancel_waiting(self):
        s = self.sim([msg(1,0), msg(2,1,"XAU/USD cancel"),msg(3,2,"ACTIVATED",1)])
        self.assertEqual(s.book.state(2),"cancelled")
        self.assertFalse(s.market.positions)

    def test_high_risk_scope(self):
        rows = [msg(1,0),msg(2,1,WAIT.replace("GOLD","EURJPY"))]
        s = self.sim(rows+[msg(3,2,"#1 HIGH RISK")],True)
        self.assertEqual([s.book.state(i) for i in (1,2)],["high_risk","waiting"])
        s = self.sim(rows+[msg(3,2,"HIGH RISK")],True)
        self.assertEqual([s.book.state(i) for i in (1,2)],["waiting","high_risk"])

    def test_chatter_and_claim(self):
        s = self.sim(pair()+[msg(3,2,"📊 GOLD SELL\nEntry: 100.25\n✅ +30 pips"),
                             msg(4,3,"Good morning killers 🔥❤️")])
        self.assertEqual(s.report()["informational"],1)
        self.assertEqual(s.report()["announcements"],1)
        self.assertFalse(s.market.results)

    def test_advice_never_executes(self):
        s = self.sim(pair()+[msg(3,2,"close this trade maybe",1)])
        self.assertEqual(s.report()["queue"][0]["suggestion"],"possible_close")
        self.assertFalse(s.market.results)

    def test_no_edit_activation(self):
        s = self.sim([msg(1,0),msg(2,1,"#1 ACTIVATED",edited_at=tick(2).at.isoformat())])
        self.assertFalse(s.market.positions)

    def test_forwarded_id(self):
        s = self.sim(pair()+[msg(3,2,"#1 close now",forwarded=True)])
        self.assertFalse(s.market.results)


class LocalPaper(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name)/"test.json"
        source.write_text(json.dumps(pair()))
        self.paper = PaperMonitor(source)
        self.ticks, self.manifest = self.paper.inputs

    def run_paper(self, ticks, **options):
        self.ticks.write_text("\n".join(json.dumps(t.row) for t in ticks))
        meta = dict(MANIFEST, ticks_sha256=tick_digest(ticks))
        meta.update(options)
        self.manifest.write_text(json.dumps(meta))
        self.paper.update(2)
        return json.loads(self.paper.output.read_text())

    def test_waiting(self):
        self.paper.update(2)
        self.assertEqual(json.loads(self.paper.output.read_text())["status"],"waiting_for_verified_ticks")

    def test_valid_fixture(self):
        r = self.run_paper([tick(0),tick(2,105)])
        self.assertEqual(r["wins"],1)
        self.assertFalse(r["execution_enabled"])

    def test_unverified(self):
        r = self.run_paper([tick(0)],verified_utc=False)
        self.assertEqual(r["status"],"unverified_market")
        self.assertNotIn("wins",r)

    def test_digest_mismatch(self):
        self.assertEqual(self.run_paper([tick(0)],ticks_sha256="bad")["status"],"invalid_tick_archive")

    def test_duplicate(self):
        self.assertEqual(self.run_paper([tick(0),tick(0)])["status"],"invalid_tick_archive")

    def test_bad_data_replaces_success(self):
        self.run_paper([tick(0),tick(2,105)])
        self.manifest.write_text("bad")
        self.paper.update(3)
        self.assertEqual(json.loads(self.paper.output.read_text())["status"],"blocked")
