from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

if __package__:
    from . import terminal_start as t
else:
    import terminal_start as t


class Startup(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.folder = base/"MetaQuotes"/"Terminal"
        self.enterContext(patch.dict(t.os.environ,APPDATA=str(base)))
        profile = self.folder/"profile"
        (profile/"config").mkdir(parents=True)
        exe = base/"terminal64.exe"
        exe.touch()
        (profile/"origin.txt").write_text(str(base),encoding="utf-16")
        self.ini = profile/"config"/"common.ini"
        self.ini.write_text("[Common]\nLogin=123\nServer=XMGlobal-MT5 10",encoding="utf-16")
        self.cfg = dict(terminal=str(exe),server="XMGlobal-MT5 10",login_sha256=t.fingerprint(123))
        self.present = self.enterContext(patch.object(t,"terminal_present",return_value=False))
        self.guard = self.enterContext(patch.object(t,"running_demo",return_value=42))
        self.start = self.enterContext(patch.object(t,"launch"))
        self.start.return_value.pid = 42
        self.start.return_value.poll.return_value = None
        self.stop = Mock()
        self.stop.wait.return_value = self.stop.is_set.return_value = False

    def test_open(self):
        self.present.return_value = True
        self.assertEqual(t.ensure_terminal(self.cfg,self.stop),"already_running")
        self.start.assert_not_called()

    def test_wait_for_demo(self):
        self.guard.side_effect = [t.Blocked(),42]
        self.assertEqual(t.ensure_terminal(self.cfg,self.stop),"started")
        self.start.assert_called_once_with(Path(self.cfg["terminal"]))

    def test_refuse_other_account(self):
        self.cfg["login_sha256"] = t.fingerprint(456)
        with self.assertRaises(t.Blocked):
            t.ensure_terminal(self.cfg,self.stop)
        self.start.assert_not_called()

    def test_bad_profile(self):
        for value in ("Server=other","Server=XMGlobal-MT5 10\nLogin=123",""):
            self.ini.write_text("[Common]\nLogin=123\n"+value,encoding="utf-16")
            with self.assertRaises(t.Blocked):
                t.ensure_terminal(self.cfg,self.stop)
        self.start.assert_not_called()

    def test_race(self):
        self.present.side_effect = [False,True]
        with self.assertRaises(t.Blocked):
            t.ensure_terminal(self.cfg,self.stop)
        self.start.assert_not_called()

    def test_different_pid(self):
        self.guard.return_value = 99
        with self.assertRaises(t.Blocked):
            t.ensure_terminal(self.cfg,self.stop)

    def test_crash(self):
        self.start.return_value.poll.return_value = 1
        with self.assertRaises(t.Blocked):
            t.ensure_terminal(self.cfg,self.stop)
        self.start.assert_called_once()
