#!/usr/bin/env python3
"""实际执行“两券抽验委托”场景并保存记录：可签、接班后不能承诺、反事实。"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from demo_lib import Recorder  # noqa: E402

STATE = ROOT / "state" / "sampling"
OUT = ROOT / "records" / "sampling-guarantee.md"

AGREEMENT = "inputs/archiving-agreement.json"
CHECKINS = "inputs/volume-checkins.json"
COMMISSION = "inputs/sampling-commission.json"
COMMISSION_FOLLOWUP = "inputs/sampling-commission-followup.json"
COMMISSION_BUDGET1 = "inputs/sampling-commission-budget1.json"
ORDER_M2 = "orders/M2-gen6.json"


def load_state() -> dict:
    return json.loads((STATE / "controller-state.json").read_text(encoding="utf-8"))


def main() -> int:
    rec = Recorder(
        "抽验保证：两张券、欠检两册的委托最坏会漏过多少",
        "本记录由 `scripts/sampling_demo.py` 实际执行生成；所有册及状态都是合成数据。\n\n"
        "**结论先行**：馆层、校层各两册、至少两册欠检、只有两张券（每查一册耗一券）时，"
        "唯一可签的配置是两边各抽一册，完全漏过的最坏概率恰为 **1/4**"
        "（只在坏册一边各一本时才有机会全漏）。接班版让校层多出一册后，"
        "仍只有两张券，最好的分配也只能压到 1/3，委托不能承诺；"
        "即便错按旧的两册对两册受理、把预算降到一券，同样不能承诺。",
    )
    shutil.rmtree(STATE, ignore_errors=True)

    rec.run(["init", "--force"], state_dir=STATE, note="同一起点：乙机第五代在岗")
    rec.run(
        ["install", ORDER_M2],
        state_dir=STATE,
        note="先办旧更新工单：第六代写入备槽 b，等待试启（在岗仍是第五代）",
    )

    rec.run(
        [
            "sampling-seal",
            "--machine", "M2",
            "--agreement", AGREEMENT,
            "--checkins", CHECKINS,
        ],
        state_dir=STATE,
        note="季结封存总体：馆层两册、校层两册；备槽条款和补证批次都明示",
    )
    state = load_state()
    pop1 = state["sampling"]["populations"]["2026Q4"]["versions"][0]
    rec.check(
        "版本 1 总体为馆层 2 册、校层 2 册",
        pop1["layer_sizes"] == {"馆层": 2, "校层": 2},
    )
    rec.check(
        "只在备槽适用的寄存条款未计入并给出原因",
        any(e["kind"] == "clause_not_on_duty" and "备槽" in e["reason"] for e in pop1["exclusions"]),
    )
    rec.check(
        "无法定位的入柜件整批先补证",
        any(q["kind"] == "unlocatable" for q in pop1["quarantined_batches"]),
    )
    rec.check("同一册的重打收据只算一个", len(pop1["deduped_receipts"]) == 1)

    rec.run(
        ["sampling-query", "--quarter", "2026Q4"],
        state_dir=STATE,
        note="库管视角：一期有哪些能抽的册、各在哪层、为何有的没计入",
    )

    audit = rec.run(
        [
            "sampling-audit",
            "--quarter", "2026Q4",
            "--min-bad", "2",
            "--samples", "馆层:1",
            "--samples", "校层:1",
        ],
        state_dir=STATE,
        note="稽核员核保：两边各抽一册时，完全漏过的最坏概率（精确分数）",
    )
    rec.check("最坏完全漏过概率恰为 1/4", "1/4" in audit.stdout)

    rec.run(
        ["sampling-plan", "--commission", COMMISSION],
        state_dir=STATE,
        note="委托核保：两张券、上界 1/4 —— 可签",
    )
    state = load_state()
    plan = state["sampling"]["commissions"]["AUD-2026Q4-01"]
    rec.check(
        "配置为馆、校各抽一册，总工时两券",
        plan["plan"]["allocation"] == {"馆层": 1, "校层": 1} and plan["plan"]["total_cost"] == 2,
    )

    rec.run(
        ["sampling-draw", "--commission-id", "AUD-2026Q4-01"],
        state_dir=STATE,
        note="订好后封一次抽签顺序，随机凭据写入内柜",
    )
    rec.run(
        ["sampling-reopen", "--commission-id", "AUD-2026Q4-01"],
        state_dir=STATE,
        note="出票人重开原季：选了什么、依据哪份总体",
    )
    rec.run(
        ["sampling-extract", "--commission-id", "AUD-2026Q4-01"],
        state_dir=STATE,
        note="承保批准从内柜提取实抽册号和原始随机凭据，并重算核对",
    )
    state = load_state()
    draw = state["sampling"]["commissions"]["AUD-2026Q4-01"]["draw"]
    rec.check("抽签顺序只封一次且可兑现", draw["status"] == "fulfillable")

    rec.run(
        ["boot", "M2", "--result", "pass", "--note", "旧更新工单的试启回执"],
        state_dir=STATE,
        note="照常试启：第六代接班，追溯实际槽变为 b",
    )
    rec.run(
        [
            "sampling-seal",
            "--machine", "M2",
            "--agreement", AGREEMENT,
            "--checkins", CHECKINS,
        ],
        state_dir=STATE,
        note="接班版重新封存：备槽条款开始适用，校层变为三册",
    )
    state = load_state()
    pop2 = state["sampling"]["populations"]["2026Q4"]["versions"][1]
    rec.check(
        "版本 2 总体校层变为 3 册",
        pop2["layer_sizes"] == {"馆层": 2, "校层": 3},
    )

    declined = rec.run(
        ["sampling-plan", "--commission", COMMISSION_FOLLOWUP],
        state_dir=STATE,
        expect=4,
        note="同一委托条款、仍只两张券：再聪明的分配也压不到 1/4",
    )
    rec.check("最好也只能压到 1/3，不能承诺", "1/3" in declined.stdout)

    stale = rec.run(
        [
            "sampling-plan",
            "--commission", COMMISSION_BUDGET1,
            "--population-version", "1",
        ],
        state_dir=STATE,
        expect=4,
        note="反事实：仍按两册对两册受理、预算降到一券 —— 也不能承诺",
    )
    rec.check("过期总体被显式标注", "不是当前封存总体" in stale.stdout)

    rec.write(OUT)
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
