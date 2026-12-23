"""Synthetic cases only. No historical prices or broker calls."""
import json
from decimal import Decimal as D
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import unittest
from unittest.mock import patch

if __package__:
    from .history_import import events, load, instant
    from .replay import Replay, Tick, VirtualClock
    from .test_preview import BODY
else:
    from history_import import events, load, instant
    from replay import Replay, Tick, VirtualClock
    from test_preview import BODY

BASE = instant("2026-12-15T01:00:00Z")
WAIT = BODY.replace("LIMIT ACTIVATED", "LIMIT SETUP").replace("✅ ACTIVATED", "WAITING FOR ENTRY")
SPEC = dict(broker="GOLD", minimum=".01", maximum=50, step=".001", tick_size=".01",
            usd_per_tick_lot=1, round_trip_usd=0, max_spread=1, max_gap_s=5, approved=True, visible=True)
MANIFEST = dict(evidence="synthetic test only", verified_utc=True, ordered_complete_ticks=True,
                symbols={"XAUUSD": SPEC, "EURJPY": dict(SPEC, broker="EURJPY")})


class ResumeCLI(unittest.TestCase):
    def test_resume(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            source = root / "messages.json"
            source.write_text(json.dumps([msg(1, 0), msg(2, 1)]), encoding="utf-8")
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("replay.py")),
                   str(source), "--synthetic"]
            cp = root / "pause.json"
            subprocess.run(cmd + ["--step", "--checkpoint-out", str(cp)],
                           text=True, input="\nq\n", capture_output=True, check=True)
            self.assertEqual(json.loads(cp.read_text())["processed"], 1)
            resume = cmd + ["--resume", str(cp)]
            self.assertEqual(subprocess.check_output(resume), subprocess.check_output(cmd))
            bad = subprocess.run(resume + ["--lot", "0.10"], capture_output=True)
            self.assertIn(b"Checkpoint does not match", bad.stderr)


def stamp(n):
    return (BASE+timedelta(seconds=n)).isoformat()


def msg(mid, n, text=WAIT, parent=None, **extra):
    return dict(id=mid, timestamp=stamp(n), text=text, reply_to=parent, chat_id="test",
                from_id="admin", authorized=True) | extra


def tick(n, bid=100, pair="GOLD", **extra):
    return Tick.read(dict(timestamp=stamp(n), bid=bid, ask=bid+1, symbol=pair,
                          session_open=True) | extra)


def pair(mid=1, n=0):
    return [msg(mid,n), msg(mid+1,n+1,"ACTIVATED",mid)]


