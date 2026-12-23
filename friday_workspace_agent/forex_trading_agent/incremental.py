"""Run in one worker thread. Rebuild in chronological order on restart or late delivery."""
from dataclasses import replace
from datetime import datetime, timezone
import json

if __package__:
    from . import message_store as store
    from .history_import import events
    from .replay import Replay
else:
    import message_store as store
    from history_import import events
    from replay import Replay


class Analyzer:
    def __init__(self, path):
        self.path = path
        self.output = path.with_name("monitor.replay.json")
        self.sim = None
        self.high = 0

    def close(self):
        if self.sim:
            self.sim.close()
        self.sim = None
        self.high = 0

    def batch(self):
        return sorted((replace(e, row=seq) for seq, row in store.read(self.path, self.high)
                       for e in events([row])), key=lambda e: (e.at, e.row))

    def update(self, now=None):
        if not self.path.exists():
            return 0
        try:
            return self._update(now or datetime.now(timezone.utc))
        except Exception:
            self.close()
            raise

    def _update(self, now):
        batch = self.batch()
        if self.sim and batch and self.sim.clock.now and batch[0].at <= self.sim.clock.now:
            self.close()
            batch = self.batch()
        fresh = self.sim is None
        if fresh:
            self.sim = Replay([], mode="message")
        sim = self.sim
        sim.edit_times.update((e.chat, e.mid, e.at) for e in batch if e.edit)
        for event in batch:
            sim.process_event(event, keep_payload=False)
            self.high = max(self.high, event.row)
        with store.connection(self.path) as db:
            if batch or fresh:
                start = sim.cursor - len(batch)
                links = sim.db.execute("""
                    SELECT l.source_row,root.source_row,r.suggestion
                    FROM replay_log l LEFT JOIN owner_review r USING(seq)
                    LEFT JOIN events e ON e.id=l.seq
                    LEFT JOIN replay_log root ON root.seq=e.root
                    WHERE l.seq>?""", (start,))
                db.executemany("INSERT OR REPLACE INTO signal_context VALUES(?,?,?)", links)
                # Refresh linked decisions too when a setup changes state.
                rows = sim.db.execute("""
                    SELECT l.source_row,l.kind,l.outcome,r.reason,
                    CASE WHEN e.root IS NULL THEN 1
                         WHEN s.state IN ('closed','cancelled') THEN 1 ELSE 0 END
                    FROM replay_log l LEFT JOIN owner_review r USING(seq)
                    LEFT JOIN events e ON e.id=l.seq LEFT JOIN setups s ON s.root=e.root
                    WHERE l.seq>? OR l.kind='waiting'""", (start,))
                db.executemany("""INSERT INTO decisions(seq,kind,outcome,review,terminal)
                    VALUES(?,?,?,?,?) ON CONFLICT(seq) DO UPDATE SET
                    kind=excluded.kind,outcome=excluded.outcome,review=excluded.review,
                    terminal=excluded.terminal,
                    resolved=CASE WHEN decisions.review IS excluded.review
                                  THEN decisions.resolved END""", rows)
            moved = store.cleanup(db, now)
            if batch or fresh or moved or not self.output.exists():
                report = sim.report(queue_limit=100)
                report["archive_sequence"] = self.high
                report["compressed_records"] = db.execute("SELECT count(*) FROM cold").fetchone()[0]
                report["queue_preview_limit"] = 100
                temp = self.output.with_suffix(".tmp")
                temp.write_text(json.dumps(report, indent=2), encoding="utf-8")
                temp.replace(self.output)
        return len(batch)
