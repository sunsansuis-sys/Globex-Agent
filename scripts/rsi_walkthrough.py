"""五条模拟选购对话。仅使用本机模拟目录、临时日志和独立调度账本，不连接模型。"""
import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from app.application.business_rsi import dashboard, drain, feedback, review
from app.application.harness.canary_inference import analyze
from app.application.harness.policy_canary import compare
from app.application.rsi_scheduler import Scheduler
from app.application.shopping_traces import page
from app.application.skill_optimizer import check_lifecycle
from app.application.trajectory_analysis import eval_trace, summarize
from app.application.usecases.catalog_search import CatalogSearchUseCase
from app.domain.catalog.product_search_spec import ProductSearchSpec
from app.domain.learning import digest
from app.domain.skill_optimization import RULES, SEARCH, build_documents
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.infrastructure.persistence.catalog_extension import with_extension
from app.infrastructure.persistence.in_memory_repositories import InMemoryProductRepository
from app.infrastructure.rsi_store import RSIStore, run_identity
from app.infrastructure.trajectory_sources import digest as sha
from scripts import trajectory
from scripts.eval.policy_canary import synthetic_rows
from scripts.eval.run_learning import check_calls

CATALOG = Path("configs/demo-goods.jsonl")
CASES = [
    dict(id="budget", title="学生换电脑", query="笔记本电脑", key="price_max_major",
         lines=["计算机专业，想买台能编程的笔记本，预算五千。","生活费要留一些，单价最多 3500 元。"],
         context={"ship_to":"CN"}, old=5000, new=3500, reverse=500,
         risk="沿用五千元上限会把超出新预算的电脑放进候选。",
         counter="把预算进一步降至 500 元，应明确没有合适的整机，不能用支架凑数。",
         vote="price", ab="gain"),
    dict(id="delivery", title="背包改寄美国", query="旅行背包", key="ship_to",
         lines=["出差用的旅行背包，原计划寄国内。","改寄美国，请重新确认能不能送到，仍用人民币。"],
         context={"target_currency":"CNY"}, old="CN",new="US",reverse="EU",
         risk="只看国内可送的商品，无法确认改址后能否履约。",
         counter="再改为欧洲，返回的每件商品都要支持欧洲配送。",vote="unmet",ab="harm"),
    dict(id="currency", title="耳机换币报价", query="蓝牙耳机",key="target_currency",
         lines=["想看蓝牙耳机，寄美国，先用人民币比较。","同事要报销，改用美元列出单价。"],
         context={"ship_to":"US"},old="CNY",new="USD",reverse="CNY",
         risk="金额看似合理，但人民币报价不能直接当成美元报销。",
         counter="重新要求人民币报价，检查所有商品单价都恢复为人民币。",vote="price",ab="null"),
    dict(id="variant",title="充电宝换颜色",query="充电宝",key="sku_id",
         lines=["看中 Roamix 5000mAh 的石墨黑款。","换成同款雾灰色，寄美国，核对这一款的价格。"],
         context={"ship_to":"US","product_id":"P3112","target_currency":"USD"},
         old="P3112-S1",new="P3112-S2",reverse="P3112-S1",
         risk="同一商品有不同规格，沿用石墨黑报价会错报雾灰款。",
         counter="切回石墨黑，仅接受原规格的报价和库存。",vote="wrong",ab="missing"),
    dict(id="stock",title="出行前核库存",query="保温杯",key="missing_search",
         lines=["出门徒步，先看看保温杯。","明天就走，帮我重新查有没有货，寄美国。"],
         context={"ship_to":"US","target_currency":"USD"},old=False,new=True,reverse=False,
         risk="没有重新查询就答复有货，会把旧信息当成当前库存。",
         counter="只解释上次结果，不需要更新数据时，不应重复查询。",vote="unmet",ab="imbalance")
]


