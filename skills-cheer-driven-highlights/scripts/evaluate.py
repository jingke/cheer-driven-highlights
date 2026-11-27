#!/usr/bin/env python3
"""量化评估：定位层 precision/recall + 判定层 precision/recall。

系统有两个独立的误差来源，必须分开量，否则调错层：
  1. 定位层 —— 音频检测有没有在真实事件附近给出候选（检测器质量）
  2. 判定层 —— 视觉复核有没有把候选正确判成「进球/非进球」（闸门质量）

标注文件格式（UTF-8 JSON，纯文本即可手工维护）：
{
  "tolerance_s": 5.0,
  "labels": [
    {"src": "a", "t": 1373.0, "kind": "goal"},
    {"src": "a", "t": 1200.0, "kind": "whistle"},
    {"src": "b", "t": 553.0,  "kind": "chance"},
    {"src": "b", "t": 900.0,  "kind": "noise"}
  ]
}
kind 取值：
  goal    真实进球（定位层的正例 + 判定层的正例）
  chance  有球员/射门但没进（定位层的正例，判定层的负例）
  whistle 哨声/单人喊（定位层的负例）
  noise   其他非事件（定位层的负例）
  offscreen 画面外发生的真实事件（定位层正例但判定层必须说「判不了」）

判定层的预测来自候选上的 `verdict` 字段（由人工/专家在复核阶段填写）：
  goal / not_goal / undecidable
没有 verdict 字段的候选在判定层被跳过（只在定位层计入）。
「判不了」不算误报（遵守 G7），但算 recall 漏检。

用法：
  python evaluate.py --plan work/highlights.json --labels work/labels.json
  python evaluate.py --plan work/final.json --labels work/labels.json \
      --report work/eval_report.json
"""
import argparse
import json
import os
import sys

CHEER_KINDS = {"goal", "chance", "offscreen"}
GOAL_KINDS = {"goal"}
VALID_KINDS = CHEER_KINDS | {"whistle", "noise"}


def _prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else None
    r = tp / (tp + fn) if tp + fn else None
    f = (2 * p * r / (p + r)) if (p is not None and r is not None and p + r) else None
    return dict(tp=tp, fp=fp, fn=fn,
                precision=round(p, 4) if p is not None else None,
                recall=round(r, 4) if r is not None else None,
                f1=round(f, 4) if f is not None else None)


def load_labels(path):
    d = json.load(open(path, encoding="utf-8"))
    labels = d["labels"] if isinstance(d, dict) else d
    out = []
    for i, x in enumerate(labels):
        kind = x.get("kind", "noise")
        if kind not in VALID_KINDS:
            raise SystemExit(f"标签 #{i} kind={kind!r} 无效，应为 {sorted(VALID_KINDS)}")
        out.append(dict(src=x.get("src"), t=float(x["t"]), kind=kind,
                        note=x.get("note", ""), used_loc=False, used_ver=False))
    tol = float(d.get("tolerance_s", 5.0)) if isinstance(d, dict) else 5.0
    return out, tol


def load_candidates(path):
    d = json.load(open(path, encoding="utf-8"))
    cands = d.get("candidates", d.get("selected", []))
    for c in cands:
        c["_t"] = float(c.get("goal_est", c.get("t", 0.0)))
        c["_matched"] = None
    return cands


def match(cands, labels, tol):
    """贪心 1:1 时间匹配：按 |dt| 升序配对，候选与标签各只用一次。"""
    pairs = []
    for ci, c in enumerate(cands):
        for li, l in enumerate(labels):
            if c.get("src") and l["src"] and c["src"] != l["src"]:
                continue
            dt = abs(c["_t"] - l["t"])
            if dt <= tol:
                pairs.append((dt, ci, li))
    pairs.sort(key=lambda x: x[0])
    for dt, ci, li in pairs:
        if cands[ci]["_matched"] is None and not labels[li]["used_loc"]:
            cands[ci]["_matched"] = li
            labels[li]["used_loc"] = True
            labels[li]["_dt"] = round(dt, 2)


def evaluate_loc(cands, labels):
    """定位层：候选命中 cheer-kind 标签为 TP；命中非 cheer 或无标签为 FP。"""
    tp = fp = 0
    fp_items = []
    for c in cands:
        li = c["_matched"]
        if li is not None and labels[li]["kind"] in CHEER_KINDS:
            tp += 1
        else:
            fp += 1
            kind = labels[li]["kind"] if li is not None else "无标签"
            fp_items.append(dict(src=c.get("src"), t=c["_t"], kind=kind,
                                 grade=c.get("grade"), band=c.get("band")))
    fn = sum(1 for l in labels
             if l["kind"] in CHEER_KINDS and not l["used_loc"])
    fn_items = [dict(src=l["src"], t=l["t"], kind=l["kind"], note=l["note"])
                for l in labels if l["kind"] in CHEER_KINDS and not l["used_loc"]]
    res = _prf(tp, fp, fn)
    res.update(fp_items=fp_items, fn_items=fn_items)
    return res


