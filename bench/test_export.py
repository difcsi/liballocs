import contextlib, io, json, os, tempfile, unittest

import export

NOTE = "SPEC CPU2017 estimates; not official SPEC results."


def rec(date="2026-12-06T02:14:00Z", commit="abcdef0123456789", scheduled=True,
        setting="ci", build="ok", benches=None):
    return {"schema": 1, "project": "liballocs", "date": date,
            "repo": "stephenrkell/liballocs", "ref": "master", "commit": commit,
            "scheduled": scheduled, "setting": setting, "core": 5, "loadavg": 1.0,
            "liballocs_build": build,
            "benchmarks": {} if benches is None else benches}


def bench(base=(40.0, 100), cil=(42.0, 100), allocs=(50.0, 200), allocs_status="ok"):
    def one(t, status="ok"):
        ok = status == "ok"
        return {"status": status, "time_s": t[0] if ok else None,
                "rss_kb": t[1] if ok else None}
    return {"base": one(base), "cil": one(cil), "allocs": one(allocs, allocs_status)}


class ExportTest(unittest.TestCase):
    def run_export(self, lines, raw=None):
        d = tempfile.mkdtemp()
        hist, out = os.path.join(d, "h.jsonl"), os.path.join(d, "out", "o.json")
        os.makedirs(os.path.dirname(out))
        with open(hist, "w") as f:
            f.write(raw if raw is not None else
                    "".join(json.dumps(r) + "\n" for r in lines))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            export.main([hist, out])
        with open(out) as f:
            text = f.read()
        self.assertTrue(text.endswith("}\n"))
        self.assertEqual(os.listdir(os.path.dirname(out)), ["o.json"])
        return json.loads(text), err.getvalue()

    @staticmethod
    def get(data, b, variant):
        return next(s for s in data["series"]
                    if s["benchmark"] == b and s["variant"] == variant)

    def test_overheads(self):
        data, _ = self.run_export([rec(benches={"505.mcf_r": bench()})])
        self.assertEqual([(s["metric"], s["variant"]) for s in data["series"]], [
            ("time_overhead", "cil/base"), ("time_overhead", "allocs/cil"),
            ("time_overhead", "allocs/base"), ("rss_overhead", "allocs/base")])
        v = lambda var, m=None: self.get(data, "505.mcf_r", var)["points"][0]["value"]
        self.assertEqual(v("cil/base"), 1.05)
        self.assertEqual(v("allocs/cil"), round(50 / 42, 4))
        self.assertEqual(v("allocs/base"), 1.25)
        rss = [s for s in data["series"] if s["metric"] == "rss_overhead"][0]
        self.assertEqual(rss["points"][0]["value"], 2.0)
        self.assertEqual(data["metrics"], {"time_overhead": "x", "rss_overhead": "x"})
        self.assertEqual(data["note"], NOTE)

    def test_failed_point(self):
        data, _ = self.run_export([rec(benches={"b": bench(allocs_status="validate-failed")})])
        p = self.get(data, "b", "cil/base")["points"][0]
        self.assertEqual((p["value"], p["status"]), (1.05, "ok"))
        for var in ("allocs/base", "allocs/cil"):
            p = self.get(data, "b", var)["points"][0]
            self.assertEqual((p["value"], p["status"]), (None, "validate-failed"))

    def test_tree_build_failed(self):
        data, _ = self.run_export([
            rec(date="2026-11-29T02:00:00Z", benches={"b": bench()}),
            rec(build="failed", benches={})])
        self.assertEqual(len(data["series"]), 4)
        for s in data["series"]:
            self.assertEqual(len(s["points"]), 2)
            self.assertEqual(s["points"][0]["status"], "ok")
            self.assertEqual(s["points"][1]["status"], "build-failed")
            self.assertIsNone(s["points"][1]["value"])

    def test_only_scheduled_ci(self):
        data, _ = self.run_export([
            rec(scheduled=False, benches={"x": bench()}),
            rec(setting="paper", benches={"y": bench()}),
            rec(commit="1111111222", benches={"z": bench()})])
        self.assertEqual({s["benchmark"] for s in data["series"]}, {"z"})

    def test_empty_history(self):
        data, _ = self.run_export([rec(scheduled=False, benches={"x": bench()})])
        self.assertEqual(data, {"project": "liballocs", "updated": None,
                                "metrics": {"time_overhead": "x", "rss_overhead": "x"},
                                "series": [], "note": NOTE})

    def test_short_commit_and_updated(self):
        data, _ = self.run_export([
            rec(date="2026-11-29T02:00:00Z", commit="aaaaaaaa11", benches={"b": bench()}),
            rec(date="2026-12-06T02:14:00Z", commit="bbbbbbbb22", benches={"b": bench()})])
        self.assertEqual(data["updated"], "2026-12-06T02:14:00Z")
        pts = self.get(data, "b", "cil/base")["points"]
        self.assertEqual([p["commit"] for p in pts], ["aaaaaaa", "bbbbbbb"])
        self.assertEqual([p["date"] for p in pts],
                         ["2026-11-29T02:00:00Z", "2026-12-06T02:14:00Z"])

    def test_skips_corrupt_lines(self):
        good = json.dumps(rec(benches={"b": bench()}))
        raw = "\n".join([good, "{not json", json.dumps({"schema": 1}), good]) + "\n"
        data, err = self.run_export(None, raw=raw)
        self.assertEqual(len(self.get(data, "b", "cil/base")["points"]), 2)
        self.assertIn("line 2", err)
        self.assertIn("line 3", err)
        self.assertEqual(len(err.strip().splitlines()), 2)


if __name__ == "__main__":
    unittest.main()
