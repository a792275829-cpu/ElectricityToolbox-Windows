from __future__ import annotations

import argparse
import base64
from array import array
import html
import json
import math
import re
import sys
from pathlib import Path

from openpyxl import load_workbook

if __package__ in (None, ""):
    sys.path.append(str(Path(__file__).resolve().parents[1]))

from src.analyze_500kv_section_gaps import (
    MIN_SECTION_INTERVALS,
    match_price_rows,
    parse_topology_edges,
    read_price_workbook,
    _topology_text,
)
from src.classify_500kv_nodes import topology_inventory
from src.node_city_catalog import NODE_CITY, city_pair_label, price_hierarchy
from src.region_curve_view import VIEW_HTML, view_assets
from shared.native.domain import backend_mode, invoke, with_native_session
from shared.native.excel import native_session_ready


REGION_CENTERS = {
    "粤北片": (113.55, 24.80),
    "清远片": (113.05, 23.75),
    "广州北部片": (113.35, 23.35),
    "佛山片": (113.05, 23.05),
    "广州南部片": (113.55, 22.95),
    "肇云片": (112.25, 23.25),
    "江门片": (112.75, 22.45),
    "阳江片": (111.75, 21.85),
    "茂湛片": (110.45, 21.35),
    "中珠片": (113.45, 22.25),
    "南粤柔直": (113.55, 21.95),
    "东莞片": (113.85, 22.95),
    "深圳片": (114.25, 22.55),
    "惠州片": (114.35, 23.05),
    "梅州河源片": (115.40, 24.05),
    "粤东片": (116.60, 23.55),
}

NODE_OVERRIDES = {
    "丹霞": (113.72, 25.05),
    "曲江": (113.58, 24.75),
    "库湾": (113.10, 24.95),
    "贤令山": (112.95, 24.25),
    "东坡": (113.25, 24.55),
    "振兴": (113.08, 24.10),
    "从西": (112.95, 23.90),
    "科北": (113.15, 23.65),
    "渡水": (113.35, 23.85),
    "凤安": (113.55, 23.65),
    "花都": (113.20, 23.40),
    "北郊": (113.25, 23.25),
    "木棉": (113.45, 23.25),
    # 以下公开地图可核实点使用实际站址；其余点仍按公开工程地点/片区相对方位近似。
    "罗洞": (112.99281, 23.15686),
    "西江": (112.80, 23.05),
    "凤城": (113.08991, 22.83043),
    "广南": (113.20, 22.95),
    "顺德": (113.25, 22.75),
    "楚庭": (113.26404, 22.99141),
    "狮洋": (113.70, 22.72),
    "玉城": (111.95, 23.35),
    "砚都": (112.25, 23.05),
    "沧江": (112.55, 22.90),
    "侨乡": (112.75, 22.65),
    "江门": (113.05, 22.30),
    "卧龙": (111.85, 21.95),
    "安澜": (111.65, 21.75),
    "蝶岭": (111.35, 21.90),
    "茂名": (110.95, 21.65),
    "鹅凰B": (110.65, 21.40),
    "立安": (110.35, 21.25),
    "港城": (110.25, 21.05),
    "东海岛": (110.55, 20.95),
    "芷寮": (110.85, 21.35),
    "香山": (113.40, 22.30),
    "主峰": (113.55, 22.25),
    "桂山": (113.80, 22.10),
    "金鼎": (113.60, 22.40),
    "加林": (113.25, 22.25),
    "文山": (113.10, 22.20),
    "南粤": (113.90, 21.95),
    "水乡": (113.65, 22.90),
    "崇焕": (113.85, 23.05),
    "莞城": (113.80, 22.95),
    "横沥": (114.05, 23.00),
    "宝安": (113.90, 22.60),
    "盛丰": (114.15, 22.65),
    "鹏城": (114.25, 22.55),
    "深圳": (114.10, 22.50),
    "现代": (114.35, 22.60),
    "东方": (114.45, 22.52),
    "紫荆": (114.55, 22.62),
    "屹百": (114.65, 22.72),
    "博罗": (114.18159, 23.24922),
    "穗东": (114.05, 23.00),
    "惠州": (114.55, 23.05),
    "崇文": (114.75, 23.25),
    "上寨": (115.25, 24.10),
    "敬州": (115.70, 24.25),
    "嘉应": (116.10, 24.00),
    "承龙开关站": (116.30, 23.75),
    "陆丰": (115.65, 22.95),
    "吉康": (115.95, 23.25),
    "征程": (116.15, 23.35),
    "福园": (116.45, 23.35),
    "祯州": (116.75, 23.20),
    "岐山": (116.65, 23.55),
    "榕江": (116.35, 23.70),
    "盘龙": (116.85, 23.65),
    "汕头": (116.95, 23.40),
    "韩江": (117.10, 23.65),
}

# 坐标来源等级会直接显示在节点悬浮提示中，避免把示意坐标误当成测绘坐标。
VERIFIED_NODE_SOURCES = {
    "罗洞": "OpenStreetMap公开站址",
    "凤城": "OpenStreetMap公开工程站址",
    "楚庭": "广州市发改委公开站址（番禺石壁二村）",
    "博罗": "OpenStreetMap公开站址",
}

REGION_COLORS = {
    "粤北、清远": "#38bdf8", "广佛、江门、珠海": "#8b5cf6", "东莞、深圳、惠州": "#14b8a6",
    "粤东": "#f59e0b", "粤西": "#f97316",
    "粤北片": "#6b8e23", "清远片": "#2e8b57", "广州北部片": "#008b8b",
    "佛山片": "#3b82c4", "广州南部片": "#5b6fd8", "肇云片": "#8467c4",
    "江门片": "#a05fb4", "阳江片": "#c35a88", "茂湛片": "#c7654c",
    "中珠片": "#d08b32", "南粤柔直": "#9a7b2f", "东莞片": "#4195a6",
    "深圳片": "#2878b8", "惠州片": "#467aa1", "梅州河源片": "#7b6aa8",
    "粤东片": "#a45b72", "未分片": "#7b8794",
}

TOPOLOGY_GROUP_REGIONS = {
    "粤北、清远": "粤北、清远",
    "广佛、江门、珠海": "广佛、江门、珠海",
    "东莞、深圳、惠州": "东莞、深圳、惠州",
    "粤东": "粤东",
    "粤西": "粤西",
    "江门、粤西": "粤西",
}

# 由公开广东省行政边界简化而来，保留主要海岸线和省界转折，取代原先的示意多边形。
GUANGDONG_OUTLINE = [
    (113.0872, 22.1261), (113.2668, 21.8716), (113.5658, 22.0727),
    (113.6699, 22.4356), (113.5687, 22.4119), (113.7405, 22.5343),
    (113.6977, 22.7374), (113.8918, 22.4426), (114.3983, 22.6028),
    (114.5069, 22.4386), (114.6278, 22.5030), (114.5145, 22.6607),
    (114.7096, 22.7877), (114.7474, 22.5816), (114.8836, 22.5402),
    (115.1986, 22.8219), (115.5742, 22.6505), (115.6324, 22.8600),
    (115.8187, 22.7314), (116.5056, 22.9309), (116.5664, 23.1343),
    (116.8147, 23.2076), (116.8992, 23.5189), (117.1929, 23.5617),
    (116.9620, 23.8614), (116.9987, 24.1790), (116.7583, 24.5466),
    (116.8012, 24.6783), (116.5301, 24.6049), (116.3948, 24.8779),
    (116.2513, 24.7934), (115.8973, 24.9371), (115.7571, 24.7499),
    (115.8441, 24.5627), (115.6861, 24.5470), (115.4129, 24.7929),
    (114.4288, 24.4863), (114.1690, 24.6897), (114.7356, 25.1220),
    (114.7429, 25.2745), (114.5404, 25.4170), (114.0399, 25.2507),
    (113.9979, 25.4442), (113.5860, 25.3074), (113.3033, 25.5158),
    (113.1520, 25.4922), (112.8518, 25.3334), (113.0345, 25.2014),
    (113.0119, 24.9461), (112.8735, 24.8967), (112.6598, 25.1328),
    (112.1873, 25.1831), (112.1711, 24.8627), (111.9275, 24.6294),
    (112.0618, 24.3682), (111.8779, 24.2289), (111.9403, 23.9877),
    (111.8106, 23.8070), (111.6549, 23.8333), (111.6653, 23.7000),
    (111.3997, 23.4694), (111.3587, 22.8892), (110.7602, 22.5808),
    (110.6835, 22.4734), (110.7897, 22.2867), (110.6789, 22.1727),
    (110.3485, 22.1959), (110.3876, 21.8904), (109.9862, 21.8791),
    (109.8983, 21.6496), (109.7664, 21.6680), (109.7856, 21.4569),
    (109.9047, 21.4301), (109.7575, 21.3468), (109.6549, 20.9035),
    (109.9135, 20.2194), (110.3275, 20.2516), (110.5458, 20.4275),
    (110.3937, 20.8167), (110.1777, 20.9071), (110.4224, 21.1907),
    (111.0613, 21.4492), (111.8628, 21.5570), (112.1365, 21.7938),
    (112.2631, 21.6935), (112.6394, 21.7560), (112.8004, 21.9248),
    (112.9445, 21.8421), (113.0872, 22.1261),
]

LON_MIN, LON_MAX = 109.45, 117.45
LAT_MIN, LAT_MAX = 20.05, 25.65
SVG_W, SVG_H = 1500, 1020
DIAGRAM_PADDING_X = 92
DIAGRAM_PADDING_Y = 50


