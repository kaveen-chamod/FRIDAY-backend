from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
import unittest

if __package__:
    from .clock_probe import Calibration
else:
    from clock_probe import Calibration


class Recovery(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,12,22,2,54,10,tzinfo=timezone.utc)
        self.c=Calibration("test",lambda:self.t)
        self.c.checked=(0,[[0]*3,[0]*3])
        for t in range(4):
            self.frame(t)
        self.assertTrue(self.c.check(self.at)[1])
        self.frame(4)
        self.assertEqual(self.c.check(self.at)[0]["block"],"clock_jump")
        self.assertTrue(self.c.reprobe.is_set())

    def frame(self,t,offset=7200):
        self.t=t
        self.at=self.start+timedelta(seconds=t+(2 if t>=4 else 0))
        sec=int(self.at.timestamp())+offset
        for s in "ABC":
            self.c.observe(s,SimpleNamespace(time=sec,time_msc=sec*1000),sec,self.at,1)

    def test_fresh_references_and_new_ticks_required(self):
        self.frame(7)
        for stamp,error in ((0,0),(4,0),(6,5.01)):
            self.c.checked=(stamp,[[error]*3]*2)
            self.assertFalse(self.c.align())
            self.assertFalse(self.c.check(self.at)[1])
        self.c.checked=(6,[[0]*3]*2)
        self.assertTrue(self.c.align())
        for i in range(8,11):
            self.frame(i)
            self.assertFalse(self.c.check(self.at)[1])
        self.frame(11)
        self.assertTrue(self.c.check(self.at)[1])

    def test_changed_offset_stays_blocked(self):
        self.t=6
        self.c.checked=(5,[[0]*3]*2)
        self.c.align()
        for i in range(7,11):
            self.frame(i,10800)
        self.assertEqual(self.c.check(self.at)[0]["block"],"offset_changed")
        self.assertFalse(self.c.align())

    def test_repeat_jump_invalidates_new_poll(self):
        self.frame(5)
        self.start+=timedelta(seconds=1)
        self.frame(7)
        self.c.checked=(6,[[0]*3]*2)
        self.assertFalse(self.c.align())
