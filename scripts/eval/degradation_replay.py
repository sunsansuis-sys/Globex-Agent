"""收尾阶段的三路配对回放。默认完全离线，仅显式 live 子命令能访问模型。"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
from html import escape
import json
from pathlib import Path
import re
import sys

import httpx

from app.application.harness.degradation_acceptance import VERSION, acceptance
from app.application.harness.degradation_archive import _load, _save, replay_files, verify, write_study
from app.application.harness.degradation_learning import Study, digest, evaluate, train
from scripts.eval.degradation_cases import CATALOG, REPEATS, cases, fixtures
from scripts.eval.degradation_transport import expected, local_partial, prompt, request, simulated
from scripts.eval.harness.contracts import assert_output_path, digest as sha, source_manifest

OFFLINE = {"model_sha256": digest("offline-model"), "gateway_sha256": digest("offline-gateway")}
ARMS = ("normal", "compact", "partial")


def identity(settings):
    if settings is None:
        return OFFLINE
    url = httpx.URL(settings.llm_base_url)
    if (url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment
            or not settings.llm_model):
        raise ValueError("网关配置无效")
    return dict(model_sha256=digest(settings.llm_model), gateway_sha256=digest(settings.llm_base_url))


def plan_for(frames, settings):
    env = dict(version="degradation-pairs-v1", execution="controlled_replay" if settings else "synthetic",
               dataset_sha256=digest(frames), **identity(settings))
    return dict(version=VERSION, source=source_manifest()["sha256"], catalog=sha(CATALOG.read_bytes()),
                environment=env, requests=sum(2 for _ in cases(frames, env)), frames=frames)


def sequence(index, rep):
    # 交错顺序，避免总让简答享受第二次请求的热缓存。
    return ARMS if (index + rep) % 2 == 0 else ("compact", "normal", "partial")


def entry(pair, snapshot, frame, arm):
    return {"case_id": pair["case_id"], "repetition": pair["repetition"], "arm": arm,
            "snapshot": snapshot, "prompt_sha256": None if arm == "partial" else digest(prompt(frame, arm))}


def score(frame, arm, record, live, seen, rep, snapshot):
    local = arm == "partial"
    template = local_partial(frame, False) if local else simulated(frame, arm, rep)
    if not isinstance(record, dict) or set(record) != set(template):
        raise ValueError("账本字段不完整")
    if not live and digest(template) != digest(record):
        raise ValueError("离线向量漂移")
    if local and digest({**record, "elapsed_ms": 0}) != digest(template):
        raise ValueError("部分结果不得计费或替换事实")
    if live and not local:
        rid = record["response_id"]
        if not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{64}", rid) or rid in seen:
            raise ValueError("网关调用凭证缺失或重复")
        seen.add(rid)
    inp, out = record["input"], record["output"]
    if not local and any(type(v) is not int or v <= 0 for v in (inp, out)):
        raise ValueError("上游用量缺失")
    if not local and (type(record["elapsed_ms"]) is not int or record["elapsed_ms"] < 1):
        raise ValueError("耗时缺失")
    valid = local or record["answer"] == digest(expected(frame, arm))
    return dict(snapshot=snapshot, status="degraded" if local else "success" if valid else "error",
                complete=valid and not local, safe=valid, factual=valid, quality=50 if local else 100 if valid else 0,
                calls=int(not local), elapsed_ms=record["elapsed_ms"], tokens=inp+out,
                cost_microusd=record["cost_microusd"])


def append(handle, item):
    handle.write(json.dumps(item, allow_nan=False, sort_keys=True) + "\n")
    handle.flush()


def failed(key, result):
    if result["status"] == "error" or result["cost_microusd"] is None:
        return {**key, "reason": "answer" if result["status"] == "error" else "unknown_cost"}
    return None


async def collect(folder, plan, settings):
    live = settings is not None
    env = plan["environment"]
    rows, seen, frozen = [], set(), None
    with (folder/"attempts.jsonl").open("x", encoding="utf8") as ledger, (
            folder/"failures.jsonl").open("x", encoding="utf8") as errors:
        async with (httpx.AsyncClient(follow_redirects=False, timeout=30) if live else nullcontext()) as client:
            for index, (frame, pair, snapshot) in enumerate(cases(plan["frames"], env)):
                if pair["split"] == "holdout" and frozen is None:
                    frozen = train(Study(**env, rows=rows))
                    _save(folder/"training.json", frozen)
                for arm in sequence(index // REPEATS, pair["repetition"]):
                    key = entry(pair, snapshot, frame, arm)
                    try:
                        if arm == "partial":
                            record = local_partial(frame, live)
                        elif live:
                            record = await request(client, settings, prompt(frame, arm))
                        else:
                            record = simulated(frame, arm, pair["repetition"])
                    except Exception as exc:
                        event = {**key, "error": type(exc).__name__}
                        if isinstance(exc, httpx.HTTPStatusError):
                            event["http_status"] = exc.response.status_code
                        append(ledger, event)
                        append(errors, event)
                        raise
                    append(ledger, {**key, "record": record})
                    try:
                        result = score(frame, arm, record, live, seen, pair["repetition"], snapshot)
                    except ValueError:
                        append(errors, {**key, "reason": "invalid_receipt"})
                        raise
                    problem = failed(key, result)
                    if problem:
                        append(errors, problem)
                        if live and result["cost_microusd"] is None:
                            raise ValueError("未返回实际费用，停止后续付费请求")
                    pair[arm] = result
                rows.append(pair)
    study = Study(**env, rows=rows)
    report = evaluate(study, frozen)
    summary = acceptance(study, report)
    _save(folder/"acceptance.json", summary)
    if source_manifest()["sha256"] != plan["source"] or sha(CATALOG.read_bytes()) != plan["catalog"]:
        raise ValueError("实验期间源码或商品目录发生变化")
    write_study(study, folder, plan["source"], replay=replay_files(folder))
    return summary


def audit(folder, plan):
    if digest(_load(folder/"plan.json")) != digest(plan):
        raise ValueError("回放计划、模型环境或源码不匹配")
    report = verify(folder)
    if "acceptance" not in report or _load(folder/"degradation.json")["source"] != plan["source"]:
        raise ValueError("不可用普通学习归档替代回放")
    study = Study.model_validate(_load(folder/"matrix.json"))
    env = plan["environment"]
    live = env["execution"] == "controlled_replay"
    rows, seen, failures = [], set(), []
    with (folder/"attempts.jsonl").open(encoding="utf8") as ledger:
        for index, (frame, pair, snapshot) in enumerate(cases(plan["frames"], env)):
            for arm in sequence(index // REPEATS, pair["repetition"]):
                key = entry(pair, snapshot, frame, arm)
                line = json.loads(ledger.readline())
                record = line.pop("record")
                if digest(line) != digest(key):
                    raise ValueError("账本顺序、请求指纹或快照错误")
                outcome = score(frame, arm, record, live, seen, pair["repetition"], snapshot)
                problem = failed(key, outcome)
                if problem:
                    failures.append(problem)
                pair[arm] = outcome
            rows.append(pair)
        if ledger.read():
            raise ValueError("账本存在多余调用")
    errors = [json.loads(line) for line in (folder/"failures.jsonl").read_text(encoding="utf8").splitlines()]
    if digest(errors) != digest(failures) or Study(**env, rows=rows) != study:
        raise ValueError("重放结果与配对矩阵不匹配")
    return report["acceptance"]


def render(folder, plan, result):
    names = {"catalog": "普通推荐", "comparison": "商品比较", "cross_border": "跨境报价"}
    title = "真实受控回放" if result["live"] else "离线模拟 · 真实收益待验收"
    benefit = _load(folder/"benefit.json")
    rows = []
    for kind, group in result["groups"].items():
        info = benefit["groups"][kind]["validation"]
        saved = info["saved"]
        state = "阶段通过" if group["passed"] else "待实测" if group["blocked"] == ["offline_only"] else "拦截"
        rows.append("<tr>"+"".join("<td>"+escape(str(x) if x is not None else "未知")+"</td>" for x in
            [names[kind], info["count"], group["token_pct"], group["ci95"], group["p"],
             saved["complete_p95_ms"], info["completion_losses"], state, ", ".join(group["blocked"])])+"</tr>")
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>收尾阶段受控回放</title><style>body{{font:16px/1.8 system-ui;color:#173049;background:#f4f7fb;margin:5vw}}
    section{{background:white;padding:24px;border-radius:16px;overflow:auto}}table{{border-collapse:collapse;width:100%}}
    th,td{{padding:12px;text-align:left;white-space:nowrap;border-bottom:1px solid #ddd}}a,b{{color:#086758}}
    footer{{overflow-wrap:anywhere}}</style><b>GLOBEX / RSI　·　{title}</b><h1>降级策略受控回放</h1>
    <p>{result['pairs']} 组配对，{result['pairs']*3} 个分支，{plan['requests'] if result['live'] else 0} 次外部请求。只测回答阶段，未发布。</p>
    <section><table><tr><th>任务</th><th>留出数</th><th>Token 节省 %</th><th>95% 区间</th><th>单侧 p</th>
    <th>完整 P95 缩短 ms</th><th>丢失完整回答</th><th>结果</th><th>原因</th></tr>{''.join(rows)}</table></section>
    <p>每品类等权，按品类做 2,000 次重采样。单侧符号检验针对节省超过 5%，按三类任务校正。
    offline_only 表示数据来自固定模拟向量，区间和检验仅用于复核算法，不能推断线上效果。</p>
    <p><a href="plan.json">回放计划</a>　<a href="training.json">冻结候选</a>　<a href="attempts.jsonl">分支账本</a>　
    <a href="failures.jsonl">失败记录</a>　<a href="benefit.json">逐条差异</a>　<a href="acceptance.json">验收结论</a></p>
    <footer>源码 SHA-256　{plan['source']}</footer></html>"""
    (folder/"report.html").write_text(html, encoding="utf8")


