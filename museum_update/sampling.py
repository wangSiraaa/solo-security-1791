"""离线备存册抽验保证：总体封存、最坏漏过概率、开库配置和一次性抽签。

委托条款把抽验建模为分层不放回抽样：

- 各层在本层实体册中等概率、不放回地抽事先固定的册数，层间抽签独立；
- 批中至少 D 册应受复检（坏册），其在各层的分布未知；
- 某一分布下“完全漏过”的概率 = 各层抽到的全是好册的概率之积；
- 稽核员按精确分数（fractions.Fraction）给出最坏概率及一种达到它的分布。

总体在季结时封存：按真实在岗读件组件和本季获准的归档约定，结合已经
点收入柜的实体册据。同一册有重打收据只算一个；不同存放层的同名册分开；
入柜件无法定位或层别互相抵触的，整个相关批次先补证，不计入总体。
"""
from __future__ import annotations

import itertools
import json
import random
import secrets
from fractions import Fraction
from math import comb
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .errors import StateError
from .security import canonical_json, sha256_bytes
from .store import Store, add_event, utc_now

AGREEMENT_SCHEMA = "museum-archiving-agreement/v1"
CHECKINS_SCHEMA = "museum-volume-checkins/v1"
COMMISSION_SCHEMA = "museum-sampling-commission/v1"
DRAW_SCHEMA = "museum-sampling-draw/v1"
DRAW_ALGORITHM = "python-random.Random-sample/v1"
MAX_ALLOCATIONS = 200000


# ---------------------------------------------------------------------------
# 精确分数的抽样数学
# ---------------------------------------------------------------------------


def layer_miss_factor(n: int, s: int, d: int) -> Fraction:
    """单层完全漏过因子：n 册中 d 册坏，不放回抽 s 册全是好册的概率。"""
    if s == 0:
        return Fraction(1)
    if n - d < s:
        return Fraction(0)
    return Fraction(comb(n - d, s), comb(n, s))


def miss_probability(
    layer_sizes: List[int], samples: List[int], bad_dist: List[int]
) -> Fraction:
    """给定坏册分布时，分层抽样完全漏过的精确概率。"""
    if not (len(layer_sizes) == len(samples) == len(bad_dist)):
        raise StateError("层数、抽数、坏册分布的长度必须一致")
    result = Fraction(1)
    for n, s, d in zip(layer_sizes, samples, bad_dist):
        if not (0 <= s <= n):
            raise StateError(f"抽数 {s} 超出层内实体册数 {n}")
        if not (0 <= d <= n):
            raise StateError(f"坏册数 {d} 超出层内实体册数 {n}")
        result *= layer_miss_factor(n, s, d)
    return result


def worst_case_miss(
    layer_sizes: List[int], samples: List[int], min_bad: int
) -> Tuple[Fraction, List[int]]:
    """完全漏过的最坏概率及一种达到它的坏册分布。

    坏册总数至少为 min_bad、在各层的分布未知。漏过因子随本层坏册数单调
    不增，所以最坏分布一定取坏册总数恰好等于 min_bad；用分层动态规划在
    精确分数上枚举分配，避免组合爆炸。
    """
    if len(layer_sizes) != len(samples):
        raise StateError("层数与抽数的长度必须一致")
    for n, s in zip(layer_sizes, samples):
        if not (0 <= s <= n):
            raise StateError(f"抽数 {s} 超出层内实体册数 {n}")
    if min_bad < 0:
        raise StateError("欠检下限不能为负")
    total = sum(layer_sizes)
    if min_bad > total:
        raise StateError(
            f"欠检下限 {min_bad} 超过总体册数 {total}，前提不可能成立，无法核保"
        )
    # dp[b] = (当前各层累计 b 册坏册时的最大漏过概率, 达到它的分布前缀)
    dp: Dict[int, Tuple[Fraction, Tuple[int, ...]]] = {0: (Fraction(1), ())}
    for n, s in zip(layer_sizes, samples):
        new: Dict[int, Tuple[Fraction, Tuple[int, ...]]] = {}
        for used, (value, prefix) in dp.items():
            for d in range(0, min(n, min_bad - used) + 1):
                key = used + d
                candidate = value * layer_miss_factor(n, s, d)
                if key not in new or candidate > new[key][0]:
                    new[key] = (candidate, prefix + (d,))
        dp = new
    best_value, best_dist = dp[min_bad]
    return best_value, list(best_dist)


