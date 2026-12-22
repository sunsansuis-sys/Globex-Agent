"""重建离线案例库。真实执行目录查询、调度和规则提炼，输出仅用于管理端回放。"""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.application.rsi_practice import EXTRA_CASES, engine, snapshot, verify_result
from scripts import rsi_walkthrough as demo


def check(valid, case):
    if not valid:
        raise ValueError("案例核对失败 "+case["id"])


def apply_rule(case, doc, value):
    label, action, _ = demo.RULES[case["key"]]
    return value if f"【{label}】{action}" in doc["body"] else case["old"]


async def generate(root):
    root.mkdir(parents=True, exist_ok=False)
    inbox = root/"pairs"
    inbox.mkdir()
    reports = root/"isolated"/"reports"
    catalog = engine()
    rows, controls = [], {}
    combined = None
    with TemporaryDirectory() as temp:
        db = Path(temp)
        scheduler = demo.Scheduler(inbox, reports, db)
        store = demo.RSIStore(reports, db)
        journal = demo.AGUIJournal(db/"journal.db")
        journal.business_enabled = True
        for i, c in enumerate(EXTRA_CASES, 1):
            key = c["id"]
            before = await demo.execute(catalog, c, c["old"])
            control = await demo.execute(catalog, c, c["new"])
            controls[key] = control["products"]
            demo.write(root/"input"/(key+".json"), dict(case=c, before=before, control=control))
            check(not verify_result(c, before, c["new"]) and verify_result(c, control, c["new"]), c)
            check(before["products"] != control["products"], c)
            fault = await demo.log_turn(journal, c, "fault", before)
            source = demo.paired(inbox/key, c, control, before)
            task = await scheduler.tick()
            print(key, task, flush=True)
            check(task.get("decision") == "draft", c)
            folder = next(p for p in scheduler.output.iterdir() if p.is_dir()
                          and demo.run_identity(reports, p) == task["run"])
            skill = folder/"round-01/skill"
            docs = {k: json.loads((skill/(k+".json")).read_bytes()) for k in ("baseline","candidate")}
            summary = json.loads((skill/"summary.json").read_bytes())
            check(list(summary["matches"]) == [c["key"]] and all(demo.check_lifecycle(docs).values()), c)
            draft = docs["candidate"]
            after = await demo.execute(catalog, c, apply_rule(c, draft, c["new"]))
            boundary = await demo.execute(catalog, c, apply_rule(c, draft, c["reverse"]))
            check(verify_result(c, after, c["new"]) and after["products"] == controls[key], c)
            check(verify_result(c, boundary, c["reverse"]), c)
            follow = await demo.log_turn(journal, c, "replay", after)
            # 多轮累积复查。已有规则命中新例，保留旧版本，避免把重复录入计作优化。
            merged, _ = demo.build_documents(summary["matches"], summary["critic_sha256"], combined)
            if merged:
                check(all(demo.check_lifecycle(merged).values()), c)
                combined = merged["candidate"]
            checks = []
            for old in EXTRA_CASES[:i]:
                result = await demo.execute(catalog, old, apply_rule(old, combined, old["new"]))
                check(verify_result(old, result, old["new"]) and result["products"] == controls[old["id"]], old)
                checks.append(dict(id=old["id"], ms=result["ms"], products=demo.digest(result["products"])))
            demo.write(root/"replay"/(key+".json"), dict(after=after, boundary=boundary,
                       combined=combined, checks=checks, fault=fault, follow=follow))
            rows.append(dict(id=key, title=c["title"], lines=c["lines"], risk=c["risk"], counter=c["counter"],
                             signal=fault["reason"], fault=fault["id"], follow=follow["id"], run=task["run"],
                             source=source, rule=demo.RULES[c["key"]][0], candidate=demo.digest(draft),
                             body=draft["body"], version=draft["version"], combined=combined["version"],
                             added=bool(merged), checks=[x["id"] for x in checks], before=snapshot(before),
                             after=snapshot(after), reverse=snapshot(boundary)))
        check((await scheduler.tick())["status"] == "idle", c)
        view = await asyncio.to_thread(store.dashboard)
        demo.write(root/"dashboard.json", view)
        for item in rows:
            run = next(r for r in view["runs"] if r["id"] == item["run"])
            job = next(j for j in view["schedule"]["jobs"] if j["run"] == item["run"])
            r = run["rounds"][0]
            check(job["evidence"] == "linked" and job["status"] == "completed" and not job["withModel"], item)
            check(item["source"] == run["source"] and r["candidate_sha256"] == item["candidate"], item)
            check(r["proposals"] == 1 and not r["eligible"] and len(r["failures"]) == 1, item)
            item.update(job=job["id"], attempt=job["attempt"], time=job["updated"],
                        trace=r["trajectory_sha256"], problem=r["problems"][0]["name"],
                        action=r["changes"][0]["action"], exception=r["changes"][0]["exception"])
        demo.write(root/"casebook.json", dict(simulated=True, published=False, modelCalls=0, cases=rows))
        print("verified", len(rows), "linked jobs;", sum(x["added"] for x in rows), "versions;",
              sum(len(x["checks"]) for x in rows), "cumulative checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    asyncio.run(generate(parser.parse_args().output.resolve()))