@with_native_session
def build_map_html(
    topology_path: Path,
    original_price_path: Path,
    processed_price_path: Path,
    analysis_path: Path,
    output_path: Path,
    node_positions_path: Path | None = None,
    *,
    analysis_data: dict | None = None,
    raw_stats: dict[str, int] | None = None,
    processed_stats: dict[str, int] | None = None,
    threshold: float = 80.0,
    maintenance_data: dict | None = None,
) -> None:
    topology_path = Path(topology_path)
    original_price_path = Path(original_price_path)
    processed_price_path = Path(processed_price_path)
    analysis_path = Path(analysis_path)
    output_path = Path(output_path)

    if analysis_data is None:
        edges, skipped_duplicates = parse_topology_edges(topology_path)
        time_headers, price_rows = read_price_workbook(processed_price_path)
        edge_summary = _read_sheet_dicts(analysis_path, "断面汇总")
        interval_details = _read_sheet_dicts(analysis_path, "逐时段明细")
        group_summary = _read_sheet_dicts(analysis_path, "片区汇总")
    else:
        edges, skipped_duplicates = analysis_data["edges"], analysis_data["skipped_duplicates"]
        time_headers, price_rows = analysis_data["time_headers"], analysis_data["price_rows"]
        edge_summary = _analysis_records(analysis_data["edge_summary"])
        interval_details = _analysis_records(analysis_data["interval_details"])
        group_summary = _analysis_records(analysis_data["group_summary"])
    topology_nodes = sorted({edge.a for edge in edges} | {edge.b for edge in edges})
    curve_names, connected_names = topology_inventory(topology_path)
    all_matches = match_price_rows(dict.fromkeys([*topology_nodes, *curve_names]), price_rows)
    matched_rows = {name: all_matches[name] for name in topology_nodes if name in all_matches}
    node_regions = _parse_node_regions(topology_path)
    for edge in edges:
        inferred_region = TOPOLOGY_GROUP_REGIONS.get(edge.group)
        if inferred_region:
            node_regions.setdefault(edge.a, inferred_region)
            node_regions.setdefault(edge.b, inferred_region)
    if raw_stats is None:
        raw_stats = _workbook_stats(original_price_path)
    if processed_stats is None:
        processed_stats = _workbook_stats(processed_price_path)

    discovered_positions_path = (
        Path(node_positions_path)
        if node_positions_path is not None
        else topology_path.parent / "data" / "500kv_node_positions.json"
    )
    node_cities = {}
    if discovered_positions_path.exists():
        positions_payload = json.loads(discovered_positions_path.read_text(encoding='utf-8'))
        coordinates, coordinate_metadata = _build_diagram_coordinates(
            topology_nodes,
            discovered_positions_path,
            payload=positions_payload,
        )
        node_cities = {
            n['name']: n['city']
            for n in positions_payload.get('nodes', [])
            if n.get('city')
        }
    else:
        coordinates = _build_coordinates(topology_nodes, node_regions)
        coordinate_metadata = {
            "coordinate_mode": "geographic-fallback",
            "coordinate_source": "公开站址与片区相对方位",
            "node_positions_path": "",
        }
    severity_by_edge = _build_edge_payloads(
        edges,
        edge_summary,
        interval_details,
        coordinates,
        time_headers,
        matched_rows,
    )
    if node_cities:
        for edge in severity_by_edge:
            edge['city_label'] = '-'.join(dict.fromkeys(
                node_cities.get(edge[k], NODE_CITY.get(edge[k], '未分类')) for k in ('a', 'b')))
    blocked_nodes = {edge["a"] for edge in severity_by_edge if edge["is_section"]} | {
        edge["b"] for edge in severity_by_edge if edge["is_section"]
    }
    nodes = _build_node_payloads(topology_nodes, node_regions, coordinates, matched_rows, time_headers, blocked_nodes)
    regions = _build_region_payloads(nodes)
    curve_regions = price_hierarchy(curve_names, node_cities or None)
    administrative = {name: (region["name"], city["name"])
                      for region in curve_regions for city in region["cities"] for name in city["nodes"]}
    curve_rows = all_matches
    curve_nodes = [{"name": name, "region": administrative[name][0], "city": administrative[name][1],
                    "connected": name in connected_names,
                    "prices": [curve_rows[name]["prices"].get(t) for t in time_headers] if name in curve_rows else []}
                   for region in curve_regions for city in region["cities"] for name in city["nodes"]]

    uncomputed_edges = []
    calculable_edges = 0
    for edge in edges:
        missing_ends = [name for name in (edge.a, edge.b) if name not in matched_rows]
        if missing_ends:
            uncomputed_edges.append({
                "edge": f"{edge.a}-{edge.b}",
                "a": edge.a,
                "b": edge.b,
                "missing_endpoints": missing_ends,
                "reason": f"端点缺少电价（{'、'.join(missing_ends)}）",
            })
            continue
        pa = matched_rows[edge.a]["prices"]
        pb = matched_rows[edge.b]["prices"]
        has_pair = any(
            pa.get(time_headers[i]) is not None
            and pb.get(time_headers[i]) is not None
            and pa.get(time_headers[i - 1]) is not None
            and pb.get(time_headers[i - 1]) is not None
            for i in range(1, len(time_headers))
        )
        if not has_pair:
            uncomputed_edges.append({
                "edge": f"{edge.a}-{edge.b}",
                "a": edge.a,
                "b": edge.b,
                "missing_endpoints": [],
                "reason": "两端缺少共同有效的相邻时点电价",
            })
        else:
            calculable_edges += 1

    data = {
        "nodes": nodes,
        "regions": regions,
        "curve_data": {"regions": curve_regions, "nodes": curve_nodes},
        "edges": severity_by_edge,
        "time_headers": time_headers,
        "group_summary": group_summary,
        "metadata": {
            "original_path": str(original_price_path),
            "processed_path": str(processed_price_path),
            "analysis_path": str(analysis_path),
            "topology_path": str(topology_path),
            "original_rows": raw_stats["rows"],
            "processed_rows": processed_stats["rows"],
            "skipped_duplicate_edges": skipped_duplicates,
            "missing_price_nodes": [node for node in topology_nodes if node not in matched_rows],
            "topology_edges": len(edges),
            "calculable_edges": calculable_edges,
            "uncomputed_edges": uncomputed_edges,
            "min_section_intervals": MIN_SECTION_INTERVALS,
            "threshold": float(threshold),
            "section_interval_basis": "daily_accumulated",
            "severity_basis": "intervals_and_max_abs_diff",
            "layout_canvas_width": SVG_W,
            "layout_canvas_height": SVG_H,
            **coordinate_metadata,
        },
    }

    if maintenance_data is not None:
        from shared.section.maintenance import attach_maintenance
        attach_maintenance(data, maintenance_data)
        summary = data["maintenance"]
        print(
            f"检修核对：运行日 {summary['run_date']}，对比日 {summary['compare_date']}；"
            f"500kV 检修 {summary['voltage_500']} 条，线路/开关 {summary['line_records']} 条，"
            f"匹配 {summary['matched_edges']} 条边（{summary['matched_records']} 条），"
            f"未匹配 {len(summary['unmatched'])} 条，其他设备 {len(summary['separate'])} 条。",
            flush=True,
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(_render_html(data), encoding="utf-8")


def _analysis_records(records):
    # Keep the same numeric representation as the standalone XLSX round trip.
    from openpyxl.compat.strings import safe_string
    from openpyxl.worksheet._reader import _cast_number
    def value(item):
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            return _cast_number(safe_string(item))
        return _clean_cell(item)
    return [{key: value(item) for key, item in row.items()} for row in records]


def _read_sheet_dicts(path: Path, sheet_name: str) -> list[dict[str, object]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook[sheet_name]
        rows = sheet.iter_rows(values_only=True)
        try:
            headers = [str(value) for value in next(rows)]
        except StopIteration:
            return []
        return [{header: _clean_cell(value) for header, value in zip(headers, row)}
                for row in rows if not all(value is None for value in row)]
    finally:
        workbook.close()


def _parse_node_regions(topology_path: Path) -> dict[str, str]:
    text = _topology_text(topology_path)
    lines = text.splitlines()
    in_section = False
    current_region = ""
    mapping = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not in_section:
            in_section = bool(re.match(r"^##\s+1\.", line))
            continue
        if re.match(r"^##\s+2\.", line):
            break
        if not line:
            continue
        if line.startswith("### "):
            current_region = line[4:].strip()
            continue
        if current_region:
            for node in re.split(r"[，,、]", line):
                node = node.strip()
                if node and not node.startswith("原 "):
                    mapping[node] = current_region
    return mapping


def _workbook_stats(path: Path) -> dict[str, int]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            if sheet.max_row is None:
                sheet.calculate_dimension(force=True)
        rows = sum(max(sheet.max_row - 1, 0) for sheet in workbook.worksheets)
        return {"rows": rows, "sheets": len(workbook.worksheets)}
    finally:
        workbook.close()


def _build_coordinates(nodes: list[str], node_regions: dict[str, str]) -> dict[str, dict[str, float]]:
    region_counts: dict[str, int] = {}
    coordinates = {}
    for node in nodes:
        if node in NODE_OVERRIDES:
            lon, lat = NODE_OVERRIDES[node]
        else:
            region = node_regions.get(node, "")
            base_lon, base_lat = REGION_CENTERS.get(region, (113.6, 23.2))
            index = region_counts.get(region, 0)
            region_counts[region] = index + 1
            angle = index * 2.3999632297
            radius = 0.10 + 0.035 * index
            lon = base_lon + math.cos(angle) * radius
            lat = base_lat + math.sin(angle) * radius
        x, y = _project(lon, lat)
        coordinates[node] = {"lon": lon, "lat": lat, "x": x, "y": y}
    return coordinates


def _build_diagram_coordinates(
    nodes: list[str],
    positions_path: Path,
    *,
    payload: dict | None = None,
) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    if payload is None:
        payload = json.loads(Path(positions_path).read_text(encoding="utf-8"))
    image = payload.get("image", {})
    image_width = float(image.get("width", 0))
    image_height = float(image.get("height", 0))
    if image_width <= 0 or image_height <= 0:
        raise ValueError(f"锚点文件缺少有效接线图尺寸: {positions_path}")

    records = {str(record.get("name", "")): record for record in payload.get("nodes", [])}
    missing = [
        node
        for node in nodes
        if node not in records
        or records[node].get("status") != "verified"
        or not records[node].get("anchor")
    ]
    if missing:
        raise ValueError(f"以下拓扑节点缺少已确认接线图锚点: {', '.join(missing)}")

    scale = min(
        (SVG_W - DIAGRAM_PADDING_X * 2) / image_width,
        (SVG_H - DIAGRAM_PADDING_Y * 2) / image_height,
    )
    offset_x = (SVG_W - image_width * scale) / 2
    offset_y = (SVG_H - image_height * scale) / 2
    coordinates: dict[str, dict[str, object]] = {}
    for node in nodes:
        anchor = records[node]["anchor"]
        diagram_x = float(anchor["x"])
        diagram_y = float(anchor["y"])
        coordinates[node] = {
            "x": round(offset_x + diagram_x * scale, 2),
            "y": round(offset_y + diagram_y * scale, 2),
            "diagram_x": round(diagram_x, 2),
            "diagram_y": round(diagram_y, 2),
            "position_label": f"接线图锚点 {diagram_x:.0f}, {diagram_y:.0f}",
        }

    return coordinates, {
        "coordinate_mode": "wiring-diagram",
        "coordinate_source": str(image.get("path", "wiring_diagram.png")),
        "node_positions_path": str(positions_path),
        "diagram_width": image_width,
        "diagram_height": image_height,
        "diagram_scale": round(scale, 8),
    }


def _build_node_payloads(
    nodes: list[str],
    node_regions: dict[str, str],
    coordinates: dict[str, dict[str, float]],
    matched_rows: dict[str, dict[str, object]],
    time_headers: list[str],
    blocked_nodes: set[str],
) -> list[dict[str, object]]:
    payload = []
    for node in nodes:
        price_row = matched_rows.get(node)
        coordinate = coordinates[node]
        prices = []
        raw_name = ""
        if price_row:
            raw_name = str(price_row["raw_name"])
            prices = [price_row["prices"].get(time_header) for time_header in time_headers]
        if "diagram_x" in coordinate:
            location_accuracy = "已确认接线图锚点"
            location_source = "人工校准接线图节点位置"
        else:
            location_accuracy = "公开站址" if node in VERIFIED_NODE_SOURCES else "片区校核近似"
            location_source = VERIFIED_NODE_SOURCES.get(node, "公开工程地点与片区相对方位")
            coordinate = {
                **coordinate,
                "position_label": f"{float(coordinate['lon']):.5f}, {float(coordinate['lat']):.5f}",
            }
        payload.append(
            {
                "name": node,
                "region": node_regions.get(node, "未分片"),
                "city": NODE_CITY.get(node, "未分类"),
                "raw_name": raw_name,
                "prices": prices,
                "blocked": node in blocked_nodes,
                "location_accuracy": location_accuracy,
                "location_source": location_source,
                **coordinate,
            }
        )
    return payload


def _build_region_payloads(nodes: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = {}
    for node in nodes:
        grouped.setdefault(str(node["region"]), []).append(node)

    payload = []
    for region, members in sorted(grouped.items()):
        xs = [float(node["x"]) for node in members]
        ys = [float(node["y"]) for node in members]
        payload.append(
            {
                "name": region,
                "color": REGION_COLORS.get(region, REGION_COLORS["未分片"]),
                "count": len(members),
                "x": round(sum(xs) / len(xs), 2),
                "y": round(sum(ys) / len(ys), 2),
                "rx": round(max((max(xs) - min(xs)) / 2 + 30, 34), 2),
                "ry": round(max((max(ys) - min(ys)) / 2 + 24, 28), 2),
            }
        )
    return payload


def _build_edge_payloads(
    edges,
    edge_summary: list[dict[str, object]],
    interval_details: list[dict[str, object]],
    coordinates: dict[str, dict[str, float]],
    time_headers: list[str] | None = None,
    matched_rows: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    summary_by_edge = {
        str(row["edge"]): row
        for row in edge_summary
        if int(float(row.get("intervals", 0))) >= MIN_SECTION_INTERVALS
    }
    detail_counts = {}
    congestion_by_edge: dict[str, dict[str, float]] = {}
    for row in interval_details:
        edge_name = str(row["edge"])
        detail_counts[edge_name] = detail_counts.get(edge_name, 0) + 1
        congestion_by_edge.setdefault(edge_name, {})[str(row["time"])] = float(row["abs_diff"])
    flow_directions_by_edge = _build_flow_directions(
        edges,
        matched_rows or {},
        time_headers or [],
    )

    gap_scores = [float(row["max_abs_diff"]) for row in summary_by_edge.values()]
    interval_scores = [float(row["intervals"]) for row in summary_by_edge.values()]

    def normalize(value: float, values: list[float]) -> float:
        if not values or max(values) == min(values):
            return 1.0
        return (value - min(values)) / (max(values) - min(values))

    payload = []
    for edge in edges:
        edge_name = f"{edge.a}-{edge.b}"
        summary = summary_by_edge.get(edge_name)
        flow = flow_directions_by_edge.get(
            edge_name,
            {"kind": "none", "directions": [], "by_time": {}},
        )
        score = 0.0
        severity = 0.0
        gap_severity = 0.0
        interval_severity = 0.0
        if summary:
            score = float(summary["max_abs_diff"])
            gap_severity = normalize(score, gap_scores)
            interval_severity = normalize(float(summary["intervals"]), interval_scores)
            severity = 0.15 + 0.85 * (gap_severity + interval_severity) / 2

        payload.append(
            {
                "group": edge.group,
                "city_label": city_pair_label(edge.a, edge.b),
                "edge": edge_name,
                "a": edge.a,
                "b": edge.b,
                "x1": coordinates[edge.a]["x"],
                "y1": coordinates[edge.a]["y"],
                "x2": coordinates[edge.b]["x"],
                "y2": coordinates[edge.b]["y"],
                "is_section": bool(summary),
                "intervals": int(float(summary["intervals"])) if summary else 0,
                "windows": summary.get("windows", "") if summary else "",
                "max_abs_diff": float(summary["max_abs_diff"]) if summary else 0.0,
                "max_time": summary.get("max_time", "") if summary else "",
                "max_low": summary.get("max_low", "") if summary else "",
                "max_high": summary.get("max_high", "") if summary else "",
                "main_direction": summary.get("main_direction", "") if summary else "",
                "direction_counts": summary.get("direction_counts", "") if summary else "",
                "detail_count": detail_counts.get(edge_name, 0),
                "congestion_by_time": congestion_by_edge.get(edge_name, {}),
                "gap_severity": gap_severity,
                "interval_severity": interval_severity,
                "severity_score": severity,
                "severity": severity,
                "flow_kind": flow["kind"],
                "flow_directions": flow["directions"],
                "flow_by_time": flow["by_time"],
            }
        )
    return payload


def _build_flow_directions(
    edges,
    matched_rows: dict[str, dict[str, object]],
    time_headers: list[str],
) -> dict[str, dict[str, object]]:
    """Build price-direction summaries for every edge with two usable price series."""
    if not edges or not matched_rows or not time_headers:
        return {}

    edges = list(edges)
    mode = backend_mode()
    threshold = 5_000 if native_session_ready() else 60_000
    if (mode == "rust" or mode == "auto" and len(edges) * len(time_headers) >= threshold) and (
        len(set(time_headers)) == len(time_headers)
    ):
        native = _native_flows(edges, matched_rows, time_headers)
        if native is not None:
            return native
    return _reference_flows(edges, matched_rows, time_headers)


def _native_flows(edges, matched_rows, times):
    # Windows x64 little-endian f64. Send each node once, regardless of its degree.
    usable = [e for e in edges if matched_rows.get(e.a) and matched_rows.get(e.b)]
    if not usable:
        return {}
    nodes = dict.fromkeys(name for e in usable for name in (e.a, e.b))
    prices = array("d")
    for index, name in enumerate(nodes):
        nodes[name] = index
        row = matched_rows[name]["prices"]
        for t in times:
            value = row.get(t)
            if isinstance(value, (int, float)):
                if not math.isfinite(value):
                    return None
                prices.append(value)
            else:
                prices.append(math.nan)
    flows = invoke("sections", "map_flows", dict(
        times=times, nodes=list(nodes), minimum=MIN_SECTION_INTERVALS,
        edges=[[nodes[e.a], nodes[e.b]] for e in usable],
        prices=base64.b64encode(prices).decode("ascii"),
    ))
    if flows is None:
        return None
    result = {}
    for e, (series, directions) in zip(usable, flows, strict=True):
        if directions:
            names = {"1": f"{e.a}->{e.b}", "2": f"{e.b}->{e.a}"}
            result[f"{e.a}-{e.b}"] = {
                "kind": "bidirectional" if len(directions) > 1 else "single",
                "directions": directions,
                "by_time": {t: names[c] for t, c in zip(times, series, strict=True) if c != "0"},
            }
    return result


def _reference_flows(edges, matched_rows, time_headers):
    time_index = {time: index for index, time in enumerate(time_headers)}
    rows_by_edge: dict[str, list[dict[str, object]]] = {}
    for edge in edges:
        price_row_a = matched_rows.get(edge.a)
        price_row_b = matched_rows.get(edge.b)
        if not price_row_a or not price_row_b:
            continue
        rows = []
        for time in time_headers:
            price_a = price_row_a["prices"].get(time)
            price_b = price_row_b["prices"].get(time)
            if not isinstance(price_a, (int, float)) or not isinstance(price_b, (int, float)):
                continue
            difference = float(price_b) - float(price_a)
            if abs(difference) < 1e-9:
                continue
            low, high = (edge.a, edge.b) if difference > 0 else (edge.b, edge.a)
            rows.append(
                {
                    "edge": f"{edge.a}-{edge.b}",
                    "time": time,
                    "direction": f"{low}->{high}",
                    "abs_diff": abs(difference),
                }
            )
        if rows:
            rows_by_edge[f"{edge.a}-{edge.b}"] = rows

    result: dict[str, dict[str, object]] = {}
    for edge_name, rows in rows_by_edge.items():
        rows.sort(key=lambda row: time_index[str(row["time"])])
        valid_rows: list[dict[str, object]] = []
        run: list[dict[str, object]] = []

        def finish_run() -> None:
            if len(run) >= MIN_SECTION_INTERVALS:
                valid_rows.extend(run)

        for row in rows:
            if not run:
                run = [row]
                continue
            previous = run[-1]
            is_next = time_index[str(row["time"])] == time_index[str(previous["time"])] + 1
            same_direction = str(row["direction"]) == str(previous["direction"])
            if is_next and same_direction:
                run.append(row)
            else:
                finish_run()
                run = [row]
        finish_run()

        direction_rows: dict[str, list[dict[str, object]]] = {}
        for row in valid_rows or rows:
            direction_rows.setdefault(str(row["direction"]), []).append(row)

        if not valid_rows:
            primary_direction = max(
                direction_rows,
                key=lambda direction: (len(direction_rows[direction]), direction),
            )
            direction_rows = {primary_direction: direction_rows[primary_direction]}

        directions = []
        for direction, direction_items in direction_rows.items():
            direction_items.sort(key=lambda row: time_index[str(row["time"])])
            directions.append(
                {
                    "direction": direction,
                    "intervals": len(direction_items),
                    "windows": _flow_windows(
                        [str(row["time"]) for row in direction_items],
                        time_headers,
                        time_index,
                    ),
                    "max_abs_diff": max(
                        float(row.get("abs_diff", 0) or 0) for row in direction_items
                    ),
                }
            )
        directions.sort(key=lambda item: (-int(item["intervals"]), str(item["direction"])))
        result[edge_name] = {
            "kind": "bidirectional" if len(directions) > 1 else "single",
            "directions": directions,
            "by_time": {
                str(row["time"]): str(row["direction"])
                for row in rows
            },
        }
    return result


def _flow_windows(
    times: list[str], time_headers: list[str], time_index: dict[str, int] | None = None
) -> str:
    if time_index is None:
        time_index = {time: index for index, time in enumerate(time_headers)}
    indexes = sorted({time_index[time] for time in times})
    windows = []
    start = previous = indexes[0]
    for index in indexes[1:]:
        if index == previous + 1:
            previous = index
            continue
        windows.append((time_headers[start], time_headers[previous]))
        start = previous = index
    windows.append((time_headers[start], time_headers[previous]))
    return "; ".join(start if start == end else f"{start}-{end}" for start, end in windows)


def _clean_cell(value):
    if value is None:
        return ""
    return value


def _project(lon: float, lat: float) -> tuple[float, float]:
    x = 84 + (lon - LON_MIN) / (LON_MAX - LON_MIN) * (SVG_W - 168)
    y = 72 + (LAT_MAX - lat) / (LAT_MAX - LAT_MIN) * (SVG_H - 144)
    return round(x, 2), round(y, 2)


def _outline_points() -> str:
    return " ".join(f"{x},{y}" for x, y in (_project(lon, lat) for lon, lat in GUANGDONG_OUTLINE))


def _render_html(data: dict[str, object]) -> str:
    json_data = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    curve_css, curve_js = view_assets()
    maintenance_css = Path(__file__).with_name("maintenance_view.css").read_text(encoding="utf-8")
    maintenance_js = Path(__file__).with_name("maintenance_view.js").read_text(encoding="utf-8")
    outline = _outline_points()
    diagram_mode = data.get("metadata", {}).get("coordinate_mode") == "wiring-diagram"
    try:
        threshold_text = f"{float(data.get('metadata', {}).get('threshold', 80.0)):g}"
    except (TypeError, ValueError):
        threshold_text = "80"
    artifact_title = "广东电网 500kV 接线拓扑与电价分析" if diagram_mode else "广东省电网 500kV 节点断面地图"
    map_label = "广东500kV接线拓扑与节点电价图" if diagram_mode else "广东500kV节点断面地图"
    if diagram_mode:
        substrate = f"""
            <defs>
              <pattern id="schematicGrid" width="40" height="40" patternUnits="userSpaceOnUse">
                <path d="M 40 0 L 0 0 0 40" class="schematic-grid"></path>
              </pattern>
            </defs>
            <rect class="schematic-field" x="24" y="24" width="{SVG_W - 48}" height="{SVG_H - 48}" rx="28"></rect>
            <rect class="schematic-grid-field" x="24" y="24" width="{SVG_W - 48}" height="{SVG_H - 48}" rx="28"></rect>
        """
    else:
        substrate = f'<polygon class="province" points="{outline}"></polygon><polyline class="coast" points="{outline}"></polyline>'
    uncomputed_list = data.get("metadata", {}).get("uncomputed_edges") or []
    calculable_count = data.get("metadata", {}).get("calculable_edges")
    if uncomputed_list:
        items_html = "".join(
            f"<li><strong>{html.escape(item['edge'])}</strong>：{html.escape(item['reason'])}</li>"
            for item in uncomputed_list
        )
        uncomputed_disclosure = (
            f'<details class="uncomputed-disclosure" role="region" aria-label="未计算价差范围说明">'
            f'<summary>可计算 {calculable_count} 条 · 缺价未计算 {len(uncomputed_list)} 条（未计算不代表未发现阻塞，点击查看明细）</summary>'
            f'<ul>{items_html}</ul></details>'
        )
    else:
        uncomputed_disclosure = ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{artifact_title}</title>
  <style>
    :root {{
      color-scheme: light; --ink:#16202a; --muted:#6c7c8c; --line:#e1e7ee;
      --panel:#ffffff; --soft:#f3f6f9; --accent:#b42318; --focus:#1d567e;
      --selected:#e4eff8; --hover:#eaedf2; --control-line:#c4cfdb; --input-line:#c4cfdb;
      --shadow:0 2px 8px rgb(15 23 42 / 6%);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
      color: var(--ink);
      background: var(--soft);
    }}
    .app {{
      font-size:13px;
      line-height:1.5;
      min-height:100dvh;
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(280px, 25vw);
    }}
    .map-pane {{
      padding:0 2px 2px;
      min-width: 0;
      height:100dvh;
      display:flex;
      flex-direction:column;
      gap:0;
    }}
    h1 {{
      margin: 0;
      font-size:clamp(1.05rem, .9rem + .65vw, 1.5rem);
      line-height:1.3;
      color:inherit;
    }}
    .header-actions {{ display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }}
    .icon-button {{
      min-height:32px; font-size:12px; border: 1px solid var(--line); border-radius: 10px; padding: 0 12px;
      background: var(--panel); color: var(--ink); cursor: pointer;
      font-weight: 600;
    }}
    .icon-button:hover {{ border-color: var(--control-line); color: var(--focus); background:var(--hover); }}
    button:focus-visible, input:focus-visible, select:focus-visible {{
      outline:2px solid var(--focus); outline-offset:2px;
    }}
    .map-toolbar {{
      min-height: 48px;
      display: flex;
      align-items: center;
      justify-content:flex-end;
      gap:12px;
      padding:8px 12px;
      flex-wrap:wrap;
      flex-shrink:0;
      border-bottom: 1px solid var(--line);
      background: var(--panel);
    }}
    .layer-toggles {{ display:flex; align-items:center; flex:1; gap:6px; flex-wrap:wrap; }}
    .node-search {{
      width: 190px; min-height: 32px; border:1px solid var(--input-line);
      padding:0 10px; color:var(--ink); background:var(--soft); outline:none; font-size:12px;
    }}
    .node-search:focus {{ border-color:var(--focus); outline:2px solid var(--focus); outline-offset:1px; }}
    .threshold-control {{
      display:flex; align-items:center; gap:6px; flex:0 0 auto; margin-right:auto; padding:0 2px;
    }}
    .threshold-label {{ font-size:12px; font-weight:700; color:var(--muted); letter-spacing:.02em; white-space:nowrap; }}
    .threshold-input {{
      width:74px; min-height:32px; border:1px solid var(--input-line); padding:0 8px;
      background:var(--soft); color:var(--ink); font-size:13px; font-weight:700;
      font-variant-numeric:tabular-nums; outline:none;
    }}
    .threshold-input:focus {{ border-color:var(--focus); outline:2px solid var(--focus); outline-offset:1px; }}
    .threshold-unit {{ font-size:11px; color:var(--muted); white-space:nowrap; }}
    .threshold-reset {{
      min-height:28px; border:1px solid var(--line); border-radius:8px; padding:0 8px;
      background:transparent; color:var(--muted); font-size:11px; cursor:pointer;
    }}
    .threshold-reset:hover {{ border-color:var(--control-line); color:var(--focus); background:var(--hover); }}
    .threshold-count {{ font-size:11px; font-weight:700; color:var(--accent); white-space:nowrap; }}
    .toggle {{
      border: 1px solid var(--line); background: var(--soft); color: var(--ink);
      border-radius: 8px; padding: 6px 9px; font-size: 12px; cursor: pointer;
    }}
    .toggle:hover {{ border-color:var(--control-line); }}
    .toggle[aria-pressed="true"] {{ color: var(--focus); border-color:var(--control-line); background:var(--selected); }}
    .toggle[aria-pressed="false"] {{ color: var(--muted); background: var(--soft); }}
    .is-hidden {{ display: none; }}
    .map-shell {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius:6px;
      overflow: hidden;
      position: relative;
      min-height: 0;
      flex:1;
      display:flex;
      flex-direction:column;
      box-shadow: var(--shadow);
    }}
    .zoom-controls {{ display:flex; align-items:center; gap:6px; flex-shrink:0; }}
    .zoom-controls button {{
      width: 34px;
      height: 34px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: var(--soft);
      color: var(--ink);
      font-size: 18px;
      font-weight: 700;
      cursor: pointer;
      line-height: 1;
    }}
    .zoom-controls #toggleFlow {{ width:auto; padding:6px 9px; font-size:12px; font-weight:400; }}
    .zoom-controls button:hover {{
      background: var(--hover);
    }}
    svg {{
      display: block;
      width: 100%;
      height: calc(100vh - 139px);
      min-height: 590px;
      background: #eaf0f5;
    }}
    #map {{
      height:0;
      flex:1 1 0;
      min-height:0;
      max-height:none;
      cursor: default;
      touch-action: none;
      overscroll-behavior: contain;
    }}
    #map.is-panning {{ cursor: grabbing; }}
    #map:focus-visible {{ outline:2px solid var(--focus); outline-offset:-2px; }}
    .map-key-help {{
      position:absolute; width:1px; height:1px; overflow:hidden;
      clip-path:inset(50%); white-space:nowrap;
    }}
    .province {{
      fill: #f8fcfd;
      stroke: #96aebd;
      stroke-width: 1.4;
    }}
    .coast {{
      fill: none;
      stroke: #7896a9;
      stroke-width: 1;
      stroke-dasharray: 4 7;
    }}
    .schematic-field {{ fill: #fbfdff; stroke: #b9c9d7; stroke-width:1.2; }}
    .schematic-grid-field {{ fill:url(#schematicGrid); opacity: .72; pointer-events:none; }}
    .schematic-grid {{ fill:none; stroke: #c7d4df; stroke-width:.7; opacity: .58; }}
    .region-area {{
      fill-opacity: .045;
      stroke-width: 1.3;
      stroke-dasharray: 7 6;
      pointer-events: none;
    }}
    .region-label {{
      font-size: 11px;
      font-weight: 800;
      fill: #9fb6ca;
      opacity: .72;
      text-anchor: middle;
      paint-order: stroke;
      stroke: #eaf0f5;
      stroke-width: 4px;
      pointer-events: none;
    }}
    .edge {{
      stroke: #526b7f;
      stroke-width: 1.15;
      opacity: .58;
      pointer-events: stroke;
      stroke-dasharray: none;
    }}
    .edge-hit {{
      fill: none;
      stroke: transparent;
      stroke-width: 18;
      pointer-events: stroke;
      cursor: pointer;
      vector-effect: non-scaling-stroke;
    }}
    .edge-hit:focus {{ outline: none; }}
    .edge-hit:focus-visible + .edge {{
      opacity: 1;
      stroke: #38a7d1 !important;
      stroke-width: 3.2 !important;
      filter: drop-shadow(0 0 4px rgba(56,214,255,.55));
    }}
    .edge-hit.section-hit:focus-visible + .edge.section {{
      stroke: #8b0000 !important;
      stroke-width: 10 !important;
    }}
    .edge:not(.section).hover, .edge:not(.section).active {{
      opacity: 1;
      stroke: #38a7d1 !important;
      stroke-width: 3.2 !important;
    }}
    .edge.section {{
      opacity: 1;
      cursor: pointer;
      stroke-linecap: round;
      stroke-dasharray: none;
      filter: drop-shadow(0 1px 2px rgba(120, 0, 0, .30));
    }}
    .edge.section:hover, .edge.section.active {{
      stroke: #8b0000 !important;
      stroke-width: 10 !important;
    }}
    .edge.section:focus {{
      outline: none;
    }}
    .edge.section:focus-visible {{
      stroke: #8b0000 !important;
      stroke-width: 10 !important;
    }}
    .edge.section.connected {{ stroke: var(--accent) !important; }}
    .flow-arrow {{ cursor: pointer; outline: none; }}
    .flow-arrow-hit {{
      stroke: transparent;
      stroke-width: 20;
      pointer-events: stroke;
    }}
    .flow-arrow-line {{ stroke:#087ca7; stroke-width:1.3; opacity:.3; pointer-events:none; vector-effect:non-scaling-stroke; }}
    .flow-packet {{ color:#0069d8; pointer-events:none; }}
    .flow-packet path {{ fill:none; stroke:currentColor; stroke-width:3; stroke-linecap:round; stroke-linejoin:round; vector-effect:non-scaling-stroke; }}
    .flow-packet .flow-tail {{ opacity:.42; stroke-width:2.4; }}
    .flow-arrow:hover .flow-packet,.flow-arrow:focus-visible .flow-packet {{ color:#ed6600; }}
    .flow-arrow.context-dimmed {{ opacity:.14; }}
    @media (prefers-reduced-motion:reduce) {{ .flow-packet {{ opacity:1!important; }} }}
    .flow-arrow.section-flow .flow-packet {{ color:#d92335; }}
    .flow-arrow.section-flow .flow-arrow-line {{ stroke:#d92335; }}
    .node {{
      fill: #1478a8;
      stroke: #075985;
      stroke-width: 1.2;
      opacity: .96;
    }}
    .node-group {{ cursor:pointer; outline:none; }}
    .node-hit {{ fill:transparent; stroke:none; pointer-events:all; }}
    .node-group:hover .node, .node-group:focus-visible .node, .node-group.active .node {{
      opacity:1; stroke:var(--focus)!important; stroke-width:3.2;
    }}
    .node-group.context-dimmed {{ opacity:.24; }}
    .node-group.search-dimmed {{ opacity:.10; }}
    .node-group.search-match {{ opacity:1!important; }}
    #nodeLabels .label.search-match {{ fill:#064e3b!important; opacity:1!important; font-weight:800; }}
    .node.blocked {{
      fill: #ffe5e8;
      stroke: #ff3158;
      stroke-width: 2.8;
      opacity: 1;
      filter: drop-shadow(0 1px 3px rgba(120,0,0,.35));
    }}
    .node.missing {{
      fill: #fff;
      stroke: #6f7f8d;
      stroke-dasharray: 2 2;
      stroke-width: 1.4;
    }}
    .label {{
      font-size: 10px;
      font-weight: 600;
      fill: #243b4d;
      paint-order: stroke;
      stroke: #fbfdff;
      stroke-width: 5px;
      pointer-events: all;
      cursor: pointer;
      vector-effect: non-scaling-stroke;
    }}
    .label-leader {{
      fill: none;
      stroke: #6f8799;
      stroke-width: .8;
      stroke-linecap: round;
      opacity: .72;
      pointer-events: none;
      vector-effect: non-scaling-stroke;
    }}
    .label-leader.is-idle {{ display:none; }}
    .blocked-label {{
      font-size: 13px;
      font-weight: 800;
      fill: #991b1b;
      stroke-width: 4px;
      stroke: #fff7f7;
    }}
    .edge.connected {{ stroke:#006f9f!important; opacity:1; filter:drop-shadow(0 0 3px rgba(0,111,159,.28)); }}
    .edge.context-dimmed {{ opacity:.10; }}
    .node-group.neighbor .node {{ opacity:1; stroke:#005f8a!important; stroke-width:2.4; }}
    .node-group.search-match .node {{ opacity:1; fill:#116149!important; stroke:#064e3b!important; stroke-width:3.2; }}
    .topology-timeline {{ flex-shrink:0; padding:6px 8px; border-top:1px solid var(--line); background:var(--panel); }}
    .topology-time-controls {{ display:flex; align-items:flex-start; gap:6px; }}
    .topology-timeline .time-slider {{ height:22px; }}
    .topology-timeline .time-slider-track {{ --time-row-top:22px; --time-label-size:10px; min-height:38px; }}
    #topologyTime:focus-visible {{ outline:2px solid var(--focus); outline-offset:3px; border-radius:4px; }}
    #topologyTime::-webkit-slider-runnable-track {{ background:var(--congestion-gradient, var(--line)); height:8px; }}
    #topologyTime::-webkit-slider-thumb {{ margin-top:-3px; }}
    #topologyTime::-moz-range-track {{ background:var(--congestion-gradient, var(--line)); height:8px; }}
    #topologyTime::-moz-range-progress {{ background:transparent; }}
    .side {{
      background: var(--panel);
      border-left: 1px solid var(--line);
      padding:12px;
      overflow:auto;
      width:auto;
      height:100dvh;
      max-height:100dvh;
      display:flex;
      flex-direction:column;
      position:sticky;
      top:0;
      box-shadow: -4px 0 16px rgb(15 23 42 / 7%);
    }}
    .side > * {{ flex-shrink:0; }}
    .side-header {{
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      margin-bottom: 12px;
    }}
    .side-label {{ font-size: 12px; color: var(--muted); font-weight: 700; letter-spacing: .08em; }}
    .search {{
      width: 100%; height: 42px; border: 1px solid var(--input-line); border-radius: 10px;
      padding: 0 12px; color: var(--ink); background: var(--soft); outline: none;
    }}
    .search:focus {{ border-color:var(--focus); outline:2px solid var(--focus); outline-offset:1px; }}
    .section-controls {{ display:flex; align-items:center; gap:8px; }}
    #sectionSearch {{ margin-bottom:10px; }}
    .sort-select {{ border: 0; color: var(--focus); background: transparent; font-size: 12px; }}
    .section-list {{
      display:grid; align-content:start; flex:1; min-height:100px; max-height:none;
      overflow:auto; border-top:1px solid var(--line);
    }}
    .section-item {{
      width:100%; text-align:left; border:0; border-bottom:1px solid var(--line);
      background:var(--panel); padding:10px 9px; cursor:pointer; color:var(--ink);
      font-variant-numeric:tabular-nums;
    }}
    .section-item:hover {{ background:var(--soft); }}
    .section-item:focus-visible {{ outline-offset:-2px; }}
    .section-item.active {{
      background:var(--selected);
      box-shadow:inset 3px 0 0 var(--focus);
    }}
    .item-top {{ display: flex; justify-content: space-between; gap: 10px; font-size: 13px; font-weight: 750; }}
    .item-gap {{ color: var(--accent); white-space: nowrap; }}
    .detail-divider {{ border: 0; border-top: 1px solid var(--line); margin: 18px 0; }}
    .panel-title {{
      font-size: 19px;
      font-weight: 700;
      margin: 0 0 6px;
    }}
    .chart-wrap {{
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 10px;
      margin-top: 12px;
    }}
    .chart-title {{
      font-size: 13px;
      font-weight: 700;
      color: var(--ink);
      margin: 0 0 6px;
    }}
    #priceChart {{
      width: 100%;
      height:auto;
      min-height:0;
      max-height:none;
      aspect-ratio:360 / 280;
      touch-action:pan-y;
    }}
    .price-crosshair-hit {{ cursor: crosshair; }}
    .source:empty {{ display:none; }}
    .source {{
      margin-top: 16px;
      font-size: 12px;
      color: var(--muted);
      line-height: 1.55;
      overflow-wrap: anywhere;
    }}
    .pill {{
      display: inline-block;
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--hover);
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
      margin-left: 6px;
    }}
    #focusMode {{ display:inline-flex; align-items:center; justify-content:center; width:34px; padding:6px; }}
    #focusMode .fullscreen-icon {{ display:block; width:20px; height:20px; min-height:0; background:transparent; border:0; border-radius:0; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; }}
    #focusMode .collapse-corners, #focusMode[aria-pressed="true"] .expand-corners {{ display:none; }}
    #focusMode[aria-pressed="true"] .collapse-corners {{ display:block; }}
    .focus-mode .app {{ grid-template-columns: 1fr; }}
    .focus-mode .side {{ display:none; }}
    .pulse {{ animation:pulse 1.5s ease-in-out infinite; }}
    @keyframes pulse {{ 50% {{ filter:drop-shadow(0 0 3px var(--accent)); }} }}
    @media (prefers-reduced-motion: reduce) {{ *,*::before,*::after {{ animation:none!important; transition:none!important; }} }}
    .empty-list {{ padding: 22px 8px; color: var(--muted); font-size: 13px; text-align: center; }}
    .map-legend {{ align-self:start; margin:4px 8px; padding:2px 8px; border:1px solid var(--line); background:var(--panel); }}
    .map-legend summary {{ cursor:pointer; font-weight:600; }}
    .map-legend ul {{ margin:4px 0; padding-inline-start:1.2rem; }}
    .map-feedback {{ margin:0 8px; color:var(--muted); }}
    .map-feedback:empty {{ display:none; }}
    .uncomputed-disclosure {{
      margin: 4px 12px 0;
      padding: 6px 10px;
      border: 1px solid #f5d08a;
      border-radius: 8px;
      background: #fffbeb;
      color: #92400e;
      font-size: 12.5px;
    }}
    .uncomputed-disclosure summary {{ cursor: pointer; font-weight: 600; }}
    .uncomputed-disclosure ul {{ margin: 6px 0 2px; padding-left: 18px; max-height: 120px; overflow: auto; }}
    @media (max-height: 640px) {{
      .map-pane {{ height:auto; min-height:100dvh; }}
      #map {{ min-height: min(360px, 60vh); }}
    }}
    @media (max-width: 920px) {{
      .app {{ grid-template-columns:1fr; align-content:start; }}
      .map-pane {{ padding:0 2px 2px; height:auto; }}
      .side {{ border-left: 0; border-top: 1px solid var(--line); max-height:none; position:static; width:auto; height:auto; display:block; }}
      svg {{ height: 62vh; min-height: 480px; }}
      #map {{ flex:none; height:auto; aspect-ratio:1500 / 1020; min-height:0; max-height:none; }}
      .map-shell {{ flex:none; min-height:0; }}
      .section-list {{ max-height: 280px; }}
    }}
    @media (max-width: 560px) {{
      .map-pane {{ padding:0 2px 2px; }}
      .header-actions {{ display:contents; }}
      .map-toolbar {{ display:flex; gap:6px; }}
      .threshold-control {{ flex-wrap:wrap; }}
      .layer-toggles {{ display:contents; }}
      .zoom-controls {{ flex-wrap:wrap; }}
      .map-toolbar .toggle {{ min-width:0; padding:6px 4px; }}
      .node-search {{ flex-basis:100%; width:100%; min-width:0; }}
      svg {{ height:78vw; min-height:300px; max-height:390px; }}
    }}
  </style>
  <style>{curve_css}</style>
  <style>{maintenance_css}</style>
</head>
<body data-theme="light">
  <div class="app">
    <main class="map-pane">
      <div class="map-shell">
        <header class="analysis-header">
          <h1>{artifact_title}</h1>
          <nav class="analysis-views" aria-label="分析视图">
            <div class="analysis-switch" data-view="topology" role="group" aria-label="分析视图切换">
              <button type="button" class="view-button" id="showTopology" aria-pressed="true">潮流分析</button>
              <button type="button" class="view-button" id="showRegionCurves" aria-pressed="false">区域电价分析</button>
            </div>
          </nav>
        </header>

        <div class="map-toolbar">
        <div class="threshold-control" role="group" aria-label="价差阈值">
          <label class="threshold-label" for="gapThreshold" title="相邻节点电价一涨一跌、且两端价差严格大于该值的时点全天累计满 4 个才记为断面">价差阈值</label>
          <input class="threshold-input" id="gapThreshold" type="number" min="0" step="5" inputmode="decimal" value="{threshold_text}" aria-describedby="gapThresholdHint">
          <span class="threshold-unit" id="gapThresholdHint">元/MWh</span>
          <button class="threshold-reset" id="gapThresholdReset" type="button" title="恢复生成时的默认阈值">重置</button>
          <span class="threshold-count" id="thresholdCount" role="status" aria-live="polite">0 条断面</span>
        </div>
        <div class="zoom-controls" aria-label="地图操作">
          <button class="toggle" id="toggleFlow" type="button" aria-pressed="true">潮流查看</button>
          <button id="zoomIn" type="button" title="放大" aria-label="放大地图">+</button>
          <button id="zoomOut" type="button" title="缩小" aria-label="缩小地图">−</button>
          <button id="zoomReset" type="button" title="重置" aria-label="重置地图视野">⌂</button>
          <button class="icon-button" id="focusMode" type="button" aria-pressed="false" aria-label="全屏地图" title="全屏地图"><svg class="fullscreen-icon" viewBox="0 0 24 24" aria-hidden="true"><path class="expand-corners" d="M8 3H3V8 M16 3H21V8 M3 16V21H8 M21 16V21H16"/><path class="collapse-corners" d="M3 8H8V3 M21 8H16V3 M8 21V16H3 M16 21V16H21"/></svg></button>
        </div>
        <input class="node-search" id="nodeSearch" type="search" placeholder="搜索节点，回车或移开焦点定位" aria-label="搜索节点">
        </div>
        {uncomputed_disclosure}
        <p class="map-feedback" id="nodeSearchStatus" role="status"></p>
        <span id="mapKeyHelp" class="map-key-help">方向键平移，加号和减号缩放，Home 键重置视野。</span>
        <svg id="map" viewBox="0 0 {SVG_W} {SVG_H}" role="group" tabindex="0" aria-label="{map_label}" aria-describedby="mapKeyHelp">
          <g id="mapBackground">{substrate if diagram_mode else ''}</g>
          <g id="mapViewport">
            {'' if diagram_mode else substrate}
            <g id="regions"></g>
            <g id="edges"></g>
            <g id="flowArrows"></g>
            <g id="labelLeaders"></g>
            <g id="nodes"></g>
            <g id="nodeLabels"></g>
          </g>
        </svg>

        <details class="map-legend"><summary>图例</summary><ul>
          <li>圆点表示节点，连线表示拓扑连接</li>
          <li>红色高亮表示当前时点触发的断面</li>
          <li>时间轴颜色越深，触发断面的合计价差越高</li>
        </ul></details>
        <section class="topology-timeline" aria-label="24小时潮流方向时间轴">
          <div class="topology-time-controls">
            <div class="topology-time-track time-slider-track"><input id="topologyTime" type="range" min="0" max="95" step="1" value="0" aria-label="潮流时点，每格15分钟" class="time-slider">
              <output class="time-slider-readout" id="topologyTimeLabel" for="topologyTime">00:00</output>
              <div class="topology-time-ticks time-slider-ticks" aria-hidden="true"><span data-index="0">00:00</span><span data-index="24">06:00</span><span data-index="48">12:00</span><span data-index="72">18:00</span><span data-index="95">23:45</span></div></div>
          </div>
        </section>
      </div>
    </main>
    <aside class="side" id="sideContent">
      <section id="selectionDetails" hidden aria-label="所选节点或线路电价">
      <p class="panel-title" id="detailTitle"></p>
      <p id="detailTimePrice" class="source"></p>
      <div class="chart-wrap">
        <svg id="priceChart" viewBox="0 0 360 280" role="img" aria-label="两端节点24小时电价曲线"></svg>
      </div>
      <div class="source" id="sourceText"></div>
      <hr class="detail-divider">
      </section>
      <div class="side-header"><span class="side-label">断面导航</span><div class="section-controls"><span class="pill" id="visibleCount">0 条</span>
        <select class="sort-select" id="sectionSort" aria-label="断面排序">
          <option value="severity">按严重度</option>
          <option value="gap">按最大价差</option>
          <option value="duration">按累计时点</option>
        </select></div></div>
      <input class="search" id="sectionSearch" type="search" placeholder="搜索节点、片区或方向" aria-label="搜索断面">
      <div class="section-list" id="sectionList"></div>
    </aside>
  </div>
  <div id="nodePriceTooltip" class="curve-tooltip" role="tooltip" hidden>
    <b id="nodePriceValue"></b>
    <div id="mapPriceMaintenance" hidden></div>
  </div>
  <script>
    const DATA = {json_data};
  </script>
  <script>
    const sourceCanvasWidth = Number(DATA.metadata.layout_canvas_width || 1340);
    const sourceCanvasHeight = Number(DATA.metadata.layout_canvas_height || 900);
    if (sourceCanvasWidth !== {SVG_W} || sourceCanvasHeight !== {SVG_H}) {{
      const oldCenterX = sourceCanvasWidth / 2;
      const oldCenterY = sourceCanvasHeight / 2;
      const targetCenterX = {SVG_W} / 2;
      const targetCenterY = {SVG_H} / 2;
      const sourceDiagramScale = Number(DATA.metadata.diagram_scale || 0);
      const targetDiagramScale = DATA.metadata.coordinate_mode === 'wiring-diagram'
        ? Math.min(
            ({SVG_W} - {DIAGRAM_PADDING_X * 2}) / Number(DATA.metadata.diagram_width || {SVG_W}),
            ({SVG_H} - {DIAGRAM_PADDING_Y * 2}) / Number(DATA.metadata.diagram_height || {SVG_H})
          )
        : 0;
      const layoutScale = sourceDiagramScale > 0 && targetDiagramScale > 0
        ? targetDiagramScale / sourceDiagramScale
        : Math.min({SVG_W} / sourceCanvasWidth, {SVG_H} / sourceCanvasHeight);
      const transformPoint = (x, y) => ({{
        x: targetCenterX + (Number(x) - oldCenterX) * layoutScale,
        y: targetCenterY + (Number(y) - oldCenterY) * layoutScale
      }});
      DATA.nodes.forEach(node => Object.assign(node, transformPoint(node.x, node.y)));
      DATA.edges.forEach(edge => {{
        const start = transformPoint(edge.x1, edge.y1);
        const end = transformPoint(edge.x2, edge.y2);
        edge.x1 = start.x;
        edge.y1 = start.y;
        edge.x2 = end.x;
        edge.y2 = end.y;
      }});
      DATA.metadata.layout_canvas_width = {SVG_W};
      DATA.metadata.layout_canvas_height = {SVG_H};
    }}
    const timeAxisWidths = new WeakMap(), observedTimeAxes = new WeakSet();
    const timeAxisResizeObserver = new ResizeObserver(entries => {{
      entries.forEach(entry => {{
        timeAxisWidths.set(entry.target, entry.contentRect.width);
        syncTimeAxisLabels(entry.target, entry.target.parentElement.querySelector('output'), Number(entry.target.value));
      }});
    }});
    function syncTimeAxisLabels(slider, output, index) {{
      if (!observedTimeAxes.has(slider)) {{
        observedTimeAxes.add(slider);timeAxisWidths.set(slider, slider.clientWidth);timeAxisResizeObserver.observe(slider);
      }}
      const maximum = Math.max(1, Number(slider.max));
      const ticks = [...slider.parentElement.querySelectorAll('.time-slider-ticks span')];
      const exact = ticks.some(tick => Number(tick.dataset.index) === index);
      output.hidden = exact;
      const width = Math.max(1, (timeAxisWidths.get(slider) || 1) - 18);
      ticks.forEach(tick => {{
        const at = Number(tick.dataset.index);
        if (tick.dataset.positionMax !== String(maximum)) {{
          tick.style.setProperty('--tick-progress', String(at / maximum));tick.dataset.positionMax = String(maximum);
        }}
        tick.style.visibility = !exact && Math.abs(at-index) / maximum * width < 34 ? 'hidden' : '';
      }});
    }}
    const nodeByName = new Map(DATA.nodes.map(d => [d.name, d]));
    const regionData = DATA.regions || [];
    let sectionEdges = DATA.edges.filter(d => d.is_section);
    const mapSvg = document.getElementById('map');
    const mapViewport = document.getElementById('mapViewport');
    const edgeLines = new Map();
    const edgeHitLines = new Map();
    const sectionEdgeLines = new Map();
    const flowArrowItems = new Map();
    const nodeGroups = new Map();
    const nodeCircles = new Map();
    const nodeLabelItems = [];
    const edgesByNode = new Map(DATA.nodes.map(node => [node.name, []]));
    DATA.edges.forEach(edge => {{
      edgesByNode.get(edge.a)?.push(edge);
      edgesByNode.get(edge.b)?.push(edge);
    }});
    let selectedEdgeName = '';
    let selectedNodeName = '';
    let visibleSectionNames = new Set(sectionEdges.map(edge => edge.edge));
    let view = {{ scale: 1, x: 0, y: 0 }};
    let autoFitMap = true;
    const mapCanvas = {{width:{SVG_W}, height:{SVG_H}}};
    let drag = null;
    let trackpadUntil = 0;
    let gestureBaseScale = null;
    let flowVisible = true;
    let topologyTimeSlot = 0, lastTopologyDisplay = -1;
    let nodePriceHover = null;
    const topologyTimes = Array.from({{length:96}}, (_, i) => `${{String(Math.floor(i / 4)).padStart(2,'0')}}:${{String(i % 4 * 15).padStart(2,'0')}}`);
    const topologyTimeIndices = topologyTimes.map(time => DATA.time_headers.indexOf(time));
    // Sum price gaps of all sections actually triggered at each time, independent of the list filter.
    const timelineCongestion = topologyTimeIndices.map(() => null);
    let timelineMax = 0;
    refreshTimelineBand();

    function refreshTimelineBand() {{
      topologyTimeIndices.forEach((index, slot) => {{
        if (index <= 0) {{ timelineCongestion[slot] = null; return; }}
        const hasData = DATA.edges.some(edge => {{
          const a = nodeByName.get(edge.a)?.prices, b = nodeByName.get(edge.b)?.prices;
          return [a?.[index], b?.[index], a?.[index-1], b?.[index-1]].every(Number.isFinite);
        }});
        timelineCongestion[slot] = hasData
          ? DATA.edges.reduce((sum, edge) => sum + (edge.congestion_by_time?.[topologyTimes[slot]] || 0), 0)
          : null;
      }});
      timelineMax = Math.max(0, ...timelineCongestion.filter(Number.isFinite));
      const stops = timelineCongestion.flatMap((value, i) => {{
        const ratio = value === null ? null : (timelineMax ? value / timelineMax : 0);
        const color = ratio === null ? '#cbd5e1' : `hsl(218 62% ${{88 - ratio * 57}}%)`;
        return [`${{color}} ${{i / 96 * 100}}%`, `${{color}} ${{(i+1) / 96 * 100}}%`];
      }});
      document.getElementById('topologyTime').style.setProperty('--congestion-gradient', `linear-gradient(to right, ${{stops.join(',')}})`);
      const strength = timelineCongestion[topologyTimeSlot];
      document.getElementById('topologyTime').title = strength === null
        ? `${{topologyTimes[topologyTimeSlot]}}：数据不足`
        : `${{topologyTimes[topologyTimeSlot]}}：触发断面价差合计 ${{strength.toFixed(2)}} 元/MWh`;
    }}

    function clampView() {{
      const visibleMarginX = mapCanvas.width * .12;
      const visibleMarginY = mapCanvas.height * .12;
      view.x = Math.max(-{SVG_W} * view.scale + visibleMarginX, Math.min(mapCanvas.width - visibleMarginX, view.x));
      view.y = Math.max(-{SVG_H} * view.scale + visibleMarginY, Math.min(mapCanvas.height - visibleMarginY, view.y));
    }}

    function applyView() {{
      clampView();
      mapViewport.setAttribute('transform', `translate(${{view.x}} ${{view.y}}) scale(${{view.scale}})`);
    }}

    function zoomToScale(targetScale, clientX, clientY) {{
      const rect = mapSvg.getBoundingClientRect();
      autoFitMap = false;
      const px = ((clientX ?? (rect.left + rect.width / 2)) - rect.left) / rect.width * mapCanvas.width;
      const py = ((clientY ?? (rect.top + rect.height / 2)) - rect.top) / rect.height * mapCanvas.height;
      const oldScale = view.scale;
      const nextScale = Math.max(.2, Math.min(5.2, targetScale));
      view.x = px - (px - view.x) * (nextScale / oldScale);
      view.y = py - (py - view.y) * (nextScale / oldScale);
      view.scale = nextScale;
      applyView();
    }}

    function zoomBy(factor, clientX, clientY) {{
      zoomToScale(view.scale * factor, clientX, clientY);
    }}

    function panByWheel(deltaX, deltaY) {{
      const rect = mapSvg.getBoundingClientRect();
      autoFitMap = false;
      view.x -= deltaX / rect.width * mapCanvas.width;
      view.y -= deltaY / rect.height * mapCanvas.height;
      applyView();
    }}

    function isLikelyTrackpadWheel(event) {{
      if (event.deltaMode !== 0) return false;
      const now = Date.now();
      const fineMotion = Math.abs(event.deltaX) > .1
        || !Number.isInteger(event.deltaY)
        || Math.abs(event.deltaY) < 50;
      if (fineMotion) trackpadUntil = now + 220;
      return fineMotion || now < trackpadUntil;
    }}

    document.getElementById('zoomIn').addEventListener('click', () => zoomBy(1.28));
    document.getElementById('zoomOut').addEventListener('click', () => zoomBy(1 / 1.28));
    function resetMapView() {{
      autoFitMap = true;
      fitMap();
    }}
    document.getElementById('zoomReset').addEventListener('click', resetMapView);
    mapSvg.addEventListener('keydown', event => {{
      if (event.target !== mapSvg || event.ctrlKey || event.altKey || event.metaKey) return;
      switch (event.key) {{
        case 'ArrowLeft': panByWheel(-48, 0); break;
        case 'ArrowRight': panByWheel(48, 0); break;
        case 'ArrowUp': panByWheel(0, -48); break;
        case 'ArrowDown': panByWheel(0, 48); break;
        case '+': case '=': zoomBy(1.28); break;
        case '-': zoomBy(1 / 1.28); break;
        case 'Home': resetMapView(); break;
        default: return;
      }}
      event.preventDefault();
    }});
    mapSvg.addEventListener('wheel', event => {{
      event.preventDefault();
      if (event.ctrlKey || event.metaKey) {{
        const factor = Math.exp(Math.max(-.24, Math.min(.24, -event.deltaY * .012)));
        zoomBy(factor, event.clientX, event.clientY);
        return;
      }}
      if (isLikelyTrackpadWheel(event)) {{
        const deltaX = event.shiftKey && Math.abs(event.deltaX) < .1 ? event.deltaY : event.deltaX;
        const deltaY = event.shiftKey && Math.abs(event.deltaX) < .1 ? 0 : event.deltaY;
        panByWheel(deltaX, deltaY);
        return;
      }}
      zoomBy(event.deltaY < 0 ? 1.16 : 1 / 1.16, event.clientX, event.clientY);
    }}, {{ passive: false }});
    mapSvg.addEventListener('gesturestart', event => {{
      event.preventDefault();
      gestureBaseScale = view.scale;
    }}, {{ passive: false }});
    mapSvg.addEventListener('gesturechange', event => {{
      event.preventDefault();
      if (gestureBaseScale == null) return;
      zoomToScale(gestureBaseScale * Number(event.scale || 1), event.clientX, event.clientY);
    }}, {{ passive: false }});
    mapSvg.addEventListener('gestureend', event => {{
      event.preventDefault();
      gestureBaseScale = null;
    }}, {{ passive: false }});
    mapSvg.addEventListener('pointerdown', event => {{
      if (event.button !== 0) return;
      if (event.target.closest?.('.node-group, .edge, .edge-hit, .flow-arrow')) return;
      mapSvg.setPointerCapture(event.pointerId);
      drag = {{ id: event.pointerId, x: event.clientX, y: event.clientY, startX: view.x, startY: view.y, moved: false }};
    }});
    mapSvg.addEventListener('pointermove', event => {{
      if (!drag || drag.id !== event.pointerId) return;
      const moveX = event.clientX - drag.x;
      const moveY = event.clientY - drag.y;
      if (!drag.moved && Math.hypot(moveX, moveY) < 4) return;
      if (!drag.moved) {{
        drag.moved = true;
        mapSvg.classList.add('is-panning');
      }}
      const rect = mapSvg.getBoundingClientRect();
      autoFitMap = false;
      view.x = drag.startX + moveX / rect.width * mapCanvas.width;
      view.y = drag.startY + moveY / rect.height * mapCanvas.height;
      applyView();
    }});
    mapSvg.addEventListener('pointerup', event => {{
      if (drag && drag.id === event.pointerId) {{
        const shouldClearSelection = !drag.moved;
        drag = null;
        mapSvg.classList.remove('is-panning');
        if (shouldClearSelection) clearSelection();
      }}
    }});
    mapSvg.addEventListener('pointercancel', () => {{
      drag = null;
      mapSvg.classList.remove('is-panning');
    }});
    mapSvg.addEventListener('lostpointercapture', () => mapSvg.classList.remove('is-panning'));

    function severityColor(s) {{
      if (!s) return '#dbe3eb';
      const stops = [
        [255, 214, 214],
        [251, 119, 112],
        [197, 22, 29],
        [100, 0, 10]
      ];
      const scaled = Math.max(0, Math.min(1, s)) * (stops.length - 1);
      const i = Math.floor(scaled);
      const t = scaled - i;
      const a = stops[i];
      const b = stops[Math.min(i + 1, stops.length - 1)];
      const rgb = a.map((v, idx) => Math.round(v + (b[idx] - v) * t));
      return `rgb(${{rgb[0]}},${{rgb[1]}},${{rgb[2]}})`;
    }}

    const regionsG = document.getElementById('regions');
    const edgesG = document.getElementById('edges');
    DATA.edges.forEach(edge => {{
      const hitLine = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      [hitLine, line].forEach(element => {{
        element.setAttribute('x1', edge.x1);
        element.setAttribute('y1', edge.y1);
        element.setAttribute('x2', edge.x2);
        element.setAttribute('y2', edge.y2);
      }});
      hitLine.setAttribute('class', edge.is_section ? 'edge-hit section-hit' : 'edge-hit');
      hitLine.setAttribute('tabindex', '0');
      hitLine.setAttribute('role', 'button');
      hitLine.setAttribute('aria-label', edge.is_section
        ? `${{edge.edge}}，最大价差 ${{edge.max_abs_diff.toFixed(0)}} 元每兆瓦时`
        : `${{edge.edge}}，500千伏拓扑线路`);
      line.setAttribute('class', edge.is_section ? 'edge section' : 'edge');
      line.dataset.a = edge.a;
      line.dataset.b = edge.b;
      line.setAttribute('stroke', severityColor(edge.severity));
      line.setAttribute('stroke-width', edge.is_section ? String(4.8 + edge.severity * 4.4) : '1.1');
      const activateEdge = event => {{
        event.preventDefault();
        event.stopPropagation();
        selectEdge(edge, line);
      }};
      hitLine.addEventListener('pointerdown', event => {{
        event.preventDefault();
        event.stopPropagation();
      }});
      hitLine.addEventListener('click', activateEdge);
      hitLine.addEventListener('keydown', event => {{
        if (event.key === 'Enter' || event.key === ' ') activateEdge(event);
      }});
      hitLine.addEventListener('pointerenter', () => line.classList.add('hover'));
      hitLine.addEventListener('pointerleave', () => line.classList.remove('hover'));
      hitLine.addEventListener('focus', () => line.classList.add('hover'));
      hitLine.addEventListener('blur', () => line.classList.remove('hover'));
      line.addEventListener('pointerdown', event => event.stopPropagation());
      line.addEventListener('click', activateEdge);
      edgesG.appendChild(hitLine);
      edgesG.appendChild(line);
      edgeLines.set(edge.edge, line);
      edgeHitLines.set(edge.edge, hitLine);
      if (edge.is_section) sectionEdgeLines.set(edge.edge, line);
    }});

    const flowArrowsG = document.getElementById('flowArrows');
    const flowMotionPreference = matchMedia('(prefers-reduced-motion: reduce)');
    const activeFlowItems = [];
    let flowAnimationFrame = 0, flowMotionRunning = false, flowLastFrame = 0, flowClock = 370;
    function renderFlowPackets() {{
      activeFlowItems.forEach(item => {{
        const box = item.bounds;
        if (box[0]*view.scale+view.x > mapCanvas.width || box[2]*view.scale+view.x < 0 ||
            box[1]*view.scale+view.y > mapCanvas.height || box[3]*view.scale+view.y < 0) return;
        const phase = flowClock * item.speed / item.routeLength;
        item.packets.forEach((packet,index) => {{
          const offset = ((phase + index/item.packets.length) % 1) * item.routeLength;
          packet.element.setAttribute('transform', `translate(${{offset.toFixed(2)}} 0)`);
        }});
      }});
    }}
    function advanceFlowFrame(timestamp) {{
      flowAnimationFrame = 0;
      if (!flowMotionRunning) return;
      if (!flowLastFrame) flowLastFrame = timestamp;
      const elapsed = timestamp-flowLastFrame;
      if (elapsed >= 1000/30-1) {{
        flowClock += elapsed;
        flowLastFrame = timestamp;
        renderFlowPackets();
      }}
      flowAnimationFrame = requestAnimationFrame(advanceFlowFrame);
    }}
    function syncFlowMotion() {{
      const running = flowVisible && !document.querySelector('.app').hidden && !document.hidden && !flowMotionPreference.matches;
      if (running === flowMotionRunning) return;
      flowMotionRunning = running;
      if (flowAnimationFrame) cancelAnimationFrame(flowAnimationFrame);
      flowAnimationFrame = 0;flowLastFrame = 0;
      if (running) flowAnimationFrame = requestAnimationFrame(advanceFlowFrame);
      else renderFlowPackets();
    }}
    flowMotionPreference.addEventListener('change', syncFlowMotion);
    document.addEventListener('visibilitychange', syncFlowMotion);
    document.addEventListener('analysisviewchange', syncFlowMotion);

    function flowDirectionLabel(edge) {{
      if (edge.flow_kind === 'bidirectional') return '双向反转';
      return edge.flow_directions?.[0]?.direction || edge.main_direction || '-';
    }}

    function setFlowGeometry(edge, item, direction, time) {{
      if (item.direction === direction && item.time === time && item.group.style.display !== 'none') return;
      if (item.direction !== direction) {{
        const reverse = direction === `${{edge.b}}->${{edge.a}}`;
        const startX = reverse ? edge.x2 : edge.x1, startY = reverse ? edge.y2 : edge.y1;
        const endX = reverse ? edge.x1 : edge.x2, endY = reverse ? edge.y1 : edge.y2;
        const length = Math.max(Math.hypot(endX - startX, endY - startY), 1);
        const inset = Math.min(12, length * .2);
        const dx = (endX - startX) / length, dy = (endY - startY) / length;
        [item.hit, item.line].forEach(element => {{
          element.setAttribute('x1', startX + dx * inset);
          element.setAttribute('y1', startY + dy * inset);
          element.setAttribute('x2', endX - dx * inset);
          element.setAttribute('y2', endY - dy * inset);
        }});
        const routeLength = Math.max(1, length - inset * 2);
        const angle = Math.atan2(dy, dx) * 180 / Math.PI;
        item.route.setAttribute('transform', `translate(${{startX + dx * inset}} ${{startY + dy * inset}}) rotate(${{angle}})`);
        item.routeLength = routeLength;
        item.direction = direction;
      }}
      item.time = time;
      item.title.textContent = `${{time}}｜${{direction}}`;
      item.group.dataset.direction = direction;
      item.group.dataset.time = time;
      item.group.setAttribute('aria-label', `${{edge.edge}} ${{time}} ${{direction}}`);
      if (item.group.style.display === 'none') item.group.style.display = '';
    }}

    function resetFlowArrow(edge) {{
      updateFlowForTime(edge, topologyTimeIndices[topologyTimeSlot]);
    }}

    function resetAllFlowArrows() {{
      DATA.edges.forEach(resetFlowArrow);
      activeFlowItems.length = 0;
      flowArrowItems.forEach(item => {{ if (item.group.style.display !== 'none' && item.routeLength) activeFlowItems.push(item); }});
      if (!flowMotionRunning) renderFlowPackets();
    }}

    function updateFlowForTime(edge, index) {{
      const item = flowArrowItems.get(edge.edge);
      if (!item) return;
      if (edge.is_section && !visibleSectionNames.has(edge.edge)) {{
        if (item.group.style.display !== 'none') item.group.style.display = 'none';
        return;
      }}
      const time = DATA.time_headers[index];
      const direction = edge.flow_by_time?.[time];
      const a = nodeByName.get(edge.a);
      const b = nodeByName.get(edge.b);
      const priceA = a?.prices[index];
      const priceB = b?.prices[index];
      if (!direction || !Number.isFinite(priceA) || !Number.isFinite(priceB)) {{
        if (item.group.style.display !== 'none') item.group.style.display = 'none';
        return;
      }}
      setFlowGeometry(edge, item, direction, time);
    }}

    DATA.edges.filter(edge => edge.flow_kind !== 'none').forEach(edge => {{
      const group = document.createElementNS('http://www.w3.org/2000/svg', 'g');
      group.dataset.edge = edge.edge;
      group.setAttribute('class', edge.is_section ? 'flow-arrow section-flow' : 'flow-arrow non-section-flow');
      group.setAttribute('tabindex', '0');
      group.setAttribute('role', 'button');
      group.setAttribute('aria-label', `${{edge.edge}}潮流方向`);
      const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
      const hit = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      hit.setAttribute('class', 'flow-arrow-hit');
      const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      line.setAttribute('class', 'flow-arrow-line');
      const route = document.createElementNS('http://www.w3.org/2000/svg', 'g');
      route.setAttribute('class', 'flow-route');
      const count = Math.max(1, Math.min(2, Math.ceil(Math.hypot(edge.x2-edge.x1, edge.y2-edge.y1) / 180)));
      const packets = Array.from({{length:count}}, () => {{
        const packet = document.createElementNS('http://www.w3.org/2000/svg', 'g');
        packet.setAttribute('class', 'flow-packet');
        const tail = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        tail.setAttribute('d', 'M -18 -5 L -12 0 L -18 5');tail.setAttribute('class', 'flow-tail');
        const head = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        head.setAttribute('d', 'M -7 -5 L 0 0 L -7 5');head.setAttribute('class', 'flow-head');
        packet.append(tail,head);route.append(packet);
        return {{element:packet}};
      }});
      group.append(title, hit, line, route);
      const activate = event => {{
        event.preventDefault();
        event.stopPropagation();
        const edgeLine = edgeLines.get(edge.edge);
        if (edgeLine) selectEdge(edge, edgeLine);
      }};
      group.addEventListener('pointerdown', event => {{
        event.preventDefault();
        event.stopPropagation();
      }});
      group.addEventListener('click', activate);
      group.addEventListener('keydown', event => {{
        if (event.key === 'Enter' || event.key === ' ') activate(event);
      }});
      flowArrowsG.appendChild(group);
      flowArrowItems.set(edge.edge, {{ group, title, hit, line, route, packets, speed:.052 * (edge.is_section ? .4 : .8), bounds:[Math.min(edge.x1,edge.x2),Math.min(edge.y1,edge.y2),Math.max(edge.x1,edge.x2),Math.max(edge.y1,edge.y2)] }});
      resetFlowArrow(edge);
    }});

    function hideNodePriceTooltip() {{
      document.getElementById('nodePriceTooltip').hidden = true;
      nodePriceHover?.element.removeAttribute('aria-describedby');
      nodePriceHover = null;
    }}
    function showNodePriceTooltip(node, element, clientX, clientY, edge = null) {{
      const tooltip = document.getElementById('nodePriceTooltip');
      if (nodePriceHover?.element !== element) nodePriceHover?.element.removeAttribute('aria-describedby');
      const cached = nodePriceHover?.node === node && nodePriceHover.edge === edge && nodePriceHover.element === element && nodePriceHover.slot === topologyTimeSlot && !tooltip.hidden;
      let box = cached ? nodePriceHover.box : null;
      if (!cached) {{
        element.setAttribute('aria-describedby', 'nodePriceTooltip');
        const priceAt = n => n?.prices[topologyTimeIndices[topologyTimeSlot]];
        const price = priceAt(node);
        document.getElementById('nodePriceValue').textContent = edge
          ? [topologyTimes[topologyTimeSlot], ...[edge.a, edge.b].map(name => {{
              const value = priceAt(nodeByName.get(name));
              return `${{name}}：${{Number.isFinite(value) ? value.toFixed(4) + ' 元/MWh' : '暂无数据'}}`;
            }})].join('\\n')
          : Number.isFinite(price) ? price.toFixed(4) : '暂无数据';
        const records = edge ? (edge.maintenance || [])
          : (edgesByNode.get(node.name) || []).flatMap(item => item.maintenance || []);
        const maintenance = document.getElementById('mapPriceMaintenance');
        maintenance.textContent = [...new Set(records.map(record => `${{record.elementName}}\\n开始：${{record.startDate}}`))].join('\\n');
        maintenance.hidden = !records.length;
        tooltip.hidden = false;
        box = tooltip.getBoundingClientRect();
      }}
      nodePriceHover = {{node, edge, element, clientX, clientY, box, slot:topologyTimeSlot}};
      const left = clientX + 16 + box.width < innerWidth - 12 ? clientX + 16 : clientX - box.width - 16;
      tooltip.style.left = `${{Math.max(12, Math.min(innerWidth - box.width - 12, left))}}px`;
      tooltip.style.top = `${{Math.max(12, Math.min(innerHeight - box.height - 12, clientY + 14))}}px`;
    }}
    function bindNodePriceTooltip(element, node, edge = null) {{
      const show = event => showNodePriceTooltip(node, element, event.clientX, event.clientY, edge);
      element.addEventListener('pointerenter', show);
      element.addEventListener('pointermove', show);
      element.addEventListener('pointerleave', event => {{
        if (event.pointerType !== 'touch') hideNodePriceTooltip();
      }});
      element.addEventListener('pointerup', event => {{
        if (event.pointerType === 'touch') show(event);
      }});
      element.addEventListener('focus', () => requestAnimationFrame(() => {{
        if (document.activeElement !== element) return;
        const box = element.getBoundingClientRect();
        showNodePriceTooltip(node, element, box.x + box.width / 2, box.y + box.height / 2, edge);
      }}));
      element.addEventListener('blur', hideNodePriceTooltip);
    }}
    window.addEventListener('scroll', hideNodePriceTooltip, true);
    document.addEventListener('pointerdown', event => {{
      if (nodePriceHover && !nodePriceHover.element.contains(event.target)) hideNodePriceTooltip();
    }});
    window.addEventListener('resize', hideNodePriceTooltip);
    document.getElementById('showRegionCurves').addEventListener('click', hideNodePriceTooltip);
    document.addEventListener('keydown', event => {{ if (event.key === 'Escape') hideNodePriceTooltip(); }});
    const nodesG = document.getElementById('nodes');
    const labelLeadersG = document.getElementById('labelLeaders');
    const nodeLabelsG = document.getElementById('nodeLabels');
    DATA.nodes.forEach(node => {{
      const group = document.createElementNS('http://www.w3.org/2000/svg', 'g');
      group.setAttribute('class', 'node-group');
      group.setAttribute('tabindex', '0');
      group.setAttribute('role', 'button');
      group.setAttribute('aria-label', `${{node.name}}节点，点击查看电价数据`);
      group.dataset.nodeName = node.name;
      const hit = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      hit.setAttribute('cx', node.x);
      hit.setAttribute('cy', node.y);
      hit.setAttribute('r', '12');
      hit.setAttribute('class', 'node-hit');
      group.appendChild(hit);
      const circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
      circle.setAttribute('cx', node.x);
      circle.setAttribute('cy', node.y);
      circle.setAttribute('r', node.blocked ? 7.2 : (node.prices.length ? 3.4 : 2.8));
      circle.setAttribute('class', node.blocked ? 'node blocked' : (node.prices.length ? 'node' : 'node missing'));
      const region = regionData.find(item => item.name === node.region);
      circle.setAttribute('stroke', node.blocked ? '#a40012' : (region?.color || '#9aabbc'));
      group.appendChild(circle);

      const label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
      label.setAttribute('class', node.blocked ? 'label blocked-label' : 'label');
      label.dataset.nodeName = node.name;
      label.textContent = node.name;
      label.addEventListener('pointerdown', event => event.stopPropagation());
      label.addEventListener('click', event => {{
        event.stopPropagation();
        selectNode(node, group);
      }});
      const leader = document.createElementNS('http://www.w3.org/2000/svg', 'line');
      leader.setAttribute('class', 'label-leader is-idle');
      leader.setAttribute('x1', node.x);
      leader.setAttribute('y1', node.y);
      group.addEventListener('pointerdown', event => event.stopPropagation());
      group.addEventListener('click', event => {{ event.stopPropagation(); selectNode(node, group); }});
      group.addEventListener('keydown', event => {{
        if (event.key === 'Enter' || event.key === ' ') {{ event.preventDefault(); selectNode(node, group); }}
      }});
      nodesG.appendChild(group);
      labelLeadersG.appendChild(leader);
      nodeLabelsG.appendChild(label);
      nodeLabelItems.push({{ node, label, leader }});
      nodeGroups.set(node.name, group);
      nodeCircles.set(node.name, circle);
      bindNodePriceTooltip(group, node);
      bindNodePriceTooltip(label, node);
    }});

    function boxesOverlap(a, b, padding = 4) {{
      return a.x < b.x + b.width + padding
        && a.x + a.width + padding > b.x
        && a.y < b.y + b.height + padding
        && a.y + a.height + padding > b.y;
    }}

    function boxHitsNode(box, node, padding = 3) {{
      const nearestX = Math.max(box.x - padding, Math.min(node.x, box.x + box.width + padding));
      const nearestY = Math.max(box.y - padding, Math.min(node.y, box.y + box.height + padding));
      const radius = node.blocked ? 7.2 : 4.2;
      return Math.hypot(node.x - nearestX, node.y - nearestY) < radius;
    }}

    function segmentsIntersect(a, b, c, d) {{
      const cross = (p, q, r) => (q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x);
      const abC = cross(a, b, c);
      const abD = cross(a, b, d);
      const cdA = cross(c, d, a);
      const cdB = cross(c, d, b);
      return ((abC <= 0 && abD >= 0) || (abC >= 0 && abD <= 0))
        && ((cdA <= 0 && cdB >= 0) || (cdA >= 0 && cdB <= 0));
    }}

    function boxHitsEdge(box, edge, padding = 5) {{
      const left = box.x - padding;
      const right = box.x + box.width + padding;
      const top = box.y - padding;
      const bottom = box.y + box.height + padding;
      const start = {{ x: edge.x1, y: edge.y1 }};
      const end = {{ x: edge.x2, y: edge.y2 }};
      const inside = point => point.x >= left && point.x <= right && point.y >= top && point.y <= bottom;
      if (inside(start) || inside(end)) return true;
      const topLeft = {{ x: left, y: top }};
      const topRight = {{ x: right, y: top }};
      const bottomRight = {{ x: right, y: bottom }};
      const bottomLeft = {{ x: left, y: bottom }};
      return segmentsIntersect(start, end, topLeft, topRight)
        || segmentsIntersect(start, end, topRight, bottomRight)
        || segmentsIntersect(start, end, bottomRight, bottomLeft)
        || segmentsIntersect(start, end, bottomLeft, topLeft);
    }}

    function labelDirections(node) {{
      let awayX = 0;
      let awayY = 0;
      DATA.nodes.forEach(other => {{
        if (other.name === node.name) return;
        const dx = node.x - other.x;
        const dy = node.y - other.y;
        const distanceSquared = dx * dx + dy * dy;
        if (distanceSquared > 0 && distanceSquared < 120 * 120) {{
          awayX += dx / distanceSquared;
          awayY += dy / distanceSquared;
        }}
      }});
      const directions = [
        {{ x: 1, y: -1 }}, {{ x: -1, y: -1 }}, {{ x: 1, y: 1 }}, {{ x: -1, y: 1 }},
        {{ x: 0, y: -1 }}, {{ x: 1, y: 0 }}, {{ x: -1, y: 0 }}, {{ x: 0, y: 1 }}
      ];
      if (Math.abs(awayX) + Math.abs(awayY) < .0001) return directions;
      return directions.sort((a, b) => (b.x * awayX + b.y * awayY) - (a.x * awayX + a.y * awayY));
    }}

    function positionLabel(item, direction, distance) {{
      const {{ node, label }} = item;
      const fontSize = node.blocked ? 13 : 10;
      const diagonal = direction.x !== 0 && direction.y !== 0 ? .76 : 1;
      const dx = direction.x * distance * diagonal;
      const dy = direction.y * distance * diagonal;
      label.setAttribute('text-anchor', direction.x < 0 ? 'end' : (direction.x > 0 ? 'start' : 'middle'));
      label.setAttribute('x', node.x + dx);
      label.setAttribute('y', node.y + dy + (direction.y > 0 ? fontSize * .82 : (direction.y === 0 ? fontSize * .34 : 0)));
      return label.getBBox();
    }}

    function layoutNodeLabels() {{
      const placedBoxes = [];
      const orderedItems = [...nodeLabelItems].sort((a, b) => {{
        const blockedPriority = Number(b.node.blocked) - Number(a.node.blocked);
        if (blockedPriority) return blockedPriority;
        return (edgesByNode.get(b.node.name)?.length || 0) - (edgesByNode.get(a.node.name)?.length || 0);
      }});
      orderedItems.forEach(item => {{
        const directions = labelDirections(item.node);
        const distances = item.node.blocked ? [12, 16, 20, 24, 28, 32, 36, 40] : [8, 12, 16, 20, 24, 28, 32, 36];
        let chosen = null;
        let bestFallback = null;
        distances.some(distance => {{
          let bestAtDistance = null;
          directions.forEach((direction, directionIndex) => {{
            const box = positionLabel(item, direction, distance);
            const inBounds = box.x >= 28 && box.y >= 28
              && box.x + box.width <= {SVG_W - 28}
              && box.y + box.height <= {SVG_H - 28};
            const labelOverlap = placedBoxes.reduce((count, placed) => count + Number(boxesOverlap(box, placed)), 0);
            const nodeOverlap = DATA.nodes.reduce((count, node) => count + Number(node.name !== item.node.name && boxHitsNode(box, node)), 0);
            const edgeOverlap = DATA.edges.reduce((count, edge) => count + Number(boxHitsEdge(box, edge)), 0);
            const score = labelOverlap * 100000 + nodeOverlap * 10000 + (inBounds ? 0 : 1000000)
              + distance * 20 + edgeOverlap * 12 + directionIndex;
            const candidate = {{ direction, distance, box, score, edgeOverlap }};
            if (!bestFallback || score < bestFallback.score) bestFallback = candidate;
            if (inBounds && labelOverlap === 0 && nodeOverlap === 0
                && (!bestAtDistance || edgeOverlap < bestAtDistance.edgeOverlap)) {{
              bestAtDistance = candidate;
            }}
          }});
          if (bestAtDistance) {{
            chosen = bestAtDistance;
            return true;
          }}
          return false;
        }});
        chosen = chosen || bestFallback;
        const finalBox = positionLabel(item, chosen.direction, chosen.distance);
        placedBoxes.push(finalBox);
        item.label.dataset.distance = String(chosen.distance);
        item.label.dataset.edgeOverlaps = String(chosen.edgeOverlap || 0);
        const moved = chosen.distance >= 20 && chosen.distance <= 28;
        item.leader.classList.toggle('is-idle', !moved);
        if (moved) {{
          const targetX = Math.max(finalBox.x, Math.min(item.node.x, finalBox.x + finalBox.width));
          const targetY = Math.max(finalBox.y, Math.min(item.node.y, finalBox.y + finalBox.height));
          const dx = targetX - item.node.x;
          const dy = targetY - item.node.y;
          const length = Math.max(Math.hypot(dx, dy), 1);
          const nodeRadius = item.node.blocked ? 8.5 : 5.5;
          item.leader.setAttribute('x1', item.node.x + dx / length * nodeRadius);
          item.leader.setAttribute('y1', item.node.y + dy / length * nodeRadius);
          item.leader.setAttribute('x2', targetX);
          item.leader.setAttribute('y2', targetY);
        }}
      }});
    }}

    function resizeMapCanvas() {{
      const rect = mapSvg.getBoundingClientRect();
      if (!rect.width || !rect.height) return false;
      const oldWidth = mapCanvas.width, oldHeight = mapCanvas.height;
      mapCanvas.height = {SVG_H};
      mapCanvas.width = rect.width / rect.height * mapCanvas.height;
      mapSvg.setAttribute('viewBox', `0 0 ${{mapCanvas.width}} ${{mapCanvas.height}}`);
      document.querySelectorAll('#mapBackground rect').forEach(rectangle => {{
        rectangle.setAttribute('x', '0'); rectangle.setAttribute('y', '0');
        rectangle.setAttribute('width', mapCanvas.width); rectangle.setAttribute('height', mapCanvas.height);
        rectangle.setAttribute('rx', '0');
      }});
      if (!autoFitMap) {{
        view.x += (mapCanvas.width - oldWidth) / 2;
        view.y += (mapCanvas.height - oldHeight) / 2;
      }}
      return true;
    }}
    function fitMap() {{
      if (!resizeMapCanvas() || !DATA.nodes.length) return;
      const boxes = nodeLabelItems.map(item => item.label.getBBox()).filter(box => box.width && box.height);
      const province = mapViewport.querySelector('.province');
      if (province) boxes.push(province.getBBox());
      const left = Math.min(...DATA.nodes.map(n => n.x - 12), ...boxes.map(b => b.x));
      const right = Math.max(...DATA.nodes.map(n => n.x + 12), ...boxes.map(b => b.x + b.width));
      const top = Math.min(...DATA.nodes.map(n => n.y - 12), ...boxes.map(b => b.y));
      const bottom = Math.max(...DATA.nodes.map(n => n.y + 12), ...boxes.map(b => b.y + b.height));
      const padding = 12;
      const scale = Math.min(mapCanvas.width / Math.max(1, right - left + padding * 2), mapCanvas.height / Math.max(1, bottom - top + padding * 2));
      view = {{scale, x:mapCanvas.width / 2 - (left + right) / 2 * scale, y:mapCanvas.height / 2 - (top + bottom) / 2 * scale}};
      applyView();
    }}
    let mapResizeFrame;
    const mapResizeObserver = new ResizeObserver(() => {{
      cancelAnimationFrame(mapResizeFrame);
      mapResizeFrame = requestAnimationFrame(() => {{
        if (autoFitMap) fitMap();
        else if (resizeMapCanvas()) applyView();
      }});
    }});
    mapResizeObserver.observe(mapSvg);
    layoutNodeLabels();
    fitMap();
    if (document.fonts?.ready) document.fonts.ready.then(() => {{ layoutNodeLabels(); if (autoFitMap) fitMap(); }});

    let detailsAnimation = null;
    function showSelectionDetails() {{
      const details = document.getElementById('selectionDetails');
      if (!details.hidden) return;
      details.hidden = false;
      detailsAnimation?.cancel();
      if (!flowMotionPreference.matches) {{
        detailsAnimation = details.animate([
          {{opacity:0, transform:'translateY(6px)'}},
          {{opacity:1, transform:'translateY(0)'}}
        ], {{duration:180, easing:'ease-out'}});
      }}
    }}

    function clearSelection() {{
      resetAllFlowArrows();
      document.querySelectorAll('.flow-arrow').forEach(element => element.classList.remove('context-dimmed'));
      document.querySelectorAll('.edge').forEach(element =>
        element.classList.remove('active', 'connected', 'context-dimmed')
      );
      document.querySelectorAll('.node-group').forEach(element =>
        element.classList.remove('active', 'neighbor', 'context-dimmed')
      );
      document.querySelectorAll('.section-item').forEach(item => {{
        item.classList.remove('active');
        item.setAttribute('aria-pressed', 'false');
      }});
      selectedEdgeName = '';
      selectedNodeName = '';
      detailsAnimation?.cancel();
      detailsAnimation = null;
      document.getElementById('selectionDetails').hidden = true;
      document.getElementById('detailTitle').textContent = '';
      document.getElementById('priceChart').replaceChildren();
      document.getElementById('sourceText').textContent = '';
    }}

    function refreshDetailTimePrice() {{
      const edge = selectedEdgeName ? DATA.edges.find(item => item.edge === selectedEdgeName) : null;
      const names = edge ? [edge.a, edge.b] : (selectedNodeName ? [selectedNodeName] : []);
      const index = topologyTimeIndices[topologyTimeSlot];
      const detail = names.map(name => {{
        const value = nodeByName.get(name)?.prices?.[index];
        return `${{name}} ${{Number.isFinite(value) ? value.toFixed(2) : '缺数'}}`;
      }});
      document.getElementById('detailTimePrice').textContent = detail.length
        ? `${{topologyTimes[topologyTimeSlot]}}  ${{detail.join(' / ')}}（元/MWh）` : '';
    }}

    function selectEdge(edge, line) {{
      showSelectionDetails();
      resetAllFlowArrows();
      document.querySelectorAll('.flow-arrow').forEach(element => element.classList.remove('context-dimmed'));
      document.querySelectorAll('.edge.active').forEach(el => el.classList.remove('active'));
      document.querySelectorAll('.edge').forEach(el => el.classList.remove('connected', 'context-dimmed'));
      document.querySelectorAll('.node-group').forEach(el => el.classList.remove('active', 'neighbor', 'context-dimmed'));
      line.classList.add('active');
      nodeGroups.get(edge.a)?.classList.add('active');
      nodeGroups.get(edge.b)?.classList.add('active');
      selectedEdgeName = edge.edge;
      selectedNodeName = '';
      document.querySelectorAll('.section-item').forEach(item => {{
        const active = item.dataset.edge === edge.edge;
        item.classList.toggle('active', active);
        item.setAttribute('aria-pressed', String(active));
      }});
      const a = nodeByName.get(edge.a);
      const b = nodeByName.get(edge.b);
      document.getElementById('detailTitle').innerHTML = `<span style="color:#1261d1">${{escapeHtml(edge.a)}}</span>-<span style="color:#e02020">${{escapeHtml(edge.b)}}</span> <span class="pill">${{escapeHtml(edge.city_label || '未分类')}}</span>`;
      drawChart(a, b, edge);
      refreshDetailTimePrice();
    }}

    function selectNode(node, group) {{
      showSelectionDetails();
      resetAllFlowArrows();
      document.querySelectorAll('.edge.active').forEach(el => el.classList.remove('active'));
      document.querySelectorAll('.node-group').forEach(el => el.classList.remove('active', 'neighbor', 'context-dimmed'));
      group.classList.add('active');
      const relatedEdges = edgesByNode.get(node.name) || [];
      const neighborNames = new Set();
      relatedEdges.forEach(edge => neighborNames.add(edge.a === node.name ? edge.b : edge.a));
      edgeLines.forEach((line, edgeName) => {{
        const connected = relatedEdges.some(edge => edge.edge === edgeName);
        line.classList.toggle('connected', connected);
        line.classList.toggle('context-dimmed', !connected);
      }});
      flowArrowItems.forEach((item, edgeName) => {{
        const connected = relatedEdges.some(edge => edge.edge === edgeName);
        item.group.classList.toggle('context-dimmed', !connected);
      }});
      nodeGroups.forEach((candidateGroup, name) => {{
        candidateGroup.classList.toggle('neighbor', neighborNames.has(name));
        candidateGroup.classList.toggle('context-dimmed', name !== node.name && !neighborNames.has(name));
      }});
      selectedEdgeName = '';
      selectedNodeName = node.name;
      document.querySelectorAll('.section-item').forEach(item => {{
        item.classList.remove('active');
        item.setAttribute('aria-pressed', 'false');
      }});
      document.getElementById('detailTitle').innerHTML = `<span style="color:#168ac0">${{escapeHtml(node.name)}}</span> <span class="pill">${{escapeHtml(node.city || '未分类')}}</span>`;
      drawNodeChart(node);
      refreshDetailTimePrice();
      if (window.innerWidth <= 920) document.getElementById('detailTitle').scrollIntoView({{ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block:'start' }});
    }}

    function renderSectionList() {{
      const query = document.getElementById('sectionSearch').value.trim().toLowerCase();
      const sort = document.getElementById('sectionSort').value;
      const filtered = sectionEdges.filter(edge =>
        [edge.edge, edge.city_label, edge.group, edge.main_direction, edge.windows].join(' ').toLowerCase().includes(query));
      visibleSectionNames = new Set(filtered.map(edge => edge.edge));
      sectionEdgeLines.forEach((line, name) => line.style.display = visibleSectionNames.has(name) ? '' : 'none');
      resetAllFlowArrows();
      filtered.sort((a, b) => {{
        if (sort === 'gap') return b.max_abs_diff - a.max_abs_diff;
        if (sort === 'duration') return b.intervals - a.intervals;
        return b.severity_score - a.severity_score;
      }});
      const list = document.getElementById('sectionList');
      list.innerHTML = '';
      document.getElementById('visibleCount').textContent = `${{filtered.length}} 条`;
      if (!filtered.length) {{
        list.innerHTML = '<div class="empty-list">没有匹配的断面</div>';
        return;
      }}
      filtered.forEach(edge => {{
        const button = document.createElement('button');
        button.type = 'button';
        button.className = `section-item${{edge.edge === selectedEdgeName ? ' active' : ''}}`;
        button.setAttribute('aria-pressed', String(edge.edge === selectedEdgeName));
        button.dataset.edge = edge.edge;
        const metric = sort === 'gap' ? edge.max_abs_diff.toFixed(2) + ' 元/MWh'
          : sort === 'duration' ? edge.intervals + ' 个时点' : '';
        const metricLabel = sort === 'gap' ? '最大价差' : sort === 'duration' ? '累计时点' : '严重度';
        button.innerHTML = `<div class="item-top"><span>${{escapeHtml(edge.edge)}}</span>${{metric ? `<span class="item-gap" title="${{metricLabel}}">${{metric}}</span>` : ''}}</div>`;
        button.addEventListener('click', () => {{
          const line = edgeLines.get(edge.edge);
          if (line) {{
            selectEdge(edge, line);
            autoFitMap = false;
            view.x = (mapCanvas.width - (edge.x1 + edge.x2) * view.scale) / 2;
            view.y = (mapCanvas.height - (edge.y1 + edge.y2) * view.scale) / 2;
            applyView();
          }}
          if (window.innerWidth <= 920) document.getElementById('detailTitle').scrollIntoView({{ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'start' }});
        }});
        list.appendChild(button);
      }});
    }}

    document.getElementById('sectionSearch').addEventListener('input', renderSectionList);
    document.getElementById('sectionSort').addEventListener('change', renderSectionList);
    document.getElementById('toggleFlow').addEventListener('click', event => {{
      flowVisible = !flowVisible;
      event.currentTarget.setAttribute('aria-pressed', String(flowVisible));
      flowArrowsG.classList.toggle('is-hidden', !flowVisible);
      if (flowVisible) resetAllFlowArrows();
      syncFlowMotion();
    }});
    function setTopologyTime(slot, reveal = true) {{
      if (topologyTimeFrame) {{ cancelAnimationFrame(topologyTimeFrame); topologyTimeFrame=0; }}
      const nextSlot = Math.max(0, Math.min(95, Math.round(Number(slot) || 0)));
      if (nextSlot === lastTopologyDisplay && (!reveal || flowVisible)) return;
      lastTopologyDisplay = nextSlot;
      topologyTimeSlot = nextSlot;
      const time = topologyTimes[topologyTimeSlot];
      const slider = document.getElementById('topologyTime');
      slider.value = String(topologyTimeSlot);
      const strength = timelineCongestion[topologyTimeSlot];
      slider.title = strength === null ? `${{time}}：数据不足` : `${{time}}：触发断面价差合计 ${{strength.toFixed(2)}} 元/MWh`;
      slider.parentElement.style.setProperty('--time-progress', String(topologyTimeSlot / 95));
      slider.setAttribute('aria-valuetext', time);
      document.getElementById('topologyTimeLabel').textContent = time;
      refreshDetailTimePrice();
      syncTimeAxisLabels(slider, document.getElementById('topologyTimeLabel'), topologyTimeSlot);
      if (nodePriceHover) {{
        const {{node, edge, element, clientX, clientY}} = nodePriceHover;
        showNodePriceTooltip(node, element, clientX, clientY, edge);
      }}
      if (reveal) {{
        flowVisible = true;
        document.getElementById('toggleFlow').setAttribute('aria-pressed', 'true');
        flowArrowsG.classList.remove('is-hidden');
        syncFlowMotion();
      }}
      resetAllFlowArrows();
    }}
    let pendingTopologySlot = null, topologyTimeFrame = 0;
    document.getElementById('topologyTime').addEventListener('input', event => {{
      pendingTopologySlot = Number(event.target.value);
      if (topologyTimeFrame) return;
      topologyTimeFrame = requestAnimationFrame(() => {{
        topologyTimeFrame = 0;
        setTopologyTime(pendingTopologySlot);
      }});
    }});
    document.addEventListener('analysis-time-select', event => {{
      const slot = topologyTimes.indexOf(event.detail);
      if (slot >= 0) setTopologyTime(slot, false);
    }});
    setTopologyTime(0, false);
    syncFlowMotion();
    const nodeSearch = document.getElementById('nodeSearch');
    function matchingNodes() {{
      const query = nodeSearch.value.trim().toLowerCase();
      return query ? DATA.nodes.filter(node => [node.name, node.region].join(' ').toLowerCase().includes(query)) : [];
    }}
    let committedNodeQuery = '';
    function commitNodeSearch(force = false) {{
      const query = nodeSearch.value.trim().toLowerCase();
      if (!force && query === committedNodeQuery) return;
      committedNodeQuery = query;
      const matches = matchingNodes(), names = new Set(matches.map(node => node.name));
      nodeGroups.forEach((group, name) => {{
        group.classList.toggle('search-match', names.has(name));
        group.classList.toggle('search-dimmed', Boolean(query) && !names.has(name));
      }});
      nodeLabelItems.forEach(item => item.label.classList.toggle('search-match', names.has(item.node.name)));
      document.getElementById('nodeSearchStatus').textContent = query
        ? (matches.length ? `找到 ${{matches.length}} 个节点，已定位首个匹配项` : '未找到匹配节点')
        : '';
      const node = matches[0], group = node ? nodeGroups.get(node.name) : null;
      if (!node || !group) return;
      selectNode(node, group);
      autoFitMap = false;
      view.scale = 2.6;
      view.x = mapCanvas.width / 2 - node.x * view.scale;
      view.y = mapCanvas.height / 2 - node.y * view.scale;
      applyView();
    }}
    nodeSearch.addEventListener('input', () => {{ if (!nodeSearch.value.trim()) commitNodeSearch(); }});
    nodeSearch.addEventListener('blur', () => commitNodeSearch());
    nodeSearch.addEventListener('keydown', event => {{
      if (event.key !== 'Enter' || event.isComposing) return;
      event.preventDefault();
      commitNodeSearch(true);
    }});
    document.getElementById('focusMode').addEventListener('click', event => {{
      const active = !document.body.classList.contains('focus-mode');
      document.body.classList.toggle('focus-mode', active);
      event.currentTarget.setAttribute('aria-pressed', String(active));
      event.currentTarget.setAttribute('aria-label', active ? '退出全屏地图' : '全屏地图');
      event.currentTarget.title = active ? '退出全屏地图' : '全屏地图';
      autoFitMap = true;
      requestAnimationFrame(fitMap);
    }});
    document.addEventListener('keydown', event => {{
      if (event.key === 'Escape' && document.body.classList.contains('focus-mode')) document.getElementById('focusMode').click();
    }});
    renderSectionList();

    // 价差阈值：在网页内实时重算断面判定，不必重新生成文件。
    const DEFAULT_GAP_THRESHOLD = Number.isFinite(Number(DATA.metadata.threshold))
      ? Number(DATA.metadata.threshold) : 80;
    const SECTION_MIN_INTERVALS = Number(DATA.metadata.min_section_intervals) || 4;
    const gapThresholdInput = document.getElementById('gapThreshold');
    const gapThresholdCount = document.getElementById('thresholdCount');
    let gapThresholdApplied = DEFAULT_GAP_THRESHOLD;
    let gapThresholdTimer = 0;

    function isPriceValue(value) {{
      return typeof value === 'number' && Number.isFinite(value);
    }}

    function sectionWindows(records) {{
      const indexes = records.map(record => record.index).sort((a, b) => a - b);
      const bounds = [];
      let start = indexes[0], previous = indexes[0];
      indexes.slice(1).forEach(index => {{
        if (index === previous + 1) {{ previous = index; return; }}
        bounds.push([start, previous]);
        start = previous = index;
      }});
      bounds.push([start, previous]);
      return bounds.map(([begin, end]) => begin === end
        ? DATA.time_headers[begin] : `${{DATA.time_headers[begin]}}-${{DATA.time_headers[end]}}`).join('; ');
    }}

    // Same rule as src/analyze_500kv_section_gaps.py: opposite moves, |gap| > threshold,
    // and at least MIN_SECTION_INTERVALS triggering points accumulated over the day.
    function edgeSectionStats(edge, threshold) {{
      const a = nodeByName.get(edge.a), b = nodeByName.get(edge.b);
      if (!a || !b) return null;
      const records = [];
      for (let index = 1; index < DATA.time_headers.length; index++) {{
        const priceA = a.prices[index], priceB = b.prices[index];
        const previousA = a.prices[index - 1], previousB = b.prices[index - 1];
        if (![priceA, priceB, previousA, previousB].every(isPriceValue)) continue;
        if ((priceA - previousA) * (priceB - previousB) >= 0) continue;
        const difference = priceB - priceA, absDiff = Math.abs(difference);
        if (absDiff <= threshold) continue;
        records.push({{
          index, time: DATA.time_headers[index], absDiff,
          low: difference > 0 ? edge.a : edge.b,
          high: difference > 0 ? edge.b : edge.a,
          direction: difference > 0 ? `${{edge.a}}->${{edge.b}}` : `${{edge.b}}->${{edge.a}}`
        }});
      }}
      if (records.length < SECTION_MIN_INTERVALS) return null;
      const maxRecord = records.reduce((best, record) => record.absDiff > best.absDiff ? record : best, records[0]);
      const counts = new Map();
      records.forEach(record => counts.set(record.direction, (counts.get(record.direction) || 0) + 1));
      const mainDirection = [...counts.entries()]
        .sort((x, y) => (y[1] - x[1]) || (x[0] < y[0] ? 1 : -1))[0][0];
      const congestion = {{}};
      records.forEach(record => {{ congestion[record.time] = record.absDiff; }});
      return {{
        intervals: records.length,
        windows: sectionWindows(records),
        maxAbsDiff: maxRecord.absDiff,
        maxTime: maxRecord.time,
        maxLow: maxRecord.low,
        maxHigh: maxRecord.high,
        mainDirection,
        directionCounts: [...counts.entries()].sort((x, y) => x[0] < y[0] ? -1 : 1)
          .map(([direction, count]) => `${{direction}}:${{count}}`).join('; '),
        congestion
      }};
    }}

    function refreshEdgeStyles() {{
      DATA.edges.forEach(edge => {{
        const line = edgeLines.get(edge.edge);
        if (!line) return;
        line.classList.toggle('section', edge.is_section);
        line.setAttribute('stroke', severityColor(edge.severity));
        line.setAttribute('stroke-width', edge.is_section ? String(4.8 + edge.severity * 4.4) : '1.1');
        line.style.display = '';
        const hit = edgeHitLines.get(edge.edge);
        if (!hit) return;
        hit.classList.toggle('section-hit', edge.is_section);
        hit.setAttribute('aria-label', edge.is_section
          ? `${{edge.edge}}，最大价差 ${{edge.max_abs_diff.toFixed(0)}} 元每兆瓦时`
          : `${{edge.edge}}，500千伏拓扑线路`);
      }});
      sectionEdgeLines.clear();
      DATA.edges.filter(edge => edge.is_section)
        .forEach(edge => sectionEdgeLines.set(edge.edge, edgeLines.get(edge.edge)));
    }}

    function refreshBlockedNodes() {{
      const blockedNames = new Set();
      DATA.edges.filter(edge => edge.is_section)
        .forEach(edge => {{ blockedNames.add(edge.a); blockedNames.add(edge.b); }});
      let changed = false;
      DATA.nodes.forEach(node => {{
        const blocked = blockedNames.has(node.name);
        if (node.blocked === blocked) return;
        node.blocked = blocked;
        changed = true;
        const circle = nodeCircles.get(node.name);
        if (circle) {{
          const region = regionData.find(item => item.name === node.region);
          circle.setAttribute('r', blocked ? 7.2 : (node.prices.length ? 3.4 : 2.8));
          circle.setAttribute('class', blocked ? 'node blocked' : (node.prices.length ? 'node' : 'node missing'));
          circle.setAttribute('stroke', blocked ? '#a40012' : (region?.color || '#9aabbc'));
        }}
        nodeLabelItems.filter(item => item.node === node)
          .forEach(item => item.label.classList.toggle('blocked-label', blocked));
      }});
      if (!changed) return;
      layoutNodeLabels();
      if (autoFitMap) fitMap(); else applyView();
    }}

    function refreshFlowSectionStyles() {{
      DATA.edges.forEach(edge => {{
        const item = flowArrowItems.get(edge.edge);
        if (!item) return;
        item.group.classList.toggle('section-flow', edge.is_section);
        item.group.classList.toggle('non-section-flow', !edge.is_section);
        item.direction = '';
        item.time = '';
      }});
      resetAllFlowArrows();
    }}

    function updateThresholdCount(count) {{
      if (gapThresholdCount) gapThresholdCount.textContent = `${{count}} 条断面`;
    }}

    function applyGapThreshold(threshold) {{
      const value = Number.isFinite(threshold) ? Math.max(0, threshold) : DEFAULT_GAP_THRESHOLD;
      if (value === gapThresholdApplied) return;
      gapThresholdApplied = value;
      DATA.edges.forEach(edge => {{
        const stats = edgeSectionStats(edge, value);
        edge.is_section = Boolean(stats);
        edge.intervals = stats ? stats.intervals : 0;
        edge.windows = stats ? stats.windows : '';
        edge.max_abs_diff = stats ? stats.maxAbsDiff : 0;
        edge.max_time = stats ? stats.maxTime : '';
        edge.max_low = stats ? stats.maxLow : '';
        edge.max_high = stats ? stats.maxHigh : '';
        edge.main_direction = stats ? stats.mainDirection : '';
        edge.direction_counts = stats ? stats.directionCounts : '';
        edge.detail_count = stats ? stats.intervals : 0;
        edge.congestion_by_time = stats ? stats.congestion : {{}};
        edge.gap_severity = 0;
        edge.interval_severity = 0;
        edge.severity = 0;
        edge.severity_score = 0;
      }});
      const flagged = DATA.edges.filter(edge => edge.is_section);
      const gapValues = flagged.map(edge => edge.max_abs_diff);
      const intervalValues = flagged.map(edge => edge.intervals);
      const normalize = (score, values) => (!values.length || Math.max(...values) === Math.min(...values))
        ? 1 : (score - Math.min(...values)) / (Math.max(...values) - Math.min(...values));
      flagged.forEach(edge => {{
        edge.gap_severity = normalize(edge.max_abs_diff, gapValues);
        edge.interval_severity = normalize(edge.intervals, intervalValues);
        edge.severity = edge.severity_score = .15 + .85 * (edge.gap_severity + edge.interval_severity) / 2;
      }});
      sectionEdges = flagged;
      refreshEdgeStyles();
      refreshBlockedNodes();
      refreshTimelineBand();
      renderSectionList();
      refreshFlowSectionStyles();
      updateThresholdCount(flagged.length);
    }}

    function readGapThreshold() {{
      const value = Number(gapThresholdInput.value);
      return gapThresholdInput.value.trim() === '' || !Number.isFinite(value) || value < 0 ? null : value;
    }}

    gapThresholdInput.addEventListener('input', () => {{
      clearTimeout(gapThresholdTimer);
      gapThresholdTimer = setTimeout(() => {{
        const value = readGapThreshold();
        if (value !== null) applyGapThreshold(value);
      }}, 140);
    }});
    gapThresholdInput.addEventListener('change', () => {{
      clearTimeout(gapThresholdTimer);
      const value = readGapThreshold();
      if (value === null) {{
        gapThresholdInput.value = String(gapThresholdApplied);
        gapThresholdCount.textContent = `阈值须为非负数字，已恢复为 ${{gapThresholdApplied}} 元/MWh`;
        return;
      }}
      applyGapThreshold(value);
    }});
    gapThresholdInput.addEventListener('keydown', event => {{
      if (event.key !== 'Enter') return;
      event.preventDefault();
      gapThresholdInput.blur();
    }});
    document.getElementById('gapThresholdReset').addEventListener('click', () => {{
      gapThresholdInput.value = String(DEFAULT_GAP_THRESHOLD);
      applyGapThreshold(DEFAULT_GAP_THRESHOLD);
    }});
    updateThresholdCount(sectionEdges.length);

    function attachPriceCrosshair(svg, options) {{
      const {{ series, x, y, count, margin, width, height, make, onIndexChange, onLeave }} = options;
      if (!count || !series.length) return;
      const plotLeft = margin.left;
      const plotRight = width - margin.right;
      const plotTop = margin.top;
      const plotBottom = height - margin.bottom;
      const tooltipWidth = series.length > 1 ? 188 : 150;
      const tooltipHeight = 25 + series.length * 16;

      const layer = make('g', {{ class: 'price-crosshair', visibility: 'hidden', 'pointer-events': 'none' }});
      const guide = make('line', {{
        y1: plotTop,
        y2: plotBottom,
        stroke: '#60758a',
        'stroke-width': 1.2,
        'stroke-dasharray': '4 4',
        'vector-effect': 'non-scaling-stroke'
      }});
      layer.appendChild(guide);

      const markers = series.map(item => {{
        const marker = make('circle', {{
          r: 4.2,
          fill: item.color,
          stroke: '#ffffff',
          'stroke-width': 1.8,
          'vector-effect': 'non-scaling-stroke'
        }});
        layer.appendChild(marker);
        return marker;
      }});

      const tooltip = make('g', {{ class: 'price-crosshair-tooltip' }});
      tooltip.appendChild(make('rect', {{
        width: tooltipWidth,
        height: tooltipHeight,
        rx: 6,
        fill: 'var(--panel)',
        stroke: 'var(--line)',
        'stroke-width': 1,
        opacity: .96
      }}));
      const timeText = make('text', {{ x: 8, y: 15, 'font-size': 10, 'font-weight': 700, fill: 'var(--ink)' }});
      tooltip.appendChild(timeText);
      const valueTexts = series.map((item, seriesIndex) => {{
        const text = make('text', {{ x: 8, y: 31 + seriesIndex * 16, 'font-size': 10, fill: item.color }});
        tooltip.appendChild(text);
        return text;
      }});
      layer.appendChild(tooltip);
      svg.appendChild(layer);

      function showIndex(index) {{
        const safeIndex = Math.max(0, Math.min(count - 1, index));
        const guideX = x(safeIndex);
        guide.setAttribute('x1', guideX);
        guide.setAttribute('x2', guideX);
        timeText.textContent = `时间：${{DATA.time_headers[safeIndex] || String(safeIndex + 1)}}`;
        series.forEach((item, seriesIndex) => {{
          const value = item.prices[safeIndex];
          valueTexts[seriesIndex].textContent = `${{item.name}}：${{typeof value === 'number' ? value.toFixed(2) + ' 元/MWh' : '暂无'}}`;
          if (typeof value === 'number') {{
            markers[seriesIndex].setAttribute('cx', guideX);
            markers[seriesIndex].setAttribute('cy', y(value));
            markers[seriesIndex].removeAttribute('display');
          }} else {{
            markers[seriesIndex].setAttribute('display', 'none');
          }}
        }});
        const tooltipX = guideX + tooltipWidth + 10 > plotRight
          ? Math.max(plotLeft, guideX - tooltipWidth - 10)
          : guideX + 10;
        tooltip.setAttribute('transform', `translate(${{tooltipX}} ${{plotTop + 6}})`);
        layer.setAttribute('visibility', 'visible');
        onIndexChange?.(safeIndex);
      }}

      function showFromPointer(event) {{
        const bounds = svg.getBoundingClientRect();
        const localX = (event.clientX - bounds.left) / bounds.width * width;
        const ratio = (Math.max(plotLeft, Math.min(plotRight, localX)) - plotLeft) / (plotRight - plotLeft || 1);
        showIndex(Math.round(ratio * (count - 1)));
      }}

      const hit = make('rect', {{
        class: 'price-crosshair-hit',
        x: plotLeft,
        y: plotTop,
        width: plotRight - plotLeft,
        height: plotBottom - plotTop,
        fill: 'transparent',
        'pointer-events': 'all'
      }});
      hit.addEventListener('pointerenter', showFromPointer);
      hit.addEventListener('pointermove', showFromPointer);
      hit.addEventListener('pointerdown', showFromPointer);
      hit.addEventListener('pointerleave', () => {{
        layer.setAttribute('visibility', 'hidden');
        onLeave?.();
      }});
      svg.appendChild(hit);
    }}

    function drawNodeChart(node) {{
      document.getElementById('sourceText').textContent = '';
      const svg = document.getElementById('priceChart');
      svg.innerHTML = '';
      const width = 360, height = 280;
      const margin = {{ left: 48, right: 12, top: 24, bottom: 34 }};
      const points = node.prices.map((value, index) => ({{ value, index }})).filter(point => typeof point.value === 'number');
      if (!points.length) {{
        const message = document.createElementNS('http://www.w3.org/2000/svg', 'text');
        message.setAttribute('x', width / 2); message.setAttribute('y', height / 2);
        message.setAttribute('text-anchor', 'middle'); message.setAttribute('fill', 'var(--muted)');
        message.textContent = '该节点缺少电价数据'; svg.appendChild(message);
        return;
      }}
      const values = points.map(point => point.value);
      const min = Math.min(...values), max = Math.max(...values);
      const count = Math.max(DATA.time_headers.length, node.prices.length, 2);
      const x = index => margin.left + index / (count - 1) * (width - margin.left - margin.right);
      const y = value => margin.top + (max - value) / (max - min || 1) * (height - margin.top - margin.bottom);
      const make = (tag, attrs) => {{
        const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.entries(attrs).forEach(([key, value]) => element.setAttribute(key, value));
        return element;
      }};
      for (let step = 0; step <= 4; step++) {{
        const gridY = margin.top + step / 4 * (height - margin.top - margin.bottom);
        svg.appendChild(make('line', {{ x1:margin.left, y1:gridY, x2:width-margin.right, y2:gridY, stroke:'var(--line)', 'stroke-width':1 }}));
        const value = max - step / 4 * (max - min);
        const label = make('text', {{ x:margin.left-7, y:gridY+3, 'text-anchor':'end', 'font-size':9, fill:'var(--muted)' }});
        label.textContent = Math.round(value); svg.appendChild(label);
      }}
      const areaPath = points.map((point, index) => `${{index ? 'L' : 'M'}} ${{x(point.index).toFixed(1)}} ${{y(point.value).toFixed(1)}}`).join(' ');
      const fillPath = `${{areaPath}} L ${{x(points.at(-1).index).toFixed(1)}} ${{height-margin.bottom}} L ${{x(points[0].index).toFixed(1)}} ${{height-margin.bottom}} Z`;
      svg.appendChild(make('path', {{ d:fillPath, fill:'var(--selected)' }}));
      svg.appendChild(make('path', {{ d:areaPath, fill:'none', stroke:'var(--focus)', 'stroke-width':2.8, 'stroke-linejoin':'round' }}));
      const tickIndices = [0, Math.round((count-1)/4), Math.round((count-1)/2), Math.round((count-1)*3/4), count-1];
      tickIndices.forEach(index => {{
        const label = make('text', {{ x:x(index), y:height-11, 'text-anchor':'middle', 'font-size':9, fill:'var(--muted)' }});
        label.textContent = DATA.time_headers[index] || String(index + 1); svg.appendChild(label);
      }});
      const last = points.at(-1);
      svg.appendChild(make('circle', {{ cx:x(last.index), cy:y(last.value), r:4, fill:'var(--focus)', stroke:'var(--panel)', 'stroke-width':2 }}));
      attachPriceCrosshair(svg, {{
        series: [{{ name: node.name, color: 'var(--focus)', prices: node.prices }}],
        x, y, count, margin, width, height, make
      }});

    }}

    function drawChart(a, b, edge) {{
      const svg = document.getElementById('priceChart');
      svg.innerHTML = '';
      const width = 360, height = 280;
      const margin = {{ left: 42, right: 12, top: 18, bottom: 34 }};
      const values = [...a.prices, ...b.prices].filter(v => typeof v === 'number');
      if (!values.length) {{
        const message = document.createElementNS('http://www.w3.org/2000/svg', 'text');
        message.setAttribute('x', width / 2);
        message.setAttribute('y', height / 2);
        message.setAttribute('text-anchor', 'middle');
        message.setAttribute('fill', 'var(--muted)');
        message.textContent = '缺少节点电价曲线';
        svg.appendChild(message);
        return;
      }}
      const min = Math.min(...values, -50);
      const max = Math.max(...values);
      const x = i => margin.left + i / (DATA.time_headers.length - 1) * (width - margin.left - margin.right);
      const y = v => margin.top + (max - v) / (max - min || 1) * (height - margin.top - margin.bottom);
      const make = (tag, attrs) => {{
        const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
        return el;
      }};
      for (let t = 0; t <= 4; t++) {{
        const gy = margin.top + t / 4 * (height - margin.top - margin.bottom);
        svg.appendChild(make('line', {{ x1: margin.left, y1: gy, x2: width - margin.right, y2: gy, stroke: '#e1e8ef', 'stroke-width': 1 }}));
      }}
      svg.appendChild(make('line', {{ x1: margin.left, y1: margin.top, x2: margin.left, y2: height - margin.bottom, stroke: '#9aa8b5' }}));
      svg.appendChild(make('line', {{ x1: margin.left, y1: height - margin.bottom, x2: width - margin.right, y2: height - margin.bottom, stroke: '#9aa8b5' }}));

      function pathFor(prices) {{
        let drawing = false;
        return prices.map((value, index) => {{
          if (typeof value !== 'number') {{ drawing = false; return ''; }}
          const command = drawing ? 'L' : 'M';
          drawing = true;
          return `${{command}} ${{x(index).toFixed(1)}} ${{y(value).toFixed(1)}}`;
        }}).filter(Boolean).join(' ');
      }}
      svg.appendChild(make('path', {{ d: pathFor(a.prices), fill: 'none', stroke: '#1261d1', 'stroke-width': 2.8 }}));
      svg.appendChild(make('path', {{ d: pathFor(b.prices), fill: 'none', stroke: '#e02020', 'stroke-width': 2.8 }}));

      const ticks = [['00:00', 0], ['06:00', 24], ['12:00', 48], ['18:00', 72], ['23:45', 95]];
      ticks.forEach(([label, idx]) => {{
        const tx = x(idx);
        svg.appendChild(make('line', {{ x1: tx, y1: height - margin.bottom, x2: tx, y2: height - margin.bottom + 4, stroke: '#9aa8b5' }}));
        const text = make('text', {{ x: tx, y: height - 12, 'text-anchor': 'middle', 'font-size': 10, fill: '#657487' }});
        text.textContent = label;
        svg.appendChild(text);
      }});
      [min, max].forEach((val, idx) => {{
        const text = make('text', {{ x: margin.left - 8, y: y(val) + 3, 'text-anchor': 'end', 'font-size': 10, fill: '#657487' }});
        text.textContent = Math.round(val);
        svg.appendChild(text);
      }});

      attachPriceCrosshair(svg, {{
        series: [
          {{ name: a.name, color: '#1261d1', prices: a.prices }},
          {{ name: b.name, color: '#e02020', prices: b.prices }}
        ],
        x, y, count: DATA.time_headers.length, margin, width, height, make,
        onIndexChange: index => {{
          const slot = topologyTimes.indexOf(DATA.time_headers[index]);
          if (slot >= 0) setTopologyTime(slot, false);
        }},
        onLeave: () => resetFlowArrow(edge)
      }});

      document.getElementById('sourceText').textContent = '';
    }}

    function escapeHtml(text) {{
      return String(text).replace(/[&<>"']/g, ch => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[ch]));
    }}

    clearSelection();
  </script>
  <script>{maintenance_js}</script>
  {VIEW_HTML}
  <script>{curve_js}</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="生成广东500kV节点断面交互HTML地图。")
    parser.add_argument("--topology", required=True, type=Path, help="拓扑 Markdown 文件路径")
    parser.add_argument("--original-prices", required=True, type=Path, help="原始节点电价 Excel 文件路径")
    parser.add_argument("--processed-prices", required=True, type=Path, help="处理后的500kV节点电价 Excel 文件路径")
    parser.add_argument("--analysis", required=True, type=Path, help="断面分析 Excel 文件路径")
    parser.add_argument("--output", required=True, type=Path, help="输出 HTML 文件路径")
    parser.add_argument("--node-positions", type=Path, help="已确认的接线图节点锚点 JSON；默认从拓扑文件旁的 data 目录自动发现")
    parser.add_argument("--threshold", default=80.0, type=float, help="生成分析时使用的价差阈值；作为网页阈值输入的初始值")
    args = parser.parse_args()

    build_map_html(
        topology_path=args.topology,
        original_price_path=args.original_prices,
        processed_price_path=args.processed_prices,
        analysis_path=args.analysis,
        output_path=args.output,
        node_positions_path=args.node_positions,
        threshold=args.threshold,
    )
    print(f"HTML地图已生成: {args.output}")


if __name__ == "__main__":
    main()
