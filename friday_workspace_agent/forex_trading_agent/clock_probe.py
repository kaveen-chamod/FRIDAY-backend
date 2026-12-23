"""Short-lived multi-instrument evidence, with independently measured PC skew."""
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from statistics import median
import re
import subprocess
import time
import math
import threading

CLOCK_LIMIT = 5.0
HOSTS = ("time.windows.com","time.cloudflare.com","time.google.com")

if __package__:
    from .time_manager import Evidence, utc
else:
    from time_manager import Evidence, utc


def stripchart(host):
    p = subprocess.run(["w32tm","/stripchart","/computer:"+host,"/dataonly","/samples:3"],
                       stdin=subprocess.DEVNULL,capture_output=True,timeout=18,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    values = re.findall(rb"([+-]\d+[.,]\d+)s\s*$",p.stdout,re.M)
    if p.returncode or len(values)>3:
        raise ValueError("Missing time samples")
    return [float(v.replace(b",",b".")) for v in values]


class Calibration:
    def __init__(self, server, monotonic=time.monotonic):
        self.server = server
        self.mono = monotonic
        self.checked = None
        self.samples = defaultdict(lambda:deque(maxlen=32))
        self.anchor = None
        self.offset = None
        self.fault = None
        self.correction = 0.0
        self.jump_at = None
        self.reprobe = threading.Event()

    def reference(self):
        return self._reference(self.checked)

    def _reference(self, checked):
        if not checked or not 0 <= self.mono()-checked[0] <= 180:
            return "clock_unverified",None,0
        if len(checked)>2 and checked[2]["detail"] in ("clock_limit_exceeded","reference_disagreement"):
            return "clock_unsynchronized",checked[2]["max_abs_s"],0
        if len(checked[1]) != 2 or any(len(group)<3 for group in checked[1]):
            return "clock_unverified",None,0
        values = [v for group in checked[1] for v in group]
        if not all(math.isfinite(v) for v in values):
            return "clock_unverified",None,0
        error = max(map(abs,values))
        if len(checked)>2:
            error=max(error,checked[2]["max_abs_s"])
        if error>CLOCK_LIMIT or max(values)-min(values)>.25:
            return "clock_unsynchronized",error,0
        return None,error,median(values)

    def align(self):
        checked = self.checked
        reason,_,correction = self._reference(checked)
        if self.fault == "clock_jump":
            # A poll straddling a Windows clock step cannot certify the new clock.
            if reason or self.jump_at is None or checked[0] <= self.jump_at:
                return False
            self.samples.clear()
            self.anchor = None
            self.correction = correction
            self.fault = self.jump_at = None
            # Keep the old broker offset guard. check() still requires new consensus.
            return True
        if not reason and abs(self.correction-correction)>.05:
            self.samples.clear()
            self.anchor = None
            self.correction = correction
            return True
        return False

    def refresh(self, stop):
        # Never borrow samples from an earlier poll. All returned values must agree.
        started = self.mono()
        samples = {h:[] for h in HOSTS}
        errors = {}
        detail = "reference_incomplete"
        with ThreadPoolExecutor(max_workers=3) as pool:
            for attempt in range(5):
                tasks = {}
                for h in HOSTS:
                    if stop.is_set():
                        return
                    if len(samples[h])<3:
                        tasks[h]=pool.submit(stripchart,h)
                for host,task in tasks.items():
                    try:
                        values = task.result()
                        samples[host].extend(values)
                        if len(values)<3:
                            errors[host]="partial" if values else "no_samples"
                    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
                        errors[host]=type(exc).__name__
                vals = [v for g in samples.values() for v in g]
                complete = [g for g in samples.values() if len(g)>=3]
                if self.mono()-started>45:
                    detail="probe_expired"
                elif not all(math.isfinite(v) for v in vals):
                    detail="invalid_sample"
                elif any(abs(v)>CLOCK_LIMIT for v in vals):
                    detail="clock_limit_exceeded"
                elif vals and max(vals)-min(vals)>.25:
                    detail="reference_disagreement"
                elif len(complete)>=2:
                    detail="verified"
                else:
                    continue
                break
        diagnostic=dict(detail=detail,rounds=attempt+1,counts={h:len(g) for h,g in samples.items()},
                        errors=errors,elapsed_s=round(self.mono()-started,3))
        if vals and all(map(math.isfinite,vals)):
            diagnostic.update(max_abs_s=max(map(abs,vals)),spread_s=max(vals)-min(vals))
        self.checked=(started,complete[:2] if detail=="verified" else [],diagnostic)

    def poll(self, stop):
        while not stop.is_set():
            self.reprobe.clear()
            self.refresh(stop)
            for _ in range(90 if self.reference()[0] is None else 15):
                if self.reprobe.is_set() or stop.wait(1):
                    break

    def observe(self, name, tick, terminal_seconds, received, spread):
        mono = self.mono()
        if self.anchor is None:
            self.anchor = mono,received
        if abs((received-self.anchor[1]).total_seconds()-(mono-self.anchor[0]))>.5:
            if self.fault != "offset_changed":
                self.fault = "clock_jump"
                self.jump_at = mono
                self.samples.clear()
                self.anchor = mono, received
                self.reprobe.set()
            return
        if self.fault == "clock_jump":
            return
        if tick.time_msc//1000 != tick.time or terminal_seconds != tick.time:
            return
        rows = self.samples[name]
        if rows and rows[-1][1]==tick.time_msc:
            return
        delta = tick.time_msc/1000-received.timestamp()
        candidates = [s for s in (0,7200,10800) if -.25<=s-delta<=5]
        if len(candidates)!=1:
            return
        if self.offset is not None and self.offset != candidates[0]:
            self.fault = "offset_changed"
        rows.append((mono,tick.time_msc,candidates[0],spread))

    def check(self, at):
        mono = self.mono()
        healthy = {}
        for name,rows in self.samples.items():
            recent = [r for r in rows if mono-r[0]<=25]
            if (len(recent)>=4 and mono-recent[-1][0]<=5 and recent[-1][0]-recent[0][0]>=3
                    and all(a[1]<b[1] for a,b in zip(recent,recent[1:]))
                    and len({r[2] for r in recent})==1):
                healthy[name]=recent
        offsets = {r[-1][2] for r in healthy.values()}
        candidate = next(iter(offsets)) if len(offsets)==1 and len(healthy)>=3 else None
        if candidate is not None:
            if self.offset is not None and self.offset!=candidate:
                self.fault="offset_changed"
            self.offset=candidate
        # The background probe can finish during a check. Keep validation and
        # residual computation on the same pair of reference samples.
        checked = self.checked
        problem,error,correction = self._reference(checked)
        reason = self.fault or problem
        if not reason and abs(correction-self.correction)>.05:
            reason = "alignment_pending"
        if candidate is None:
            reason = reason or "insufficient_consensus"
        if utc(at).weekday()>=5:
            reason = reason or "weekend"
        status = dict(candidate_seconds=candidate,corroborating_symbols=sorted(healthy),
                      clock_max_error_seconds=error,clock_limit_seconds=CLOCK_LIMIT,
                      utc_correction_seconds=self.correction,block=reason)
        if checked and len(checked)>2:
            status["probe"]=dict(checked[2],age_s=round(mono-checked[0],2))
        if reason:
            return status,{}
        residual=max(abs(v-self.correction) for group in checked[1] for v in group)
        ev=Evidence(self.server,candidate,at-timedelta(seconds=5),at+timedelta(seconds=5),
                    residual,"Two UTC references and advancing terminal ticks")
        return status,{name:(ev,float(median(r[3] for r in rows))*2) for name,rows in healthy.items()}
