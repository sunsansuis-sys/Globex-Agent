"""第十九阶段。开发矩阵先封存，独立验证只能否决，不能在留出集上试跑整个网格。"""
import argparse
import asyncio
from pathlib import Path

from app.application import rsi_retention as r
from app.application.rsi_benchmark import ROOT, load, read, sha
from app.domain.learning import digest, canonical
from app.domain.rsi_benchmark import require
from scripts import rsi_benchmark as previous
from scripts.eval.harness.contracts import assert_output_path, write_json

NAMES = [r.REFERENCE, *r.GRID]
FILES = ("development.json", "choice.json", "seal.json")
REPLAY = dict(original="dev", historical="historical", regression="unseen")


def seal(cases, raw, choice):
    return dict(version="rsi-retention-v2", grid=r.GRID, source=digest(previous.fingerprint()),
                cli=sha(read(ROOT/"scripts/rsi_retention.py")), dev=digest(cases),
                matrix=digest(raw), choice=digest(choice), holdout=r.HOLDOUT, reviewed=r.REVIEWED)


def verify_choice(folder):
    folder = Path(folder).absolute()
    products, cases = r.development()
    raw = load(folder/FILES[0])
    choice = r.select(cases, r.scores(products, cases, NAMES, raw))
    expected = seal(cases, raw, choice)
    require(digest(choice) == digest(load(folder/FILES[1])) and digest(expected) == digest(load(folder/FILES[2])),
            "开发选择或代码已变化")
    return choice, expected


async def select(output):
    folder = assert_output_path(output)
    folder.mkdir(parents=True)
    products, cases = r.development()
    raw = await r.measure(products, cases, NAMES)
    write_json(folder/FILES[0], raw)
    choice = r.select(cases, r.scores(products, cases, NAMES, raw))
    write_json(folder/FILES[1], choice)
    write_json(folder/FILES[2], seal(cases, raw, choice))
    return verify_choice(folder)[0]


def plan(choice, lock, groups, benchmark):
    return dict(version=lock["version"], seal=digest(lock), benchmark=benchmark,
                arms=list(dict.fromkeys([r.REFERENCE, choice["selected"]])),
                groups={k:digest(v) for k,v in groups.items()}, primary="blind", learning_allowed=False)


def replay(cases, products, matches, baseline, selected):
    """原样核对两次 BM25，另列旧字段候选退步题的恢复情况和未继承的优势。"""
    raw = {(v["id"], v["arm"]): v["hits"] for v in matches}
    require(all(row["hits"] == raw[row["id"],"baseline"] for row in baseline if row["policy"]==r.REFERENCE),
            "BM25 复测不一致")
    scores = [[r.bench.scorer.evaluate_case(c,raw[c["id"],arm],products) for c in cases]
              for arm in r.bench.ARMS]
    def lost(a, b):
        return {f["id"] for f in r.bench.paired_scores(a,b)["failures"] if f["lost"]}
    old_losses = lost(*scores)
    return dict(previous_losses=len(old_losses), restored=len(old_losses-lost(scores[0],selected)),
                vs_field_lost=len(lost(scores[1],selected)))


def summarize(choice, frozen, groups, products, extended, raw, history):
    require(set(raw)==set(groups), "分区矩阵不全")
    reports, diagnostics, kinds = {}, {}, {}
    selected = choice["selected"]
    for key, cases in groups.items():
        catalog = extended.get(key, products)
        scores = r.scores(catalog, cases, frozen["arms"], raw[key])
        a,b = scores[r.REFERENCE],scores[selected]
        reports[key] = r.compare(a,b)
        if key in REPLAY:
            diagnostics[key] = replay(cases, products, [h for h in history if h["split"]==REPLAY[key]],
                                      raw[key]["rows"], b)
        if key in ("blind","reviewed","regression"):
            kinds[key] = {kind:r.compare(*[[item for item in arm if item["kind"]==kind] for arm in (a,b)])
                          for kind in ("direct","scenario","empty")}
    return dict(id=digest(frozen), selected=selected, decision=r.decide(selected,reports), reports=reports,
                diagnostics=diagnostics, kinds=kinds, development=choice["comparisons"],
                external_requests=0, published=False, benefit_confirmed=False, learning_allowed=False)


def verify_study(folder, benchmark=None):
    folder = Path(folder).absolute()
    if benchmark is None:
        benchmark = previous.verify(folder)["id"]
    choice, lock = verify_choice(folder)
    groups, products, extended = r.cohorts()
    frozen = plan(choice, lock, groups, benchmark)
    meta = load(folder/"retention.json")
    raw = load(folder/"retention-matrix.json")
    require(digest(frozen)==digest(load(folder/"retention-plan.json"))==meta["plan"]
            and digest(raw)==meta["matrix"], "验证计划或测量变化")
    report = summarize(choice, frozen, groups, products, extended, raw, load(folder/"matrix.json"))
    require(digest(report)==digest(load(folder/"retention-summary.json"))==meta["report"], "验证报告不符")
    return report


async def assess(output, selection):
    selection = Path(selection).absolute()
    choice, lock = verify_choice(selection)
    groups, products, extended = r.cohorts()
    folder = assert_output_path(output)
    benchmark = await previous.run(folder)
    try:
        for name in FILES:
            write_json(folder/name, load(selection/name))
        frozen = plan(choice, lock, groups, benchmark["id"])
        write_json(folder/"retention-plan.json", frozen)
        raw = {k:await r.measure(extended.get(k, products), cases, frozen["arms"])
               for k,cases in groups.items()}
        write_json(folder/"retention-matrix.json", raw)
        report = summarize(choice, frozen, groups, products, extended, raw, load(folder/"matrix.json"))
        write_json(folder/"retention-summary.json", report)
        write_json(folder/"retention.json", dict(plan=digest(frozen), matrix=digest(raw), report=digest(report)))
        return verify_study(folder)
    except BaseException as exc:
        write_json(folder/"failure.json", dict(stage="retention", error=type(exc).__name__, published=False))
        raise


def public(report):
    fields = ("count","family_delta_pp","interval_pp","lost","retained","protected","losses","wins",
              "expanded","retries","recovered","blocked","metrics","families","improved_families")
    return dict(selected=report["selected"], decision=report["decision"], diagnostics=report["diagnostics"],
                groups={k:{f:v[f] for f in fields} for k,v in report["reports"].items()},
                development={k:{f:v[f] for f in ("blocked","family_delta_pp","losses","wins")}
                             for k,v in report["development"].items()},
                scenarios={k:{f:v["scenario"][f] for f in ("count","family_delta_pp","wins","losses")}
                           for k,v in report["kinds"].items()}, published=False, benefit_confirmed=False)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--select", type=Path)
    mode.add_argument("--assess", type=Path)
    mode.add_argument("--verify", type=Path)
    parser.add_argument("--selection", type=Path)
    args = parser.parse_args()
    if bool(args.assess) != bool(args.selection):
        parser.error("--assess 与 --selection 必须一起使用")
    if args.select:
        print(canonical(asyncio.run(select(args.select))))
    else:
        result = verify_study(args.verify) if args.verify else asyncio.run(assess(args.assess,args.selection))
        print(canonical(public(result)))