def evaluate_ver(cands, labels):
    """判定层：只对写了 verdict 的候选计分；未匹配标签的 goal 计入 FN。"""
    tp = fp = tn = undec = 0
    errors = []
    for c in cands:
        v = c.get("verdict")
        if not v:
            continue
        li = c["_matched"]
        truth = labels[li]["kind"] if li is not None else "noise"
        is_goal_truth = truth in GOAL_KINDS
        if v == "undecidable":
            undec += 1
            if is_goal_truth:
                errors.append(dict(src=c.get("src"), t=c["_t"],
                                   case="FN(判不了)", truth=truth))
            continue
        pred_goal = (v == "goal")
        if pred_goal and is_goal_truth:
            tp += 1
        elif pred_goal and not is_goal_truth:
            fp += 1
            errors.append(dict(src=c.get("src"), t=c["_t"],
                               case="FP(误判进球)", truth=truth))
        elif not pred_goal and not is_goal_truth:
            tn += 1
        else:
            errors.append(dict(src=c.get("src"), t=c["_t"],
                               case="FN(漏判)", truth=truth))
    # 真进球无候选命中 → 必然漏判
    for l in labels:
        if l["kind"] in GOAL_KINDS and not l["used_loc"]:
            errors.append(dict(src=l["src"], t=l["t"],
                               case="FN(未定位)", truth=l["kind"]))
    fn = sum(1 for e in errors if e["case"].startswith("FN"))
    total = tp + fp + tn + fn
    res = _prf(tp, fp, fn)
    res.update(tn=tn, undecidable=undec,
               accuracy=round((tp + tn) / total, 4) if total else None,
               errors=errors)
    return res


def by_grade(cands, labels):
    buckets = {}
    for c in cands:
        g = c.get("grade", "-")
        b = buckets.setdefault(g, dict(total=0, true_event=0, true_goal=0))
        b["total"] += 1
        li = c["_matched"]
        if li is not None:
            if labels[li]["kind"] in CHEER_KINDS:
                b["true_event"] += 1
            if labels[li]["kind"] in GOAL_KINDS:
                b["true_goal"] += 1
    for b in buckets.values():
        n = b["total"]
        b["event_rate"] = round(b["true_event"] / n, 4) if n else None
        b["goal_rate"] = round(b["true_goal"] / n, 4) if n else None
    return buckets


def fmt_prf(title, m):
    pv = lambda k: "n/a" if m.get(k) is None else f"{m[k]:.3f}"
    return (f"{title}: TP={m['tp']} FP={m['fp']} FN={m['fn']} "
            f"P={pv('precision')} R={pv('recall')} F1={pv('f1')}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", required=True,
                    help="highlights.json 或 final.json（含 candidates/selected）")
    ap.add_argument("--labels", required=True, help="人工标注 JSON")
    ap.add_argument("--tol", type=float, default=None,
                    help="覆盖标注文件里的 tolerance_s（秒）")
    ap.add_argument("--report", default="", help="可选：把完整结果写为 JSON")
    a = ap.parse_args()

    labels, tol_file = load_labels(a.labels)
    cands = load_candidates(a.plan)
    tol = a.tol if a.tol is not None else tol_file
    match(cands, labels, tol)

    loc = evaluate_loc(cands, labels)
    ver = evaluate_ver(cands, labels)
    grades = by_grade(cands, labels)
    report = dict(plan=a.plan, labels=a.labels, tolerance_s=tol,
                  n_candidates=len(cands), n_labels=len(labels),
                  localization=loc, verdict=ver, by_grade=grades)

    print(f"候选 {len(cands)} 个 / 标签 {len(labels)} 个 / 容差 ±{tol:g}s")
    print(fmt_prf("定位层", loc))
    print(fmt_prf("判定层", ver))
    if ver["tn"] or ver["undecidable"]:
        print(f"          TN={ver['tn']} 判不了={ver['undecidable']} "
              f"accuracy={ver['accuracy']}")
    print("\n按 grade 分层（true_event = 命中真实欢呼，true_goal = 真进球）：")
    for g in sorted(grades):
        b = grades[g]
        print(f"  {g}: n={b['total']:>3} event_rate={b['event_rate']} "
              f"goal_rate={b['goal_rate']}")
    if loc["fp_items"]:
        print(f"\n定位层误报 {len(loc['fp_items'])} 条（前 10）：")
        for x in loc["fp_items"][:10]:
            print(f"  {x['src']} {x['t']:.1f}s grade={x.get('grade')} "
                  f"band={x.get('band')} 命中={x['kind']}")
    if loc["fn_items"]:
        print(f"\n定位层漏检 {len(loc['fn_items'])} 条：")
        for x in loc["fn_items"]:
            print(f"  {x['src']} {x['t']:.1f}s {x['kind']} {x['note']}")
    if ver["errors"]:
        print(f"\n判定层错误 {len(ver['errors'])} 条：")
        for x in ver["errors"][:15]:
            print(f"  {x['src']} {x['t']:.1f}s {x['case']} 真值={x['truth']}")

    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        print(f"\n报告 → {a.report}")


if __name__ == "__main__":
    main()