class ReplayCases(unittest.TestCase):
    def sim(self, rows=None, ticks=None, mode="full", manifest=MANIFEST, **kwargs):
        s = Replay(events(pair() if rows is None else rows), ticks=[tick(0)] if ticks is None else ticks,
                   manifest=manifest, mode=mode, provenance="synthetic", **kwargs)
        self.addCleanup(s.close)
        return s

    def test_message_only(self):
        s = self.sim(mode="message")
        self.assertEqual(s.run()["matched_activations"], 1)
        self.assertEqual(s.market.results, [])
        self.assertEqual(s.db.execute("PRAGMA database_list").fetchone()[2], "")

    def test_isolated_interpreter(self):
        code = """import sys
def guard(event,args):
    if event.startswith('socket.') or event == 'subprocess.Popen':
        raise RuntimeError(event)
    if event == 'import' and args[0].split('.')[0] in {'MetaTrader5','mt5_adapter','telegram','telethon','supabase','app','google','openai'}:
        raise RuntimeError('live import')
sys.addaudithook(guard)
from test_replay import *
s=Replay(events(pair()),ticks=[tick(0),tick(2,105)],mode='full',manifest=MANIFEST,provenance='synthetic')
assert s.run()['wins']==1
s.close()
"""
        subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).parent, check=True)

    def test_tp1_only(self):
        s = self.sim(ticks=[tick(0),tick(2,105),tick(3,110),tick(4,115)])
        r = s.run()
        self.assertEqual((r["wins"], r["tp1"], r["simulated_trades"]), (1,1,1))
        self.assertEqual(r["hypothetical_hits"], {"2":1,"3":1})
        self.assertFalse(s.book.portfolio.symbols())

    def test_multi_three_targets(self):
        s = self.sim(lot=".10", ticks=[tick(0), tick(2,105), tick(3,110), tick(4,115)])
        r = s.run()
        self.assertEqual([D(f["volume"]) for f in r["fills"]], [D(".025"),D(".060"),D(".015")])
        self.assertEqual((r["tp1"],r["tp2"],r["tp3"],r["tp4"],r["wins"]), (1,1,1,0,1))
        self.assertEqual(D(r["results"][0]["net"]), D("85"))
        self.assertFalse(s.book.portfolio.symbols())

    def test_multi_four_targets(self):
        setup = WAIT.replace("Status:", "TP 4: 120\nStatus:")
        s = self.sim([msg(1,0,setup),msg(2,1,"ACTIVATED",1)],
                     [tick(0),tick(2,115),tick(3,120)],lot="0.08")
        for _ in range(4):
            s.step()
        root = next(iter(s.market.positions))
        pos = s.book.portfolio.load(root,root)
        self.assertEqual(pos.stop,pos.entry)
        self.assertEqual(pos.legs,((4,D(".012")),))
        self.assertEqual(s.book.portfolio.combined(),0)
        self.assertEqual(s.report()["results"],[])
        r=s.run()
        self.assertEqual([f["reason"] for f in r["fills"]],["tp1","tp2","tp4"])

    def test_partial_then_break_even_with_fees(self):
        rules=dict(MANIFEST,symbols={"XAUUSD":dict(SPEC,round_trip_usd="0.2")})
        s=self.sim(lot=".10",ticks=[tick(0),tick(2,105),tick(3,105),tick(4,101)],manifest=rules)
        r=s.run()
        self.assertEqual([D(f["volume"]) for f in r["fills"]],[D(".025"),D(".075")])
        self.assertEqual(D(r["results"][0]["net"]),8)
        self.assertEqual(s.book.db.execute("SELECT count(*) FROM results").fetchone()[0],1)

    def test_partial_cancel(self):
        r=self.sim(pair()+[msg(3,3,"cancel",1)], [tick(0),tick(2,105)],lot=".10").run()
        self.assertEqual([f["reason"] for f in r["fills"]],["tp1","cancel"])
        self.assertEqual(D(r["fills"][-1]["volume"]),D(".075"))

    def test_sell_jump(self):
        setup=WAIT.replace("BUY","SELL").replace("90","120").replace("105","95").replace("110","90").replace("115","85")
        r=self.sim([msg(1,0,setup),msg(2,1,"ACTIVATED",1)], [tick(0),tick(2,83)], lot=".10").run()
        self.assertEqual([f["reason"] for f in r["fills"]],["tp1","tp2","tp3"])
        self.assertEqual(r["wins"],1)

    def test_incompatible_lot_no_fallback(self):
        for lot in (".02",".09",".101","51"):
            r=self.sim(lot=lot).run()
            self.assertEqual((r["simulated_trades"],r["fills"]),(0,[]))
        setup=WAIT.replace("TP 3: 115\n","")
        r=self.sim([msg(1,0,setup),msg(2,1,"ACTIVATED",1)],lot=".10").run()
        self.assertEqual(r["counters"]["out_skip_lot_plan"],1)

    def test_partial_restart(self):
        ticks=[tick(0),tick(2,105),tick(3,115)]
        s=self.sim(lot=".10",ticks=ticks)
        for _ in range(4):
            s.step()
        with self.assertRaises(ValueError):
            self.sim(ticks=ticks).restore(s.checkpoint())
        other=self.sim(lot=".10",ticks=ticks)
        other.restore(s.checkpoint())
        self.assertEqual(s.run(),other.run())

    def test_same_symbol_two_limit(self):
        s = self.sim(pair()+pair(3)+pair(5), [tick(0),tick(2,105)])
        r = s.run()
        self.assertEqual(r["counters"]["out_skip_capacity"],1)
        self.assertEqual(r["wins"],2)

    def test_eurjpy(self):
        s = self.sim([msg(1,0,WAIT.replace("GOLD","EURJPY")),msg(2,1,"ACTIVATED",1)],
                     [tick(0, pair="EURJPY")], mode="market")
        self.assertEqual(s.run()["simulated_trades"],1)

    def test_nested_cancel(self):
        s = self.sim([msg(1,0),msg(2,1,"note",1),msg(3,2,"අවලංගු කරන්න",2),msg(4,3,"ACTIVATED",1)])
        self.assertEqual(s.run()["simulated_trades"],0)

    def test_reactivation(self):
        s = self.sim([msg(1,0),msg(2,1,"cancel",1),msg(3,2,"reactivate",1),msg(4,3,"activate karanna",1)])
        self.assertEqual(s.run()["simulated_trades"],1)

    def test_cancel_open(self):
        s = self.sim(pair()+[msg(3,2,"cancel karanna",2)])
        self.assertEqual(s.run()["results"][0]["reason"], "cancel")

    def test_stop_update(self):
        s = self.sim(pair()+[msg(3,2,"SL 99",1)], [tick(0),tick(3,99)])
        self.assertEqual(s.run()["losses"],1)

    def test_be(self):
        s = self.sim(pair()+[msg(3,2,"BE",1)], [tick(0),tick(2,103),tick(3,101)])
        self.assertEqual(s.run()["break_even"],1)

    def test_exit(self):
        s = self.sim(pair()+[msg(3,2,"close now",1)], [tick(0),tick(2,103)])
        self.assertEqual(s.run()["wins"],1)

    def test_edit_no_lookahead(self):
        s = self.sim([msg(1,0,edited_at=stamp(3),edited_text=WAIT.replace("90","95")),
                      msg(2,1,"ACTIVATED",1)], [tick(0),tick(4,94)])
        self.assertEqual(s.run()["losses"],0)
        self.assertEqual(s.book.portfolio.load(2,2).stop,90)

    def test_final_only(self):
        e = list(events([msg(1,0,edited=stamp(3))]))
        self.assertEqual(len(e),1)
        self.assertEqual(e[0].at,BASE+timedelta(seconds=3))
        self.assertEqual(self.sim([msg(1,0,edited=stamp(3))]).run()["context_errors"],1)

    def test_duplicate(self):
        self.assertEqual(self.sim(pair()+[msg(2,2,"ACTIVATED",1)]).run()["duplicates"],1)

    def test_unknown(self):
        s = self.sim([msg(None,0),msg(2,1,authorized=False),msg(3,2,authorized=None)])
        r = s.run()
        self.assertEqual((r["unauthorized"],r["unknown_identity"]),(1,2))

    def test_conflict(self):
        s = self.sim([msg(1,0),msg(2,1,"cancel and ACTIVATED",1)])
        self.assertEqual(s.run()["owner_review"],1)

    def test_high_risk(self):
        s = self.sim([msg(1,0),msg(2,1,"HIGH RISK"),msg(3,2,"ACTIVATED",1)])
        self.assertEqual(s.run()["simulated_trades"],0)

    def test_missed_spread(self):
        self.assertEqual(self.sim(ticks=[tick(0,105)]).run()["missed_entries"],1)
        self.assertIn("out_skip_spread",self.sim(ticks=[tick(0,ask=102)]).run()["counters"])

    def test_unverified(self):
        for m in ({},dict(MANIFEST,verified_utc=False)):
            r=self.sim(manifest=m).run()
            self.assertFalse(r["outcomes_supported"])
            self.assertEqual(r["simulated_trades"],0)

    def test_no_future_price(self):
        r=self.sim(ticks=[tick(2)]).run()
        self.assertEqual(r["simulated_trades"],0)
        self.assertIsNone(r["closed_balance_drawdown_usd"])

    def test_no_announcement_fill(self):
        r=self.sim(pair()+[msg(3,2,"TP1 HIT",1)]).run()
        self.assertEqual((r["tp1"],r["announcements"]),(0,1))

    def test_uncertain_order(self):
        for stream in ([tick(0),tick(2,105),tick(2,89)], [tick(0),tick(10,105)]):
            r=self.sim(ticks=stream).run()
            self.assertEqual((r["uncertain_open"],r["wins"],r["losses"]),(1,0,0))

    def test_restart(self):
        s=self.sim(pair()[::-1])
        s.step()
        s.step()
        with self.assertRaises(ValueError):
            self.sim().restore(s.checkpoint())
        t=self.sim(pair()[::-1])
        t.restore(s.checkpoint())
        self.assertEqual(t.run(),s.run())
        self.assertEqual(t.report()["simulated_trades"],1)

    def test_step_speed_start(self):
        clock=VirtualClock()
        s=self.sim(clock=clock,start=BASE+timedelta(seconds=1))
        self.assertEqual(s.step(),"missing_parent")
        self.assertEqual(clock.now,BASE+timedelta(seconds=1))
        with patch("time.sleep") as sleep:
            self.sim().run(speed=10)
            sleep.assert_called_with(.1)

    def test_daily_lock(self):
        rows=[]; ticks=[]
        for n in range(4):
            rows.extend(pair(2*n+1,3*n))
            ticks.extend([tick(3*n),tick(3*n+2,89)])
        r=self.sim(rows,ticks).run()
        self.assertEqual((r["losses"],r["daily_locks"]),(3,1))
        self.assertEqual(r["counters"]["out_skip_daily_lock"],1)

    def test_formats(self):
        with TemporaryDirectory() as folder:
            for ext,data in (("json",json.dumps({"messages":[msg(1,0)]})),
                             ("jsonl",json.dumps(msg(1,0))),
                             ("csv","id,timestamp,text\n1,"+stamp(0)+",hello"),
                             ("txt","[12/15/2026 6:30 AM] display: hello")):
                p=Path(folder)/("fixture."+ext)
                p.write_text(data,encoding="utf-8")
                self.assertEqual(load(p,"Asia/Colombo")[0].at,BASE)
                if ext=="txt":
                    self.assertIsNone(load(p,"Asia/Colombo")[0].mid)

    def test_real_requires_manifest_bound_to_ticks(self):
        ticks = [tick(0),tick(2,105)]
        s = Replay(events(pair()), mode="full", ticks=ticks, manifest=MANIFEST)
        self.addCleanup(s.close)
        self.assertFalse(s.run()["outcomes_supported"])

    def test_weekend_and_friday(self):
        friday=instant("2026-12-18T18:29:58Z")
        offset=(friday-BASE).total_seconds()
        s=self.sim(pair(1,offset)+pair(3,offset+2),
                   [tick(offset),tick(offset+3,105)])
        r=s.run()
        self.assertEqual(r["wins"],1)
        self.assertIn("out_skip_weekend",r["counters"])

    def test_net_loss_and_continued_management(self):
        rows=pair(1,0)+pair(3,3)+pair(5,6)+pair(7,6)
        rows[-2]["text"]=WAIT.replace("90","80")
        s=self.sim(rows,[tick(0),tick(2,89),tick(3),tick(5,89),tick(6),tick(8,89),tick(9,105)])
        r=s.run()
        self.assertEqual((r["daily_locks"],r["wins"],r["losses"]),(1,1,3))
        self.assertTrue(s.book.daily(BASE)[1])

    def test_net_fees(self):
        rules=dict(MANIFEST,symbols={"XAUUSD":dict(SPEC,round_trip_usd=5)})
        r=self.sim(ticks=[tick(0),tick(2,105)],manifest=rules).run()
        self.assertEqual((r["tp1"],r["losses"]),(1,1))

    def test_conflict_blocks_later_activation(self):
        r=self.sim([msg(1,0),msg(2,1,"cancel or ACTIVATED",1),msg(3,2,"ACTIVATED",1)]).run()
        self.assertEqual(r["simulated_trades"],0)

    def test_unknown_sl_and_forwarded(self):
        r=self.sim([msg(1,0,WAIT.replace("SL: 90","")),msg(2,1,forwarded_from="other")]).run()
        self.assertEqual((r["owner_review"],r["unique_waiting_roots"]),(2,0))

    def test_telegram_metadata(self):
        e=list(events([msg(2,2,"> quote\n@owner https://example.invalid",1,forwarded_from="test")]))[0]
        self.assertEqual(e.metadata["extracted_mentions"],["@owner"])
        self.assertEqual(e.metadata["quoted_lines"],["> quote"])
        self.assertEqual(e.parent,"1")
        self.assertEqual(e.metadata["forwarded_from"],"test")

    def test_edit_before_entry(self):
        s=self.sim([msg(1,0,edited_at=stamp(1),edited_text=WAIT.replace("90","95")),
                    msg(2,2,"ACTIVATED",1)], [tick(0),tick(3,94)])
        self.assertEqual(s.run()["losses"],1)

    def test_no_data_no_claim(self):
        r=self.sim(ticks=[]).run()
        self.assertEqual((r["unverifiable"],r["simulated_trades"]),(1,0))
        self.assertFalse(r["outcomes_supported"])