def plan_allocation(
    layer_sizes: List[int],
    openable: List[int],
    costs: List[int],
    budget: int,
    min_bad: int,
    bound: Fraction,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """在满足保证上界的开库法中选总工时最少、再按层号顺序抽数最小的配置。

    返回 (最优配置或 None, 预算内最坏概率最小可达的配置)。最优配置为 None
    表示任何预算内的开库法都压不到上界，本次委托不能承诺。
    """
    ranges = [range(0, min(n, o) + 1) for n, o in zip(layer_sizes, openable)]
    combos = 1
    for r in ranges:
        combos *= len(r)
    if combos > MAX_ALLOCATIONS:
        raise StateError(f"候选开库法 {combos} 种，超出枚举上限 {MAX_ALLOCATIONS}")

    best: Optional[Dict[str, Any]] = None
    attainable: Optional[Dict[str, Any]] = None
    for samples in itertools.product(*ranges):
        cost = sum(s * c for s, c in zip(samples, costs))
        if cost > budget:
            continue
        worst, dist = worst_case_miss(layer_sizes, list(samples), min_bad)
        # 预算内可达上界：先比最坏概率，再让展示用的配置尽量多抽、层号顺序靠前。
        att_key = (worst, -sum(samples), list(samples))
        if attainable is None or att_key < attainable["key"]:
            attainable = {
                "key": att_key,
                "samples": list(samples),
                "worst": worst,
                "dist": dist,
            }
        if worst <= bound:
            key = (cost, list(samples))
            if best is None or key < best["key"]:
                best = {
                    "key": key,
                    "samples": list(samples),
                    "cost": cost,
                    "worst": worst,
                    "dist": dist,
                }
    if attainable is None:
        raise StateError("预算内没有任何可行开库法（预算或各层可开库册数为 0）")
    return best, attainable


# ---------------------------------------------------------------------------
# 输入文件：归档约定 / 实体册据 / 抽验委托
# ---------------------------------------------------------------------------


def _load_json_file(path: Path, schema: str, label: str) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StateError(f"{label}文件不存在: {path}") from exc
    except json.JSONDecodeError as exc:
        raise StateError(f"{label} JSON 无效 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise StateError(f"{label}顶层必须是 JSON 对象: {path}")
    if value.get("schema") != schema:
        raise StateError(f"{label} schema 应为 {schema}: {path}")
    return value


def load_agreement(path: str | Path) -> Dict[str, Any]:
    path = Path(path)
    agreement = _load_json_file(path, AGREEMENT_SCHEMA, "归档约定")
    if agreement.get("approved") is not True:
        raise StateError(f"归档约定未获准，不能用于封存总体: {path}")
    if not agreement.get("quarter"):
        raise StateError("归档约定缺少 quarter")
    clauses = agreement.get("clauses")
    if not isinstance(clauses, list) or not clauses:
        raise StateError("归档约定必须包含非空 clauses 清单")
    for clause in clauses:
        if not clause.get("clause_id") or not clause.get("layer"):
            raise StateError("每份寄存条款必须有 clause_id 和 layer")
        if not isinstance(clause.get("volumes"), list) or not clause["volumes"]:
            raise StateError(f"条款 {clause.get('clause_id')} 必须有非空 volumes")
        readers = clause.get("applies_to_readers")
        if not isinstance(readers, list) or not readers:
            raise StateError(f"条款 {clause.get('clause_id')} 必须声明 applies_to_readers")
    return agreement


def load_checkins(path: str | Path) -> Dict[str, Any]:
    path = Path(path)
    checkins = _load_json_file(path, CHECKINS_SCHEMA, "实体册据")
    batches = checkins.get("batches")
    if not isinstance(batches, list) or not batches:
        raise StateError("实体册据必须包含非空 batches 清单")
    for batch in batches:
        if not batch.get("batch_id"):
            raise StateError("每个入柜批次必须有 batch_id")
        receipts = batch.get("receipts")
        if not isinstance(receipts, list) or not receipts:
            raise StateError(f"批次 {batch.get('batch_id')} 必须有非空 receipts")
        for receipt in receipts:
            for field in ("receipt_id", "volume_id", "name", "layer"):
                if not receipt.get(field):
                    raise StateError(
                        f"批次 {batch.get('batch_id')} 的收据缺少 {field}"
                    )
    return checkins


def validate_commission(commission: Dict[str, Any]) -> None:
    """校验委托对象（文件或内存中的同一套规则）。"""
    if commission.get("schema") != COMMISSION_SCHEMA:
        raise StateError(f"抽验委托 schema 应为 {COMMISSION_SCHEMA}")
    if not commission.get("commission_id"):
        raise StateError("委托缺少 commission_id")
    if not commission.get("quarter"):
        raise StateError("委托缺少 quarter")
    min_bad = commission.get("min_bad")
    if not isinstance(min_bad, int) or min_bad < 1:
        raise StateError("委托的 min_bad（欠检下限）必须是正整数")
    try:
        bound = Fraction(str(commission.get("guarantee_bound")))
    except (ValueError, ZeroDivisionError) as exc:
        raise StateError("委托的保证上界无法按分数解读") from exc
    if not (Fraction(0) < bound <= 1):
        raise StateError("保证上界必须在 (0, 1] 区间内")
    budget = commission.get("budget")
    if not isinstance(budget, int) or budget < 0:
        raise StateError("委托的 budget（总预算）必须是非负整数")
    layers = commission.get("layers")
    if not isinstance(layers, list) or not layers:
        raise StateError("委托必须给出各层 layers 清单")
    seen = set()
    for layer in layers:
        name = layer.get("layer")
        if not name or name in seen:
            raise StateError("委托层名缺失或重复")
        seen.add(name)
        for field in ("openable", "cost_per_volume"):
            v = layer.get(field)
            if not isinstance(v, int) or v < 0:
                raise StateError(f"层 {name} 的 {field} 必须是非负整数")


def load_commission(path: str | Path) -> Dict[str, Any]:
    commission = _load_json_file(Path(path), COMMISSION_SCHEMA, "抽验委托")
    validate_commission(commission)
    return commission


# ---------------------------------------------------------------------------
# 总体封存
# ---------------------------------------------------------------------------


def _sampling_state(state: Dict[str, Any]) -> Dict[str, Any]:
    return state.setdefault("sampling", {"populations": {}, "commissions": {}})


def on_duty_reader(state: Dict[str, Any], machine_id: str) -> Tuple[str, str, int]:
    """追溯实际槽：返回 (在岗读件组件, 现役槽, 代次)。"""
    try:
        machine = state["machines"][machine_id]
    except KeyError as exc:
        raise StateError(f"未知机器号: {machine_id}") from exc
    active_slot = machine.get("active_slot")
    slot_info = machine.get("slots", {}).get(active_slot or "")
    if not active_slot or not slot_info:
        raise StateError(f"{machine_id} 没有可追溯到在岗读件组件的现役槽")
    generation = int(slot_info.get("generation", 0))
    return f"gen{generation}", active_slot, generation


def _reader_slots(machine: Dict[str, Any]) -> Dict[str, List[str]]:
    slots: Dict[str, List[str]] = {}
    for slot, info in machine.get("slots", {}).items():
        reader = f"gen{int(info.get('generation', 0))}"
        slots.setdefault(reader, []).append(slot)
    return slots


def _reader_text(readers: List[str]) -> str:
    return "、".join(f"第{r[3:]}代" for r in readers if r.startswith("gen"))


def seal_population(
    store: Store,
    state: Dict[str, Any],
    *,
    agreement_path: str | Path,
    checkins_path: str | Path,
    machine_id: str,
    base_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """季结封存总体：在岗读件组件 + 本季获准约定 + 已点收入柜册据。"""
    agreement_path = Path(agreement_path)
    checkins_path = Path(checkins_path)
    if base_dir is not None:
        if not agreement_path.is_absolute():
            agreement_path = base_dir / agreement_path
        if not checkins_path.is_absolute():
            checkins_path = base_dir / checkins_path
    agreement = load_agreement(agreement_path)
    checkins = load_checkins(checkins_path)
    quarter = str(agreement["quarter"])

    machine = state["machines"].get(machine_id)
    if machine is None:
        raise StateError(f"未知机器号: {machine_id}")
    reader, active_slot, generation = on_duty_reader(state, machine_id)
    reader_slots = _reader_slots(machine)

    agreement_digest = sha256_bytes(canonical_json(agreement))
    checkins_digest = sha256_bytes(canonical_json(checkins))

    # 1. 条款适用性：只计入在岗读件组件适用的寄存条款。
    applicable: Dict[Tuple[str, str], str] = {}
    all_covered: set = set()
    exclusions: List[Dict[str, Any]] = []
    for clause in agreement["clauses"]:
        layer = str(clause["layer"])
        for name in clause["volumes"]:
            all_covered.add((layer, str(name)))
        if reader in clause["applies_to_readers"]:
            for name in clause["volumes"]:
                applicable[(layer, str(name))] = str(clause["clause_id"])
            continue
        needed = [str(r) for r in clause["applies_to_readers"]]
        slots_having = sorted(
            {s for r in needed for s in reader_slots.get(r, [])}
        )
        standby = [s for s in slots_having if s != active_slot]
        if standby:
            reason = (
                f"该寄存条款仅适用于{_reader_text(needed)}读件组件；本机实际在岗为"
                f"第{generation}代（{active_slot} 槽），适用组件只在备槽 "
                f"{'、'.join(standby)}，本期不计入"
            )
        else:
            reason = (
                f"该寄存条款仅适用于{_reader_text(needed)}读件组件；本机任何槽都未装"
                f"该组件（在岗第{generation}代），本期不计入"
            )
        exclusions.append(
            {
                "kind": "clause_not_on_duty",
                "clause_id": str(clause["clause_id"]),
                "layer": layer,
                "volumes": [str(v) for v in clause["volumes"]],
                "reason": reason,
            }
        )

    # 2. 批次体检：层别互相抵触 -> 整个相关批次先补证。
    quarantined: List[Dict[str, Any]] = []
    quarantined_batch_ids: set = set()
    volume_claims: Dict[str, set] = {}
    for batch in checkins["batches"]:
        for receipt in batch["receipts"]:
            volume_claims.setdefault(str(receipt["volume_id"]), set()).add(
                (str(receipt["layer"]), str(receipt["name"]))
            )
    conflicting = {vid for vid, claims in volume_claims.items() if len(claims) > 1}
    for batch in checkins["batches"]:
        hit = [
            str(r["volume_id"])
            for r in batch["receipts"]
            if str(r["volume_id"]) in conflicting
        ]
        if hit:
            quarantined_batch_ids.add(batch["batch_id"])
            quarantined.append(
                {
                    "batch_id": batch["batch_id"],
                    "kind": "layer_conflict",
                    "volumes": sorted(set(hit)),
                    "reason": (
                        "同一入柜件的层别/册名互相抵触（"
                        + "、".join(sorted(set(hit)))
                        + "），整个相关批次先补证，不计入总体"
                    ),
                }
            )

    # 3. 批次体检：入柜件无法定位 -> 整个相关批次先补证。
    for batch in checkins["batches"]:
        if batch["batch_id"] in quarantined_batch_ids:
            continue
        lost = [
            str(r["volume_id"])
            for r in batch["receipts"]
            if not r.get("locator") or r.get("locatable") is False
        ]
        if lost:
            quarantined_batch_ids.add(batch["batch_id"])
            quarantined.append(
                {
                    "batch_id": batch["batch_id"],
                    "kind": "unlocatable",
                    "volumes": sorted(set(lost)),
                    "reason": (
                        "入柜件无法定位（"
                        + "、".join(sorted(set(lost)))
                        + "），整个相关批次先补证，不计入总体"
                    ),
                }
            )

    # 4. 点收：重打收据去重；不同存放层的同名册按 volume_id 自然分开。
    layers: Dict[str, List[Dict[str, Any]]] = {}
    deduped: List[Dict[str, Any]] = []
    seen_volumes: Dict[str, Dict[str, Any]] = {}
    checked_in_keys: set = set()
    for batch in checkins["batches"]:
        if batch["batch_id"] in quarantined_batch_ids:
            continue
        for receipt in batch["receipts"]:
            layer = str(receipt["layer"])
            name = str(receipt["name"])
            volume_id = str(receipt["volume_id"])
            checked_in_keys.add((layer, name))
            if (layer, name) not in applicable:
                if (layer, name) not in all_covered:
                    exclusions.append(
                        {
                            "kind": "not_in_agreement",
                            "layer": layer,
                            "volume": name,
                            "volume_id": volume_id,
                            "reason": "该册已点收入柜，但未见于本季获准归档约定的任何条款，不计入总体",
                        }
                    )
                continue
            if volume_id in seen_volumes:
                entry = seen_volumes[volume_id]
                entry["receipt_ids"].append(str(receipt["receipt_id"]))
                deduped.append(
                    {
                        "volume_id": volume_id,
                        "kept_receipt": entry["receipt_ids"][0],
                        "dropped_receipt": str(receipt["receipt_id"]),
                        "reason": "同一册的重打收据只算一个",
                    }
                )
                continue
            entry = {
                "volume_id": volume_id,
                "name": name,
                "layer": layer,
                "locator": str(receipt["locator"]),
                "receipt_ids": [str(receipt["receipt_id"])],
                "clause_id": applicable[(layer, name)],
                "batch_id": str(batch["batch_id"]),
            }
            seen_volumes[volume_id] = entry
            layers.setdefault(layer, []).append(entry)

    # 5. 适用条款在册但本期未点收入柜的册，明示不计入。
    quarantined_volumes = {v for q in quarantined for v in q["volumes"]}
    for (layer, name), clause_id in sorted(applicable.items()):
        if (layer, name) in checked_in_keys:
            continue
        if any(name == v or name in v for v in quarantined_volumes):
            continue
        exclusions.append(
            {
                "kind": "not_checked_in",
                "layer": layer,
                "volume": name,
                "clause_id": clause_id,
                "reason": "约定在册但本期未点收入柜，不计入总体",
            }
        )

    for entries in layers.values():
        entries.sort(key=lambda e: e["volume_id"])
    layer_sizes = {layer: len(entries) for layer, entries in sorted(layers.items())}

    digest_body = {
        "quarter": quarter,
        "on_duty_reader": reader,
        "layers": {
            layer: [e["volume_id"] for e in entries]
            for layer, entries in sorted(layers.items())
        },
        "agreement_digest": agreement_digest,
        "checkins_digest": checkins_digest,
    }
    population_digest = sha256_bytes(canonical_json(digest_body))

    populations = _sampling_state(state)["populations"]
    slot_bucket = populations.setdefault(quarter, {"current": 0, "versions": []})
    for version in slot_bucket["versions"]:
        if version["population_digest"] == population_digest:
            reused = dict(version)
            reused["reused"] = True
            return reused

    population = {
        "quarter": quarter,
        "version": len(slot_bucket["versions"]) + 1,
        "sealed_at": utc_now(),
        "sealed_at_shift": int(state.get("clock", {}).get("shift", 0)),
        "machine": machine_id,
        "active_slot": active_slot,
        "on_duty_reader": reader,
        "agreement_id": str(agreement.get("agreement_id", "")),
        "agreement_digest": agreement_digest,
        "checkins_digest": checkins_digest,
        "layers": layers,
        "layer_sizes": layer_sizes,
        "exclusions": exclusions,
        "quarantined_batches": quarantined,
        "deduped_receipts": deduped,
        "population_digest": population_digest,
    }
    slot_bucket["versions"].append(population)
    slot_bucket["current"] = population["version"]
    add_event(
        store,
        state,
        "sampling_population_sealed",
        f"{quarter} 总体已封存（版本 {population['version']}）：在岗读件第{generation}代"
        f"（{machine_id} {active_slot} 槽），共 {sum(layer_sizes.values())} 册 / "
        f"{len(layer_sizes)} 层，总体摘要 {population_digest[:24]}…",
        machine_id=machine_id,
        quarter=quarter,
        version=population["version"],
        population_digest=population_digest,
    )
    store.save(state)
    return population


def get_population(
    state: Dict[str, Any], quarter: str, version: Optional[int] = None
) -> Dict[str, Any]:
    bucket = _sampling_state(state)["populations"].get(quarter)
    if bucket is None or not bucket["versions"]:
        raise StateError(f"{quarter} 尚未封存任何总体；请先运行 sampling-seal")
    wanted = bucket["current"] if version is None else int(version)
    for population in bucket["versions"]:
        if int(population["version"]) == wanted:
            return population
    raise StateError(f"{quarter} 没有版本 {wanted} 的总体")


# ---------------------------------------------------------------------------
# 委托：核保配置、一次性抽签、重开与提取
# ---------------------------------------------------------------------------


def _fraction_text(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def register_commission_plan(
    store: Store,
    state: Dict[str, Any],
    commission: Dict[str, Any],
    *,
    population_version: Optional[int] = None,
) -> Dict[str, Any]:
    """为委托核保：满足保证上界则订好配置，否则登记不能承诺。"""
    terms = dict(commission)
    validate_commission(terms)
    cid = str(terms["commission_id"])
    quarter = str(terms["quarter"])
    sampling = _sampling_state(state)
    existing = sampling["commissions"].get(cid)
    if existing and existing.get("draw"):
        raise StateError(f"委托 {cid} 的抽签顺序已封存，不能再改配抽数")

    population = get_population(state, quarter, population_version)
    bucket = sampling["populations"][quarter]
    stale = int(population["version"]) != int(bucket["current"])

    layer_names = [str(l["layer"]) for l in terms["layers"]]
    for name in layer_names:
        if name not in population["layers"]:
            raise StateError(f"{quarter} 版本 {population['version']} 的总体中没有层 {name}")
    sizes = [int(population["layer_sizes"][name]) for name in layer_names]
    openable = [int(l["openable"]) for l in terms["layers"]]
    costs = [int(l["cost_per_volume"]) for l in terms["layers"]]
    budget = int(terms["budget"])
    min_bad = int(terms["min_bad"])
    bound = Fraction(str(terms["guarantee_bound"]))

    best, attainable = plan_allocation(sizes, openable, costs, budget, min_bad, bound)

    record: Dict[str, Any] = {
        "commission_id": cid,
        "quarter": quarter,
        "terms": terms,
        "population_version": population["version"],
        "population_digest": population["population_digest"],
        "stale_population": stale,
        "layer_sizes": dict(zip(layer_names, sizes)),
        "bound": _fraction_text(bound),
        "decided_at": utc_now(),
        "decided_at_shift": int(state.get("clock", {}).get("shift", 0)),
    }
    if best is not None:
        allocation = dict(zip(layer_names, best["samples"]))
        record["status"] = "planned_signable"
        record["plan"] = {
            "allocation": allocation,
            "total_cost": best["cost"],
            "worst_case": _fraction_text(best["worst"]),
            "achieving_distribution": dict(zip(layer_names, best["dist"])),
        }
        add_event(
            store,
            state,
            "sampling_plan_signed",
            f"委托 {cid} 可签：抽数 {allocation}，总工时 {best['cost']}，"
            f"最坏完全漏过 {_fraction_text(best['worst'])} ≤ 上界 {_fraction_text(bound)}。",
            commission_id=cid,
            quarter=quarter,
        )
    else:
        record["status"] = "declined"
        record["decline"] = {
            "reason": (
                f"预算 {budget} 内任何开库法的最坏完全漏过概率都高于上界 "
                f"{_fraction_text(bound)}；最好也只能压到 "
                f"{_fraction_text(attainable['worst'])}，本次委托不能承诺"
            ),
            "best_attainable": {
                "allocation": dict(zip(layer_names, attainable["samples"])),
                "worst_case": _fraction_text(attainable["worst"]),
                "achieving_distribution": dict(zip(layer_names, attainable["dist"])),
            },
        }
        add_event(
            store,
            state,
            "sampling_plan_declined",
            f"委托 {cid} 不能承诺：预算内最好可达 "
            f"{_fraction_text(attainable['worst'])}，仍高于上界 {_fraction_text(bound)}。",
            commission_id=cid,
            quarter=quarter,
        )
    sampling["commissions"][cid] = record
    store.save(state)
    return record


def get_commission(state: Dict[str, Any], commission_id: str) -> Dict[str, Any]:
    record = _sampling_state(state)["commissions"].get(commission_id)
    if record is None:
        raise StateError(f"未知委托号: {commission_id}；请先运行 sampling-plan")
    return record


def seal_draw(
    store: Store,
    state: Dict[str, Any],
    commission_id: str,
    *,
    missing: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """订好后封一次抽签顺序；缺册则本次保证无法兑现，不从别层补抽。"""
    record = get_commission(state, commission_id)
    if record.get("draw"):
        raise StateError(f"委托 {commission_id} 的抽签顺序已封存，不能重抽")
    if record.get("status") != "planned_signable":
        raise StateError(f"委托 {commission_id} 未核保通过，不能抽签")

    population = get_population(
        state, record["quarter"], int(record["population_version"])
    )
    allocation = record["plan"]["allocation"]
    draw_order = [str(l["layer"]) for l in record["terms"]["layers"]]

    missing = list(missing or [])
    by_name = {
        e["name"]: e["volume_id"]
        for entries in population["layers"].values()
        for e in entries
    }
    by_id = {
        e["volume_id"]: e["volume_id"]
        for entries in population["layers"].values()
        for e in entries
    }
    missing_ids: List[str] = []
    for item in missing:
        if item in by_id:
            missing_ids.append(by_id[item])
        elif item in by_name:
            missing_ids.append(by_name[item])
        else:
            raise StateError(f"缺册报告中的册不在总体里: {item}")

    seed = secrets.token_hex(32)
    rng = random.Random(seed)
    population_ids: Dict[str, List[str]] = {}
    draws: Dict[str, List[Dict[str, str]]] = {}
    for layer in draw_order:
        entries = population["layers"][layer]
        ids = sorted(e["volume_id"] for e in entries)
        population_ids[layer] = ids
        chosen = set(rng.sample(ids, int(allocation[layer])))
        draws[layer] = [
            {"volume_id": e["volume_id"], "name": e["name"]}
            for e in entries
            if e["volume_id"] in chosen
        ]

    drawn_ids = [v["volume_id"] for layer in draw_order for v in draws[layer]]
    missing_drawn = [v for v in drawn_ids if v in missing_ids]
    status = "unfulfillable" if missing_drawn else "fulfillable"

    draw = {
        "schema": DRAW_SCHEMA,
        "commission_id": commission_id,
        "quarter": record["quarter"],
        "population_version": population["version"],
        "population_digest": population["population_digest"],
        "algorithm": DRAW_ALGORITHM,
        "seed": seed,
        "draw_order": draw_order,
        "population_volume_ids": population_ids,
        "draws": draws,
        "missing_reported": missing_ids,
        "missing_drawn": missing_drawn,
        "substituted": False,
        "status": status,
        "sealed_at": utc_now(),
        "sealed_at_shift": int(state.get("clock", {}).get("shift", 0)),
    }
    draw_path = store.sampling_root / f"{commission_id}-draw.json"
    digest = store.write_json_atomic(draw_path, draw)
    draw["draw_file"] = str(draw_path)
    draw["draw_file_digest"] = digest

    record["draw"] = draw
    record["status"] = (
        "drawn_unfulfillable" if missing_drawn else "drawn_fulfillable"
    )
    if missing_drawn:
        add_event(
            store,
            state,
            "sampling_draw_unfulfillable",
            f"委托 {commission_id} 缺册 {'、'.join(missing_drawn)}：本次保证无法兑现，"
            "按约定不从其他层另取一册当成功。",
            commission_id=commission_id,
            quarter=record["quarter"],
        )
    else:
        add_event(
            store,
            state,
            "sampling_draw_sealed",
            f"委托 {commission_id} 抽签顺序已封存：{draws}；随机凭据与册号已写入内柜。",
            commission_id=commission_id,
            quarter=record["quarter"],
        )
    store.save(state)
    return draw


def reopen_commission(state: Dict[str, Any], commission_id: str) -> Dict[str, Any]:
    """出票人重开原季：选了什么、依据哪份总体。"""
    record = get_commission(state, commission_id)
    population = get_population(
        state, record["quarter"], int(record["population_version"])
    )
    return {"commission": record, "population": population}


def extract_draw(
    store: Store, state: Dict[str, Any], commission_id: str
) -> Dict[str, Any]:
    """承保批准从内柜提取实抽册号和原始随机凭据，并重算核对。"""
    record = get_commission(state, commission_id)
    draw = record.get("draw")
    if not draw:
        raise StateError(f"委托 {commission_id} 尚未封存抽签")
    draw_path = Path(draw["draw_file"])
    if not draw_path.is_file():
        raise StateError(f"内柜凭据文件缺失: {draw_path}")
    from .security import sha256_file

    actual = sha256_file(draw_path)
    if actual != draw["draw_file_digest"]:
        raise StateError("内柜凭据文件摘要与封存记录不符，可能被改动")

    rng = random.Random(draw["seed"])
    reproduced: Dict[str, List[str]] = {}
    for layer in draw["draw_order"]:
        ids = list(draw["population_volume_ids"][layer])
        count = len(draw["draws"][layer])
        reproduced[layer] = sorted(rng.sample(ids, count))
    ok = all(
        reproduced[layer] == sorted(v["volume_id"] for v in draw["draws"][layer])
        for layer in draw["draw_order"]
    )
    if not ok:
        raise StateError("按原始随机凭据重算的抽签结果与封存册号不符")
    return {
        "commission_id": commission_id,
        "quarter": draw["quarter"],
        "population_digest": draw["population_digest"],
        "algorithm": draw["algorithm"],
        "seed": draw["seed"],
        "draws": draw["draws"],
        "status": draw["status"],
        "draw_file": draw["draw_file"],
        "draw_file_digest": draw["draw_file_digest"],
        "reproduced": reproduced,
        "verified": True,
    }


# ---------------------------------------------------------------------------
# 人类可读输出
# ---------------------------------------------------------------------------


def format_population_query(population: Dict[str, Any]) -> str:
    lines = [
        f"# {population['quarter']} 抽验总体（封存版本 {population['version']}）",
        (
            f"- 封存依据: {population['machine']} 现役槽 {population['active_slot']}，"
            f"在岗读件第{population['on_duty_reader'][3:]}代；"
            f"约定摘要 {population['agreement_digest'][:20]}…；"
            f"总体摘要 {population['population_digest'][:20]}…"
        ),
        "",
        "## 各层可抽的册",
    ]
    if not population["layers"]:
        lines.append("- （本季没有可抽的册）")
    for layer, entries in sorted(population["layers"].items()):
        lines.append(f"- {layer}（{len(entries)} 册）:")
        for e in entries:
            receipts = "、".join(e["receipt_ids"])
            lines.append(
                f"  - {e['volume_id']}《{e['name']}》位置 {e['locator']} "
                f"（收据 {receipts}；条款 {e['clause_id']}）"
            )
    lines.append("")
    lines.append("## 未计入的条款 / 册")
    if not population["exclusions"]:
        lines.append("- 无")
    for ex in population["exclusions"]:
        if ex["kind"] == "clause_not_on_duty":
            lines.append(
                f"- 条款 {ex['clause_id']}（{ex['layer']}：{'、'.join(ex['volumes'])}）: {ex['reason']}"
            )
        elif ex["kind"] == "not_in_agreement":
            lines.append(f"- {ex['layer']}《{ex['volume']}》: {ex['reason']}")
        else:
            lines.append(f"- {ex['layer']}《{ex['volume']}》: {ex['reason']}")
    lines.append("")
    lines.append("## 先补证、不计入总体的批次")
    if not population["quarantined_batches"]:
        lines.append("- 无")
    for q in population["quarantined_batches"]:
        lines.append(f"- 批次 {q['batch_id']}: {q['reason']}")
    if population["deduped_receipts"]:
        lines.append("")
        lines.append("## 重打收据去重")
        for d in population["deduped_receipts"]:
            lines.append(
                f"- {d['volume_id']}: 保留 {d['kept_receipt']}，去除重打 {d['dropped_receipt']}"
            )
    return "\n".join(lines)


def format_audit_result(
    layer_names: List[str],
    sizes: List[int],
    samples: List[int],
    min_bad: int,
    worst: Fraction,
    dist: List[int],
) -> str:
    lines = [f"欠检下限 D={min_bad} 的分层抽数核保（精确分数）:"]
    for name, n, s in zip(layer_names, sizes, samples):
        lines.append(f"- {name}: 实体 {n} 册，拟抽 {s} 册")
    lines.append(f"完全漏过的最坏概率 = {_fraction_text(worst)}")
    dist_text = "、".join(f"{name} {d} 册" for name, d in zip(layer_names, dist))
    lines.append(f"达到最坏的一种坏册分布: {dist_text}")
    return "\n".join(lines)


def format_plan_result(record: Dict[str, Any]) -> str:
    terms = record["terms"]
    lines = [
        f"# 委托 {record['commission_id']}（{record['quarter']}）核保结果",
        (
            f"- 依据总体版本 {record['population_version']} "
            f"（摘要 {record['population_digest'][:20]}…）"
            + ("；⚠️ 该版本不是当前封存总体" if record["stale_population"] else "")
        ),
        f"- 欠检下限 D={terms['min_bad']}；保证上界 {record['bound']}；预算 {terms['budget']} 券",
    ]
    sizes = "、".join(f"{k} {v} 册" for k, v in record["layer_sizes"].items())
    lines.append(f"- 总体分层: {sizes}")
    if record["status"] == "planned_signable":
        plan = record["plan"]
        alloc = "、".join(f"{k} 抽 {v}" for k, v in plan["allocation"].items())
        dist = "、".join(
            f"{k} {v} 册" for k, v in plan["achieving_distribution"].items()
        )
        lines += [
            f"- ✅ 可签：{alloc}；总工时 {plan['total_cost']} 券",
            f"- 最坏完全漏过 {plan['worst_case']} ≤ 上界 {record['bound']}",
            f"- 达到最坏的分布: {dist}",
        ]
    else:
        decline = record["decline"]
        best = decline["best_attainable"]
        alloc = "、".join(f"{k} 抽 {v}" for k, v in best["allocation"].items())
        lines += [
            f"- ⛔ 不能承诺：{decline['reason']}",
            f"- 预算内最好配置: {alloc}，最坏完全漏过 {best['worst_case']}",
        ]
    return "\n".join(lines)


def format_draw_result(draw: Dict[str, Any]) -> str:
    lines = [
        f"# 委托 {draw['commission_id']} 抽签顺序（已封存，仅一次）",
        f"- 依据总体版本 {draw['population_version']}（摘要 {draw['population_digest'][:20]}…）",
        f"- 随机凭据: {draw['algorithm']}，种子 {draw['seed'][:16]}…",
    ]
    for layer in draw["draw_order"]:
        picked = "、".join(
            f"{v['volume_id']}《{v['name']}》" for v in draw["draws"][layer]
        ) or "（无）"
        lines.append(f"- {layer} 实抽: {picked}")
    if draw["status"] == "unfulfillable":
        lines.append(
            f"- ⛔ 缺册 {'、'.join(draw['missing_drawn'])}：本次保证无法兑现；"
            "按约定不从其他层另取一册当成功"
        )
    else:
        lines.append("- ✅ 所抽各册均在柜，本次保证可兑现")
    return "\n".join(lines)


def format_reopen(bundle: Dict[str, Any]) -> str:
    record = bundle["commission"]
    population = bundle["population"]
    lines = [
        f"# 出票人重开 {record['quarter']}：委托 {record['commission_id']}",
        (
            f"- 依据总体: 版本 {population['version']}，摘要 {population['population_digest']}；"
            f"封存于班 {population['sealed_at_shift']}，{population['machine']} "
            f"{population['active_slot']} 槽在岗读件第{population['on_duty_reader'][3:]}代"
        ),
    ]
    if record.get("plan"):
        alloc = "、".join(f"{k} 抽 {v}" for k, v in record["plan"]["allocation"].items())
        lines.append(f"- 核保配置: {alloc}；最坏完全漏过 {record['plan']['worst_case']}")
    if record.get("draw"):
        draw = record["draw"]
        for layer in draw["draw_order"]:
            picked = "、".join(
                f"{v['volume_id']}《{v['name']}》" for v in draw["draws"][layer]
            )
            lines.append(f"- 实抽 {layer}: {picked}")
        lines.append(f"- 兑现状态: {draw['status']}")
    else:
        lines.append("- 尚未封存抽签")
    return "\n".join(lines)


def format_extract(result: Dict[str, Any]) -> str:
    lines = [
        f"# 承保提取：委托 {result['commission_id']}（{result['quarter']}）",
        f"- 内柜凭据: {result['draw_file']}",
        f"- 凭据摘要: {result['draw_file_digest']}",
        f"- 原始随机凭据: {result['algorithm']}，种子 {result['seed']}",
        f"- 依据总体摘要: {result['population_digest']}",
        "- 实抽册号:",
    ]
    for layer, volumes in result["draws"].items():
        picked = "、".join(f"{v['volume_id']}《{v['name']}》" for v in volumes)
        lines.append(f"  - {layer}: {picked}")
    lines.append("- ✅ 已按原始随机凭据重算，册号与封存一致" if result["verified"] else "- ⛔ 重算不符")
    return "\n".join(lines)