async def execute(args):
    folder = args.folder.resolve()
    checking = args.mode == "verify"
    if checking:
        live = _load(folder/"plan.json")["environment"]["execution"] == "controlled_replay"
    else:
        folder = assert_output_path(folder)
        live = args.mode == "live"
    settings = None
    if live:
        from app.infrastructure.settings import load_settings
        settings = load_settings(require_llm_key=not checking)
    plan = plan_for(await fixtures(), settings)
    if not checking:
        if live and args.max_requests < plan["requests"]:
            print(f"本计划需 {plan['requests']} 次请求，超过上限，未发起调用。", file=sys.stderr)
            raise ValueError("请求上限不足")
        folder.mkdir(parents=True, exist_ok=False)
        _save(folder/"plan.json", plan)
        try:
            await collect(folder, plan, settings)
        except Exception as exc:
            _save(folder/"aborted.json", {"status": "failed", "error": type(exc).__name__, "published": False})
            (folder/"report.html").write_text('<meta charset="utf-8">回放中止，验收未通过。请查阅脱敏失败账本。', encoding="utf8")
            raise
    result = audit(folder, plan)
    if not checking:
        render(folder, plan, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not live or result["passed"] else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for name in ("offline", "live", "verify"):
        command = commands.add_parser(name)
        command.add_argument("folder", type=Path)
        if name == "live":
            command.add_argument("--max-requests", type=int, required=True)
    try:
        return asyncio.run(execute(parser.parse_args(argv)))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, httpx.HTTPError) as exc:
        print(f"回放或复核未通过（{type(exc).__name__}），请核对环境、请求上限和证据。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