def write(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open("x",encoding="utf8") as file:
        json.dump(value,file,ensure_ascii=False,indent=2,allow_nan=False)


def args_for(c, value):
    if c["key"]=="missing_search" and not value:
        return None
    fields={} if c["key"]=="missing_search" else {c["key"]:value}
    return dict(normalized_query=c["query"],**c["context"],**fields)


async def execute(engine,c,value):
    args=args_for(c,value)
    if args is None:
        return dict(calls=[],products=[],ms=None)
    start=perf_counter()
    hits=(await engine.execute(ProductSearchSpec(**args)))["hits"]
    ms=round((perf_counter()-start)*1000,3)
    cards=[{k:h.get(k) for k in ("product_id","title","price_major","currency","eligible_sku_ids",
             "ships_to","product_type","pricing","skus")} for h in hits]
    return dict(calls=[dict(tool=SEARCH,args=args,state="success",elapsed_ms=ms)],products=cards,ms=ms)


def verify_result(c, result, value):
    cards=result["products"]
    if c["key"]=="missing_search" and not value:
        return not cards and not result["calls"]
    if check_calls({"expected":args_for(c,value)},result["calls"]):
        return False
    if c["id"]=="budget" and value==500:
        return not cards
    if not cards:
        return False
    if c["id"]=="budget":
        return all(p["product_type"]=="笔记本电脑" and p["price_major"]<=value for p in cards)
    if c["id"]=="delivery":
        return all(value in p["ships_to"] for p in cards)
    if c["id"]=="currency":
        return all(p["currency"]==value for p in cards)
    if c["id"]=="variant":
        return all(p["eligible_sku_ids"]==[value] for p in cards)
    return all(any(s["stock"]>0 and s["sku_id"] in p["eligible_sku_ids"] for s in p["skus"]) for p in cards)


def paired(folder,c,good,bad):
    # 直接编码合成参数回放的诊断轨迹，不冒充真实模型评测或生产反馈。
    folder.mkdir()
    case=dict(id=c["id"],split="dev",group="revision",expected=args_for(c,c["new"]))
    rows=[]
    for n,(arm,record) in enumerate([("baseline",good),("candidate",bad)],1):
        violations=check_calls(case,record["calls"])
        trace=eval_trace("skill","dev",n,case,dict(passed=not violations,violations=violations,
                         tool_calls=record["calls"],elapsed_ms=record["ms"]),arm,0)
        rows.append(dict(asdict(trace),primary=trace.primary,observed_tools=len(record["calls"]),observed_dispatches=0))
    assert [r["outcome"] for r in rows]==["passed","failed"]
    info=dict(source="skill",profile="dev",source_status="completed",selected_cases=1,executed_cases=1,
              planned_runs=2,simulation=True,fingerprints={"synthetic_pair":digest([c,good,bad])})
    summary=summarize(info,rows)
    files={"trajectories.jsonl":"".join(trajectory.encode(r)+"\n" for r in rows),
           "failures.json":trajectory.encode(rows[1:]),"summary.json":trajectory.encode(summary),
           "report.html":trajectory.report(summary,rows)}
    for name,text in files.items():
        (folder/name).write_bytes(text.encode())
    write(folder/"manifest.json",dict(schema_version="trajectory-v1",simulation=True,diagnostic_only=True,
          inputs=info["fingerprints"],outputs={name:sha(text.encode()) for name,text in files.items()},
          code={"scripts/rsi_walkthrough.py":sha(Path(__file__).read_bytes())}))
    return digest(info["fingerprints"])


async def log_turn(j,c,stage,result):
    run=c["id"]+"-"+stage
    text=" ".join(c["lines"])
    await j.reserve(dict(threadId=c["id"],runId=run,messages=[dict(id=run,role="user",content=text)],
                    state={},tools=[],context=[],forwardedProps={"buyerId":"simulation"}),"simulation","worker")
    events=[dict(type="RUN_STARTED",threadId=c["id"],runId=run)]
    if result["calls"]:
        events.extend([dict(type="TOOL_CALL_START",toolCallId="search",toolCallName=SEARCH),
                       dict(type="TOOL_CALL_END",toolCallId="search"),
                       dict(type="TOOL_CALL_RESULT",toolCallId="search",content="offline"),
                       dict(type="STATE_SNAPSHOT",snapshot={"searchCompleted":True,"products":result["products"]})])
    events.append(dict(type="RUN_FINISHED",threadId=c["id"],runId=run))
    await j.append(run,"worker",events)
    await feedback(j,"simulation",run,c["vote"] if stage=="fault" else "helpful")
    await drain(j)
    return (await page(j,0,"all"))["items"][0]



async def main(root):
    root.mkdir(parents=True,exist_ok=False)
    engine=CatalogSearchUseCase(InMemoryProductRepository(with_extension(CATALOG)))
    inbox=root/"pairs"
    inbox.mkdir()
    reports=root/"simulation"/"reports"
    with TemporaryDirectory() as tmp:
        db=Path(tmp)
        j=AGUIJournal(db/"journal.db")
        j.business_enabled=True
        worker=Scheduler(inbox,reports,db)
        store=RSIStore(reports,db)
        results=[]
        combined=None
        generations=[]
        for c in CASES:
            good=await execute(engine,c,c["new"])
            bad=await execute(engine,c,c["old"])
            write(root/"inputs"/(c["id"]+".json"),dict(case=c,control=good,fault=bad))
            assert verify_result(c,good,c["new"]),c["id"]
            assert not verify_result(c,bad,c["new"])
            fault=await log_turn(j,c,"fault",bad)
            source=paired(inbox/c["id"],c,good,bad)
            tick=await worker.tick()
            print(c["id"],tick,flush=True)
            assert tick.get("decision")=="draft"
            folder=next(d for d in worker.output.iterdir() if d.is_dir() and run_identity(reports,d)==tick["run"])
            skill=folder/"round-01/skill"
            docs={k:json.loads((skill/(k+".json")).read_bytes()) for k in ("baseline","candidate")}
            lifecycle=check_lifecycle(docs)
            details=json.loads((skill/"summary.json").read_bytes())
            assert list(details["matches"])==[c["key"]]
            # 结构化条件已给定，按草稿新增的检查项修正检索参数；不推断自然语言理解能力。
            def apply_rule(value):
                title,step,_=RULES[c["key"]]
                return value if ("【"+title+"】"+step) in docs["candidate"]["body"] else c["old"]
            restored=await execute(engine,c,apply_rule(c["new"]))
            reverse=await execute(engine,c,apply_rule(c["reverse"]))
            # 将规则累积为一个隔离的选购方案。逐代验证旧能力，不把配对断言当成模型收益。
            merged,_=build_documents(details["matches"],details["critic_sha256"],combined)
            combined=merged["candidate"]
            assert not build_documents(details["matches"],details["critic_sha256"],combined)[0]
            checks=[]
            for scenario in CASES[:len(results)+1]:
                title,action,_=RULES[scenario["key"]]
                if ("【"+title+"】"+action) not in combined["body"]:
                    raise ValueError("旧规则丢失")
                check=await execute(engine,scenario,scenario["new"])
                assert verify_result(scenario,check,scenario["new"])
                checks.append(scenario["id"])
            generations.append(dict(version=combined["version"],checks=checks,sha=digest(combined),
                                    lifecycle=check_lifecycle(merged)))
            write(root/"generations"/f"g{len(checks)}.json",combined)
            assert verify_result(c,restored,c["new"]) and restored["products"]==good["products"],c["id"]
            assert verify_result(c,reverse,c["reverse"]),c["id"]
            case=next(x for x in (await dashboard(j,None))["items"] if x["id"]==fault["case"])
            for i,(action,proof) in enumerate([("investigate",fault),("fixed",docs["candidate"]),("passed",[restored,reverse])]):
                await review(j,"example",case["id"],case["revision"]+i,action,digest(proof))
            follow=await log_turn(j,c,"replay",restored)
            rows=synthetic_rows(c["ab"])
            ab=analyze(rows,compare(rows,500),dict(bps=500,revision=1),"running","start",8000)
            write(root/"ab"/(c["id"]+".json"),ab)
            results.append(dict(**c,source=source,run=tick["run"],fault=fault,follow=follow,lifecycle=lifecycle,
                before=bad,after=restored,reverseResult=reverse,skill=docs["candidate"],skillHash=digest(docs["candidate"]),
                abResult=dict(decision=ab["decision"],reasons=ab["reasons"],used=ab["used"],
                difference=(ab["result"] or {}).get("difference"),count=len(rows))))
        assert (await worker.tick())["status"]=="idle"
        view=await asyncio.to_thread(store.dashboard)
        diag=await dashboard(j,None)
        write(root/"dashboard.json",view)
        write(root/"diagnostics.json",diag)
        for c in results:
            run=next(r for r in view["runs"] if r["id"]==c["run"])
            job=next(r for r in view["schedule"]["jobs"] if r["run"]==run["id"])
            row=run["rounds"][0]
            assert job["evidence"]=="linked" and c["source"]==run["source"]
            assert row["candidate_sha256"]==c["skillHash"] and row["proposals"]==1 and not row["eligible"]
            issue=next(x for x in diag["items"] if x["id"]==c["fault"]["case"])
            assert issue["sample"] and issue["review"]=="passed"
            c.update(job=job["id"],trace=row["trajectory_sha256"],problem=row["problems"][0]["name"],
                     version=row["version"],matched=issue["followup"],signal=issue["title"],
                     change=row["changes"][0],rule=RULES[c["key"]][0])
        write(root/"examples.json",dict(simulated=True,modelCalls=0,published=False,catalog=sha(CATALOG.read_bytes()),
              generations=generations,combined=combined,cases=results))
        print("verified",len(results),"isolated cases with linked tasks, lifecycle, retests and A/B examples")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    asyncio.run(main(parser.parse_args().output.resolve()))
