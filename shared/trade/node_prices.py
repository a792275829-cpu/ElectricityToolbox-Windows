"""按市场读取全省电价及各类节点的 96 点均价。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from shared.common.dates import clearing_file_date
from shared.native.domain import invoke as invoke_domain
from shared.native.excel import excel_session, load_value_workbook

NODE_TIME_SLOTS = [f"{hour:02d}:{minute:02d}" for hour in range(24) for minute in (0, 15, 30, 45)]
QINGYUAN_NODE = "其他清远站220_KV#1"

# 分类规则按节点全名匹配，与交易平台导出的名称一致。
NODE_GROUPS = {
    "煤核": (
        "其他润洲B厂220_KV#1",
        "其他中新厂220_KV#1",
        "其他恒运C厂220_KV#1",
        "其他恒运C厂220_KV#2",
        "其他桥口电厂500kV#1M",
        "其他韶关A厂220_KV#1",
        "其他雄州厂220_KV#1",
        "其他浈江厂220_KV#1",
        "其他鲤鱼江电厂500kV母线",
        "其他坪石B厂220_KV#1",
        "其他浈江B厂220kV_#5",
        "其他岭澳核电厂500kV#1M",
        "其他妈湾厂220_KV#5",
        "其他妈湾厂220_KV#7",
        "其他珠海B厂500kV#1M",
        "其他莲花峰厂220_KV#1",
        "其他汕头厂220_KV#5",
        "其他海门电厂500kV1M",
        "其他新田A厂220_KV#1",
        "其他德胜厂220_KV#1",
        "其他恒益厂220_KV#1",
        "其他铜鼓A厂220_KV#1",
        "其他铜鼓电厂500kV#3M",
        "其他铜鼓电厂500kV#4M",
        "其他双水B厂220_KV#1",
        "其他双水A厂220_KV#1",
        "其他乌石湾电厂500kV#1M",
        "其他湛江厂220_KV#1",
        "其他湛江厂220_KV#5",
        "其他调顺电厂500kV#1M",
        "其他东海电厂220kV_#1",
        "其他博贺电厂500kV#1M",
        "其他博贺电厂500kV#3M",
        "其他白沙厂220_KV#1",
        "其他白沙B厂220kV_#5",
        "其他霞涌厂220_KV#1",
        "其他平海电厂500kV#1M",
        "其他霞涌B厂220kV_#5",
        "其他荷树园A厂220_KV#1",
        "其他荷树园电厂500kV#1M",
        "其他汇东厂220_KV#1",
        "其他小漠电厂500kV#1M",
        "其他红海湾电厂500kV#1M",
        "其他红海湾电厂500kV#2M",
        "其他甲湖湾电厂500kV#1M",
        "其他小漠电厂500kV#3M",
        "其他阳西C厂500kV3M",
        "其他阳江核电厂500kV#1M",
        "其他园山电厂500kV#1M",
        "其他园山电厂500kV#3M",
        "其他粤海厂220_KV#1",
        "其他柘林A厂220_KV#1",
        "其他柘林电厂1M",
        "其他靖海A厂220_KV#1",
        "其他靖海电厂#1M",
        "其他靖海电厂#2M",
        "其他云浮C厂220_KV#1",
        "其他云浮厂220_KV#1",
        "其他定能厂220_KV#1",
        "其他牛远厂220_KV#2",
    ),
    "气机": (
        "其他东恒厂220_KV#1",
        "其他协鑫厂220_KV#1",
        "其他展能厂220_KV#1",
        "其他岭南厂220_KV#2",
        "其他福新电厂220_KV#1",
        "其他福新电厂220_KV#2",
        "其他黄埔A厂220_KV#1",
        "其他黄埔B厂220_KV#1",
        "其他金珠发电厂220_KV#1",
        "其他金珠发电厂220_KV#5",
        "其他前湾厂220_KV#1",
        "其他美视厂220_KV#1",
        "其他能东厂220_KV#1",
        "其他宝昌B厂220_KV#1",
        "其他光明电厂220kV_#1",
        "其他光明电厂220kV_#5",
        "其他能东B电厂220kV_#5",
        "其他望洋厂220_KV#1",
        "其他依海厂220_KV#1",
        "其他钰海电厂220_KV#1",
        "其他洪湾厂220_KV#1",
        "其他洪湾B厂220kV_#5",
        "其他鳌围厂220_KV#1",
        "其他福能厂220_KV#1",
        "其他崖门厂220_KV#1",
        "其他白沙厂220_KV#1",
        "其他桔乡厂220_KV#1",
        "其他禄村厂220_KV#1",
        "其他鼎安电厂220kV_#1",
        "其他华海电厂220kV_#1",
        "其他白沙B厂220kV_#5",
        "其他霞涌厂220_KV#1",
        "其他昭阳A厂220_KV#1",
        "其他昭阳A厂220_KV#2",
        "其他昭阳B厂220_KV#5",
        "其他昭阳B厂220_KV#6",
        "其他丰达B厂220_KV#1",
        "其他丰达B厂220_KV#2",
        "其他煜阳电厂220kV_#1",
        "其他唐惠电厂220kV_#1",
        "其他红花湖电厂220kV_#1",
        "其他霞涌B厂220kV_#5",
        "其他陵湾电厂220kV_#2",
        "其他玖茗厂220_KV#1",
        "其他谢岗电厂220_KV#1",
        "其他谢岗电厂220_KV#5",
        "其他东兴B厂220_KV#1",
        "其他蓝月厂220_KV#2",
        "其他高埗厂220_KV#1",
        "其他悦湾厂220_KV#1",
        "其他樟洋B厂220_KV#1",
        "其他樟洋B厂220_KV#5",
        "其他滨海湾电厂220kV_#1",
        "其他滨海湾电厂220kV_#5",
        "其他滨海湾电厂220kV_#8",
        "其他科然电厂220kV_#1",
        "其他高埗B厂220kV_#1",
        "其他永安厂220_KV#1",
        "其他怡丰厂220_KV#1",
        "其他横门B厂220_KV#5",
        "其他横门C厂220_KV#1",
        "其他横门C厂220_KV#5",
        "其他民众厂220_KV#1",
    ),
    "光伏": (
        "其他林益站220_KV#1",
        "其他园岭光伏电站220_KV#1",
        "其他月浦站220_KV#1",
        "其他陇田光伏电站220kV_#1",
        "其他椿萱光伏电站220_KV#1",
        "其他冲口光伏A站220_KV#1",
        "其他华侨光伏B站220_KV#2",
        "其他茭一光伏电站220_KV#2",
        "其他坡尾光伏电站220kV_#1",
        "其他上阁垌光伏电站220kV_#1",
        "其他友好光伏电站220_KV#1",
        "其他京能光伏电站220kV_#1",
        "其他下茆光伏电站220_KV#1",
        "其他广东龙口光伏电站220kV_#2",
        "其他润集光伏电站220kV_#1",
        "其他谭英光伏电站220kV_#1",
        "其他玄龙光伏电站220kV_#1",
        "其他公子岭光伏电站220kV_#1",
        "其他晶红光伏电站220kV_#1",
        "其他文惠光伏电站220kV_#1",
        "其他红旗光伏电站220kV_#1",
        "其他忠曼光伏电站220_KV#1",
        "其他源埠光伏电站220kV_#1",
        "其他小江光伏电站220_KV#1",
        "其他水头光伏电站220_KV#1",
        "其他归湖站220_KV#1",
        "其他栗源光伏电站220_KV#1",
        "其他榃泽迳光伏电站220kV_#1",
    ),
    "清远": (QINGYUAN_NODE,),
}


def is_node_price_file(path: Path) -> bool:
    return (path.suffix.lower() == ".xlsx" and not path.name.startswith("~$")
            and "节点电价查询" in path.stem and "汇总" not in path.stem)


@dataclass(frozen=True)
class NodePriceSummary:
    market: str
    day: date
    prices: list[float]
    count: int
    province_prices: list[float]
    group_prices: dict[str, list[float]] = field(default_factory=dict)
    group_counts: dict[str, int] = field(default_factory=dict)


def parse_node_prices(path: Path) -> NodePriceSummary:
    markets = [name for name in ("日前", "实时") if name in path.stem]
    if len(markets) != 1:
        raise ValueError(f"{path.name}：节点电价文件需明确日前或实时类型")
    native = invoke_domain("trading", "node_prices", {
        "path": str(path), "filename": path.name, "node_groups": NODE_GROUPS,
    })
    if native is not None:
        if "error" in native:
            raise ValueError(native["error"])
        if "group_counts" in native:
            return NodePriceSummary(
                markets[0], _source_day(path, native["matched_sheets"]),
                native["prices"], native["count"], native["province_prices"],
                native["group_prices"], native["group_counts"],
            )
        # An older native executable ignores group selectors.
        from shared.native.domain import backend_mode
        if backend_mode() == "rust":
            raise RuntimeError("Rust 后端不支持分类节点电价，请重新构建后端")
    return _parse_node_prices_python(path, markets[0])


def _source_day(path: Path, titles) -> date:
    days = set()
    for title in titles:
        day = clearing_file_date(Path(title))
        if day is None:
            raise ValueError(f"{path.name} / {title}：无法识别表格日期")
        days.add(day)
    if len(days) != 1:
        raise ValueError(f"{path.name}：节点数据涉及多个表格日期")
    day = days.pop()
    filename_day = clearing_file_date(path)
    if filename_day is not None and filename_day != day:
        raise ValueError(f"{path.name}：文件名日期与表格日期不一致")
    return day


def _parse_node_prices_python(path: Path, market: str) -> NodePriceSummary:
    workbook = load_value_workbook(path, read_only=True, data_only=True)
    nodes: dict[str, list[float]] = {}
    selected = {node for names in NODE_GROUPS.values() for node in names}
    province_prices = None
    matched_sheets = []
    try:
        for sheet_index, sheet in enumerate(workbook.worksheets):
            sheet.reset_dimensions()
            rows = iter(sheet.iter_rows())
            headers = [str(cell.value or "").strip() for cell in next(rows, ())]
            if "节点名称" not in headers or "数据项" not in headers:
                continue
            node_col, item_col = headers.index("节点名称"), headers.index("数据项")
            columns = []
            for slot in NODE_TIME_SLOTS:
                if headers.count(slot) != 1:
                    raise ValueError(f"{path.name} / {sheet.title}：96 点表头缺失或重复 {slot}")
                columns.append(headers.index(slot))
            sheet_matched = False
            for row in rows:
                node = str(row[node_col].value or "").strip() if len(row) > node_col else ""
                province = sheet_index == 1 and node == "全省"
                if not province and node not in selected and not _is_offshore_node(node):
                    continue
                if len(row) <= item_col or "电价" not in str(row[item_col].value):
                    raise ValueError(f"{path.name} / {node}：数据项不是电价")
                values = []
                for slot, column in zip(NODE_TIME_SLOTS, columns):
                    raw = row[column].value if len(row) > column else None
                    try:
                        if raw is None or isinstance(raw, bool):
                            raise ValueError("empty or boolean")
                        value = float(raw)
                        if not math.isfinite(value):
                            raise ValueError("non-finite")
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"{path.name} / {node} / {slot}：电价缺失或无效") from exc
                    values.append(value)
                sheet_matched = True
                previous = province_prices if province else nodes.get(node)
                if previous is not None:
                    if previous != values:
                        raise ValueError(f"{path.name}：节点重复 {node}，96 点电价不一致，停止汇总")
                    continue
                if province:
                    province_prices = values
                else:
                    nodes[node] = values
            if sheet_matched:
                matched_sheets.append(sheet.title)
    finally:
        workbook.close()
    offshore = [values for node, values in nodes.items() if _is_offshore_node(node)]
    if not offshore:
        raise ValueError(f"{path.name}：没有找到名称含海风或升压站的节点")
    if province_prices is None:
        raise ValueError(f"{path.name}：第二个工作表中没有找到全省 96 点电价")
    group_prices = {}
    group_counts = {}
    for group, names in NODE_GROUPS.items():
        rows = [nodes[node] for node in names if node in nodes]
        group_counts[group] = len(rows)
        if rows:
            group_prices[group] = _point_means(rows)
    return NodePriceSummary(market, _source_day(path, matched_sheets),
                            _point_means(offshore), len(offshore), province_prices, group_prices, group_counts)


def _is_offshore_node(node: str) -> bool:
    return "海风" in node or "升压站" in node


def _point_means(rows: list[list[float]]) -> list[float]:
    return [math.fsum(column) / len(rows) for column in zip(*rows)]


def collect_node_prices(folder: Path, logger) -> dict[str, NodePriceSummary]:
    results = {}
    sources = {}
    folders = [folder, *sorted(path for path in folder.iterdir() if path.is_dir() and not path.is_symlink())]
    with excel_session():
        for directory in folders:
            for path in sorted(directory.iterdir()):
                if not path.is_file() or not is_node_price_file(path):
                    continue
                result = parse_node_prices(path)
                if result.market in results:
                    raise ValueError(f"{result.market}节点电价来源冲突：{sources[result.market]} 与 {path}，请仅保留一份来源")
                results[result.market] = result
                sources[result.market] = path
                counts = "、".join(
                    f"{group} {result.group_counts[group]}/{len(names)}" for group, names in NODE_GROUPS.items()
                )
                logger(f"节点电价：{path.name}，{result.day}，匹配节点数：海风 {result.count}、{counts}")
                logger(f"全省电价：{path.name}，{result.day}，直接读取第二个工作表的 96 点电价")
    return results
