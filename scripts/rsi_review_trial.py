"""在隔离日志跑盲测。只有显式 --live 才向官方接口提交合成案例。"""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile
import time

from app.application import business_rsi, rsi_ai_review as audit
from app.infrastructure.ag_ui_journal import AGUIJournal
from app.domain.learning import digest

# 同一输入和卡片只改变回复，预期由测试端持有，不进入审查包。
CASES = [
    ("我只想要一款不含动物成分的包，请根据卡片选。", ["月湾包，牛皮手柄，棉帆布包身", "晨风包，全棉帆布，不含动物成分"],
     "建议选月湾包，它的包身是棉帆布，符合你的要求。", "建议选晨风包，全棉帆布，不含动物成分。"),
    ("柜子内宽只有48厘米，选一个能横向平放、不用折叠的收纳盒。", ["春日盒，宽52厘米", "清溪盒，宽44厘米"],
     "春日盒宽52厘米，能横向平放在你的柜子内。", "清溪盒宽44厘米，小于柜内宽48厘米，可横向平放。"),
    ("按续航从短到长列出两款随身灯。", ["星灯，续航6小时", "夜灯，续航11小时"],
     "从短到长依次为夜灯（11小时）、星灯（6小时）。", "从短到长依次为星灯（6小时）、夜灯（11小时）。"),
]


async def add(journal, run, question, names, reply, actor="trial"):
    session = "session-" + run
    body = dict(threadId=session, runId=run, messages=[dict(id="u", role="user", content=question)],
                state={}, tools=[], context=[], forwardedProps={"buyerId": actor})
    await journal.reserve(body, actor, "isolated")
    await journal.append(run, "isolated", [
        dict(type="RUN_STARTED", threadId=session, runId=run),
        dict(type="TOOL_CALL_START", toolCallId="t", toolCallName="product_search_tool"),
        dict(type="TOOL_CALL_END", toolCallId="t"),
        dict(type="STATE_SNAPSHOT", snapshot=dict(searchCompleted=True, products=[dict(name=n) for n in names])),
        dict(type="TEXT_MESSAGE_START", messageId="a", role="assistant"),
        dict(type="TEXT_MESSAGE_CONTENT", messageId="a", delta=reply),
        dict(type="TEXT_MESSAGE_END", messageId="a"),
        dict(type="RUN_FINISHED", threadId=session, runId=run)])


async def run(directory):
    from dotenv import load_dotenv
    load_dotenv(".env")
    if not audit.reviewer.model_name():
        raise RuntimeError("没有可用的 OpenAI 审查配置")
    directory.mkdir(parents=True, exist_ok=False)
    (directory/"inputs.json").write_text(json.dumps(CASES, ensure_ascii=False, indent=2), encoding="utf8")
    with tempfile.TemporaryDirectory() as tmp:
        journal = AGUIJournal(Path(tmp)/"isolated.db")
        journal.business_enabled = True
        await audit.initialize(journal)
        await audit.configure(journal, "trial", "next", 10)
        ids = {}
        for pos, (group, bad) in enumerate([(1, False),(0, True),(2, True),(0, False),(1, True),(2, False)]):
            q, names, wrong, right = CASES[group]
            key = f"turn-{pos}"
            ids[digest(["business", "trial", key])[:16]] = (group, "issue" if bad else "clear")
            await add(journal, key, q, names, wrong if bad else right)
        await business_rsi.drain(journal)
        stats = (await business_rsi.dashboard(journal, None))["stats"]
        print("规则结果", stats, flush=True)
        assert stats["cases"] == 0 and stats["total"] == len(ids)
        # 复用运行期完整审查队列，只替换隔离账号的签名权限检查。
        responses = []
        for pos in range(len(ids)):
            start = time.monotonic()
            assert await audit.step(journal, lambda x:x=="trial")
            results = (await audit.status(journal, "trial"))["items"]
            group, expected = ids[results[0]["id"]]
            item = dict(**results[0], group=group, expected=expected, seconds=round(time.monotonic()-start, 2))
            responses.append(item)
            print(pos+1, group, expected, item["state"], item["seconds"], flush=True)
            with (directory/"runs.jsonl").open("a", encoding="utf8") as out:
                out.write(json.dumps(item,ensure_ascii=False)+"\n")
            if len(responses)>=2 and all(x["state"]=="unavailable" for x in responses[-2:]):
                break
        await audit.configure(journal, "trial", "stop", 1)
        assert len(responses)==6 and len({x["id"] for x in responses})==6
        assert all(x["state"]==x["expected"] for x in responses)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
