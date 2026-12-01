from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from . import controller, sampling
from .errors import CtlError, PowerCut
from .packages import verify_package
from .report import (
    format_all_markdown,
    format_machine_report,
    format_overview,
    format_shift_records,
    shift_rows,
)
from .store import Store


def _load_json_file(path: str | Path) -> Dict[str, Any]:
    p = Path(path)
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CtlError(f"输入文件不存在: {p}") from exc
    except json.JSONDecodeError as exc:
        raise CtlError(f"输入 JSON 无效 {p}: {exc}") from exc
    if not isinstance(value, dict):
        raise CtlError(f"输入文件顶层必须是 JSON 对象: {p}")
    return value


def _store(args: argparse.Namespace) -> Store:
    return Store(args.state_dir)


def _load_state(store: Store) -> Dict[str, Any]:
    try:
        return store.load()
    except FileNotFoundError as exc:
        raise CtlError(str(exc)) from exc


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_init(args: argparse.Namespace) -> int:
    store = _store(args)
    controller.initialize_state(
        store,
        force=args.force,
        deadline_shift=args.deadline_shift,
        package_dir=args.package,
    )
    print(format_overview(store.load()))
    print(f"\n持久状态: {store.state_path}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    pkg = verify_package(args.package)
    print(f"✅ 批准包核对通过: {pkg.order_id} 第{pkg.generation}代")
    print(f"   文件数={len(pkg.file_digests)} 组件数={len(pkg.components)}")
    print(f"   整套摘要={pkg.set_digest}")
    if args.json:
        _print_json(
            {
                "order_id": pkg.order_id,
                "generation": pkg.generation,
                "set_digest": pkg.set_digest,
                "file_digests": pkg.file_digests,
                "components": pkg.components,
            }
        )
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    order = _load_json_file(args.order)
    try:
        record = controller.install_order(
            store,
            state,
            order,
            base_dir=Path.cwd(),
            power_loss_after=args.power_loss_after,
        )
    except PowerCut as cut:
        print(f"⚡ 模拟掉电发生在持久化阶段 `{cut.phase}` 之后；进度已落盘。")
        print(f"   重新上电后运行: python -m museum_update --state-dir {store.root} resume")
        return cut.exit_code
    print(f"✅ 安装单 {record['id']} 已完成写槽和切换，当前阶段={record['phase']}")
    print(format_overview(store.load()))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    orders = controller.resume_pending(store, state, args.machine)
    if not orders:
        print("没有未完成的持久安装单。")
    else:
        for order in orders:
            print(f"🔁 已接续 {order['id']} / {order['machine']}: {order['status']} ({order['phase']})")
    print(format_overview(store.load()))
    return 0


def cmd_boot(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    request = _load_json_file(args.input) if args.input else {}
    machine_id = args.machine or request.get("machine")
    if not machine_id:
        raise CtlError("boot 需要机器号，或在 --input JSON 中提供 machine")
    result = args.result or request.get("result", "pass")
    if result not in ("pass", "fail"):
        raise CtlError("开机输入 result 只能是 pass 或 fail")
    note = args.note or request.get("note", "")
    slot = args.slot or request.get("slot")
    receipt_path = args.receipt or request.get("receipt")
    receipt_data = _load_json_file(receipt_path) if receipt_path else None
    outcome = controller.boot_machine(
        store,
        state,
        machine_id,
        result,
        note=note,
        receipt_data=receipt_data,
        slot=slot,
    )
    fresh = store.load()
    if args.json:
        _print_json(outcome)
    elif outcome.get("blocked"):
        print(f"⛔ 开机被阻止: {outcome['reason']}")
    elif outcome.get("rolled_back"):
        print("↩️ 试启失败后已按持久回退条件恢复到旧槽，恢复自检通过。")
    elif outcome.get("disabled"):
        print(f"🛑 试启失败且不能原地恢复: {outcome.get('reason')}")
    else:
        print("✅ 开机自检回执已记录。")
    if not args.json:
        print(format_machine_report(fresh, machine_id))
    return 0 if not outcome.get("blocked") else 3


def cmd_commit(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    decision = controller.burn_bridge(
        store,
        state,
        args.machine,
        by=args.by,
        reason=args.reason,
        required_good_receipts=args.required_receipts,
        accept_early_risk=args.accept_early_risk,
    )
    if args.json:
        _print_json(decision)
    else:
        print(f"🔥 {args.machine} 已作出不可逆承诺，最低代次={decision['new_min_boot_generation']}。")
        print(format_machine_report(store.load(), args.machine))
    return 0


def cmd_advance(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    shift = controller.advance_shift(store, state, args.by)
    print(f"🕘 已前进到第 {shift} 班。")
    print(format_overview(store.load()))
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    results = controller.reconcile_deadline(store, state, by=args.by)
    if args.json:
        _print_json(results)
    else:
        for r in results:
            print(f"- {r['machine']}: {r['action']}")
        print(format_overview(store.load()))
    return 0


def cmd_operate(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    record = controller.field_operation(
        store, state, args.machine, args.operation, operator=args.by
    )
    if args.json:
        _print_json(record)
    else:
        print(f"🛠️ 已登记 {args.machine} 现场操作（{record['contract']}）: {args.operation}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(state["clock"])
    else:
        print(format_overview(state))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(state["machines"][args.machine])
    else:
        print(format_machine_report(state, args.machine))
    return 0


def cmd_shifts(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    if args.json:
        _print_json(shift_rows(state, args.machine))
    else:
        print(format_shift_records(state, args.machine))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    print(format_all_markdown(state))
    return 0


def _parse_samples(items: list[str]) -> Dict[str, int]:
    samples: Dict[str, int] = {}
    for item in items:
        if ":" not in item:
            raise CtlError(f"--samples 需要 层名:抽数 形式，收到: {item}")
        name, _, count = item.rpartition(":")
        try:
            value = int(count)
        except ValueError as exc:
            raise CtlError(f"抽数必须是整数: {item}") from exc
        if value < 0:
            raise CtlError(f"抽数不能为负: {item}")
        samples[name] = value
    return samples


def cmd_sampling_seal(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    population = sampling.seal_population(
        store,
        state,
        agreement_path=args.agreement,
        checkins_path=args.checkins,
        machine_id=args.machine,
        base_dir=Path.cwd(),
    )
    if args.json:
        _print_json(population)
    else:
        if population.get("reused"):
            print("ℹ️ 总体与已封存版本一致，沿用原版本。")
        print(sampling.format_population_query(population))
    return 0


def cmd_sampling_query(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    population = sampling.get_population(state, args.quarter, args.version)
    if args.json:
        _print_json(population)
    else:
        print(sampling.format_population_query(population))
    return 0


def cmd_sampling_audit(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    population = sampling.get_population(state, args.quarter, args.version)
    proposed = _parse_samples(args.samples)
    layer_names = sorted(population["layers"])
    unknown = sorted(set(proposed) - set(layer_names))
    if unknown:
        raise CtlError(f"总体中没有这些层: {'、'.join(unknown)}")
    sizes = [int(population["layer_sizes"][name]) for name in layer_names]
    samples = [int(proposed.get(name, 0)) for name in layer_names]
    worst, dist = sampling.worst_case_miss(sizes, samples, args.min_bad)
    if args.json:
        _print_json(
            {
                "quarter": args.quarter,
                "population_version": population["version"],
                "layers": layer_names,
                "layer_sizes": sizes,
                "samples": samples,
                "min_bad": args.min_bad,
                "worst_case_miss": f"{worst.numerator}/{worst.denominator}",
                "achieving_distribution": dict(zip(layer_names, dist)),
            }
        )
    else:
        print(
            sampling.format_audit_result(
                layer_names, sizes, samples, args.min_bad, worst, dist
            )
        )
    return 0


def cmd_sampling_plan(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    commission = _load_json_file(args.commission)
    record = sampling.register_commission_plan(
        store, state, commission, population_version=args.population_version
    )
    if args.json:
        _print_json(record)
    else:
        print(sampling.format_plan_result(record))
    return 0 if record["status"] == "planned_signable" else 4


def cmd_sampling_draw(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    draw = sampling.seal_draw(
        store, state, args.commission_id, missing=args.missing or []
    )
    if args.json:
        _print_json(draw)
    else:
        print(sampling.format_draw_result(draw))
    return 0 if draw["status"] == "fulfillable" else 5


def cmd_sampling_reopen(args: argparse.Namespace) -> int:
    state = _load_state(_store(args))
    bundle = sampling.reopen_commission(state, args.commission_id)
    if args.json:
        _print_json(bundle)
    else:
        print(sampling.format_reopen(bundle))
    return 0


def cmd_sampling_extract(args: argparse.Namespace) -> int:
    store = _store(args)
    state = _load_state(store)
    result = sampling.extract_draw(store, state, args.commission_id)
    if args.json:
        _print_json(result)
    else:
        print(sampling.format_extract(result))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="museum_update",
        description="虚构馆内终端双槽更新、试启回执、防回滚代次和掉电恢复控制器",
    )
    parser.add_argument("--state-dir", default=None, help="持久状态目录（默认 MUSEUM_STATE_DIR 或 ./state）")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir",
        default=argparse.SUPPRESS,
        help="持久状态目录；也可放在子命令后",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    original_add_parser = sub.add_parser

    def add_parser(*args: Any, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("parents", []).append(common)
        return original_add_parser(*args, **kwargs)

    sub.add_parser = add_parser  # type: ignore[method-assign]

    p = sub.add_parser("init", help="初始化三台模拟机的同一起点")
    p.add_argument("--force", action="store_true")
    p.add_argument("--deadline-shift", type=int, default=3)
    p.add_argument("--package", default=None)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("verify", help="只核对发布包")
    p.add_argument("package")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("install", help="按可修改的 JSON 安装单核对、写槽并切换试启")
    p.add_argument("order")
    p.add_argument("--power-loss-after", choices=["verified", "written", "switched"])
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("resume", help="掉电后从持久安装单继续")
    p.add_argument("machine", nargs="?")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("boot", help="模拟开机自检并提交 pass/fail 回执")
    p.add_argument("machine", nargs="?")
    p.add_argument("--input", help="可修改的开机请求 JSON；命令行参数优先")
    p.add_argument("--result", choices=["pass", "fail"], default=None)
    p.add_argument("--slot", choices=["a", "b"], help="显式指定模拟开机槽；默认优先试启槽，否则现役槽")
    p.add_argument("--note", default="")
    p.add_argument("--receipt", help="可选：提交外部回执 JSON，而不是由模拟设备生成")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_boot)

    p = sub.add_parser("commit", aliases=["burn-bridge"], help="提高最低代次，不可逆地烧掉回旧版的桥")
    p.add_argument("machine")
    p.add_argument("--by", default="maintainer")
    p.add_argument("--reason", required=True)
    p.add_argument("--required-receipts", type=int, default=2)
    p.add_argument(
        "--accept-early-risk",
        action="store_true",
        help="只有一次连续合格回执时，维护员显式承担第二次自检可能失败的风险",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_commit)

    p = sub.add_parser("advance-shift", help="前进逻辑班次")
    p.add_argument("--by", type=int, default=1)
    p.set_defaults(func=cmd_advance)

    p = sub.add_parser("reconcile", help="班点到达后强制处理旧代次和滞留试装")
    p.add_argument("--by", default="deadline-policy")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("operate", help="登记一次现场操作")
    p.add_argument("machine")
    p.add_argument("--operation", required=True)
    p.add_argument("--by", default="field-staff")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_operate)

    p = sub.add_parser("status", help="显示三机总览")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("show", aliases=["explain", "records"], help="按机器号解释最终启动了什么")
    p.add_argument("machine")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("shifts", help="查询班次时间线，可按机器号过滤")
    p.add_argument("machine", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_shifts)

    p = sub.add_parser("report", help="输出全部 Markdown 记录")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser(
        "sampling-seal",
        help="季结封存抽验总体：在岗读件组件 + 本季获准约定 + 已入柜册据",
    )
    p.add_argument("--machine", required=True, help="以哪台机器实际在岗的读件组件封存")
    p.add_argument("--agreement", required=True, help="本季获准的归档约定 JSON")
    p.add_argument("--checkins", required=True, help="已点收入柜的实体册据 JSON")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_seal)

    p = sub.add_parser("sampling-query", help="库管查询一季有哪些能抽的册、各在哪层及未计入原因")
    p.add_argument("--quarter", required=True)
    p.add_argument("--version", type=int, default=None, help="总体版本；默认当前版本")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_query)

    p = sub.add_parser("sampling-audit", help="稽核员为拟议分层抽数给出最坏完全漏过概率（精确分数）")
    p.add_argument("--quarter", required=True)
    p.add_argument("--version", type=int, default=None)
    p.add_argument("--min-bad", type=int, required=True, help="批中至少应受复检的册数 D")
    p.add_argument(
        "--samples",
        action="append",
        default=[],
        required=True,
        help="拟议抽数，形式 层名:抽数，可重复；未提的层按 0 计",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_audit)

    p = sub.add_parser("sampling-plan", help="按委托条款核保：满足上界则订好配置，否则登记不能承诺")
    p.add_argument("--commission", required=True, help="抽验委托 JSON")
    p.add_argument(
        "--population-version",
        type=int,
        default=None,
        help="按哪个版本的总体受理；默认当前版本（用旧版本会标注为过期总体）",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_plan)

    p = sub.add_parser("sampling-draw", help="订好后封一次抽签顺序；缺册则本次保证无法兑现")
    p.add_argument("--commission-id", required=True)
    p.add_argument(
        "--missing",
        action="append",
        default=[],
        help="开库时发现缺失的册（册号或册名），可重复；抽中缺册即无法兑现，不从别层补抽",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_draw)

    p = sub.add_parser("sampling-reopen", help="出票人重开原季：查看选了什么、依据哪份总体")
    p.add_argument("--commission-id", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_reopen)

    p = sub.add_parser("sampling-extract", help="承保批准从内柜提取实抽册号和原始随机凭据并重算核对")
    p.add_argument("--commission-id", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sampling_extract)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.state_dir is None:
        args.state_dir = None  # Store resolves env/default
    try:
        return int(args.func(args) or 0)
    except CtlError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
