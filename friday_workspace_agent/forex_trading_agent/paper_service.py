"""Automatic offline paper replay, isolated from Telegram and all broker APIs."""
import json
from decimal import Decimal

if __package__:
    from . import paper_ai
    from .replay import Replay, Tick, load, tick_digest, records
else:
    import paper_ai
    from replay import Replay, Tick, load, tick_digest, records


def evaluate(path, ticks_path, manifest_path, lot):
    if not ticks_path.is_file() or not manifest_path.is_file():
        checks, _ = paper_ai.inspect(path)
        return {"status": "waiting_for_verified_ticks","ai_paper":{"checks":dict(checks),"applied":0}}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if (manifest.get("verified_utc") is not True
            or manifest.get("ordered_complete_ticks") is not True
            or not isinstance(manifest.get("evidence"), str)
            or not manifest["evidence"].strip()):
        return {"status": "unverified_market"}
    ticks = [Tick.read(row) for row in records(ticks_path)]
    if (not ticks or manifest.get("ticks_sha256") != tick_digest(ticks)
            or any(b.at < a.at for a,b in zip(ticks, ticks[1:]))):
        return {"status": "invalid_tick_archive"}
    seen = set()
    for tick in ticks:
        rule = manifest["symbols"][tick.pair]
        key = (tick.at, tick.pair)
        if (key in seen or tick.row.get("ambiguous") or tick.row.get("gap")
                or "high" in tick.row or "low" in tick.row
                or not 0 < Decimal(str(tick.row["bid"])) <= Decimal(str(tick.row["ask"]))
                or not Decimal(str(tick.row["ask"])).is_finite()
                or not 0 < rule["max_gap_s"] <= 5):
            return {"status": "invalid_tick_archive"}
        seen.add(key)
    messages = load(path)
    # Never consume instructions beyond the supplied price horizon.
    included = [e for e in messages if e.at <= ticks[-1].at]
    sim = Replay(included, mode="full",
                 ticks=ticks, manifest=manifest, lot=lot)
    try:
        while sim.cursor < len(sim.stream):
            sim.step()
        result = sim.report(queue_limit=100)
        result["ai_paper"] = paper_ai.compare(path,included,ticks,manifest,lot)
        result.update(status="offline_paper", tick_end=ticks[-1].at.isoformat(),
                      tick_start=ticks[0].at.isoformat(), ticks_sha256=manifest["ticks_sha256"],
                      open_positions=len(sim.market.positions))
        return result
    finally:
        sim.close()


class PaperMonitor:
    def __init__(self, path):
        self.path = path
        self.output = path.with_name("paper.replay.json")
        self.inputs = (path.with_name("paper.ticks.jsonl"), path.with_name("paper.manifest.json"))
        self.previous = None

    def update(self, sequence, lot="0.01"):
        def version():
            return (sequence, lot, paper_ai.version(self.path),
                    *(p.stat().st_mtime_ns if p.exists() else None for p in self.inputs))
        key = version()
        if self.previous == key and self.output.exists():
            return
        try:
            result = evaluate(self.path, *self.inputs, lot)
            if key != version():
                result = {"status":"inputs_changed"}
        except Exception as exc:
            result = {"status":"blocked", "error":type(exc).__name__}
        result.update(archive_sequence=sequence, execution_enabled=False)
        temp = self.output.with_suffix(".tmp")
        temp.write_text(json.dumps(result, indent=2), encoding="utf-8")
        temp.replace(self.output)
        self.previous = key if result["status"] != "blocked" else None
