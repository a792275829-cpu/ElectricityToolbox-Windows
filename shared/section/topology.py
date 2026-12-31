"""Editable station catalog, conservative workbook synchronization and storage.

Only local state contains price curves. IDs survive daily price changes; ambiguous
same-station variants require an explicit association before analysis.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation
try:
    import fcntl
except ImportError:  # Windows: no POSIX advisory locks; revision check still guards writes
    fcntl = None
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from uuid import uuid4

from shared.common.platform import directory_lock
from shared.section.schema import (
    _column_map, normalize_price_node_name, parse_topology_edges, price_node_voltage,
)
from shared.common.storage import WORKSPACE_ROOT, data_path
from shared.native.domain import backend_mode, invoke

MODULE = WORKSPACE_ROOT / 'modules/analysis/section_analysis'
ILLEGAL_ANALYSIS_NAME_RE = re.compile(r'[-，,、：\r\n]')
VALID_CANDIDATE_GRADES = ('high_confidence', 'review_required', 'conflict', 'unmatched')


def is_illegal_analysis_name(value: str) -> bool:
    return bool(ILLEGAL_ANALYSIS_NAME_RE.search(value) or value.lstrip().startswith('#'))


def edge_key(edge: dict) -> tuple[str, str]:
    return tuple(sorted((edge['a'], edge['b'])))


def add_manual_station(data: dict, *, name: str, voltage: int | None, city: str = '') -> dict:
    """Create a manual transit station (no price curve) or locate an existing same-station node."""
    validate_catalog(data)
    if not isinstance(name, str) or not name.strip():
        raise ValueError('站名不能为空')
    clean_name = name.strip()
    if len(clean_name) > 200:
        raise ValueError('站名长度不能超过200字符')
    if is_illegal_analysis_name(clean_name):
        raise ValueError('站名不能包含连字符、逗号、顿号、冒号、换行或以 # 开头')
    station = station_name(clean_name)
    if not station:
        raise ValueError('无法识别有效站名，请检查输入')
    if voltage not in (None, 220, 500):
        raise ValueError('电压仅支持 500kV、220kV 或待确认')
    if not isinstance(city, str) or len(city.strip()) > 100:
        raise ValueError('地市名称无效或超过100字符')
    clean_city = city.strip()

    existing = next(
        (n for n in data['nodes'] if n['present'] and n['station'] == station and n['voltage'] == voltage),
        None,
    ) or next(
        (n for n in data['nodes'] if n['station'] == station and n['voltage'] == voltage),
        None,
    )
    if existing is not None:
        return dict(
            data=data,
            node_id=existing['id'],
            duplicate=True,
            message=f'已存在同名同电压节点「{existing["name"]}」，已为您定位',
        )

    result = deepcopy(data)
    node = dict(
        id=uuid4().hex,
        station=station,
        voltage=voltage,
        source_voltage=voltage,
        name=clean_name,
        curve=[],
        keys=[],
        anchor=None,
        present=True,
        pending=False,
        manual=True,
        city=clean_city,
    )
    result['nodes'].append(node)
    if result.get('base_map'):
        result['schematic_generated'] = False
    validate_catalog(result)
    return dict(data=result, node_id=node['id'], duplicate=False, message=f'已新增手工中转站「{clean_name}」')


def validate_edge_connection(
    data: dict,
    a_id: str,
    b_id: str,
    kind: str | None = None,
    *,
    confirmed_same_station: bool = False,
    ignore_edge_key: tuple[str, str] | None = None,
) -> dict:
    """Single source of truth for connection creation and review validation."""
    by_id = {n['id']: n for n in data.get('nodes', [])}
    if a_id not in by_id or b_id not in by_id:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='missing_endpoint',
                    reason='连接端点不存在或已失效')
    if a_id == b_id:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='self_loop',
                    reason='不能将站点连接到自身')
    pair = tuple(sorted((a_id, b_id)))
    existing = next((e for e in data.get('edges', []) if edge_key(e) == pair and pair != ignore_edge_key), None)
    if existing is not None:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='duplicate',
                    existing_edge='|'.join(pair), reason='这两个节点之间已存在连接，已定位已有连接')

    a, b = by_id[a_id], by_id[b_id]
    if a.get('voltage') is None or b.get('voltage') is None:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='unknown_voltage',
                    reason='存在电压待确认节点，请先修正电压后再核对或确认连接')

    has_base_map = bool(data.get('base_map'))
    missing_anchor_ids = [
        n['id'] for n in (a, b)
        if (n.get('map_anchor') is None if has_base_map else n.get('anchor') is None)
    ]
    if missing_anchor_ids:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='missing_anchor',
                    missing_anchor_ids=missing_anchor_ids,
                    reason='存在未标注坐标的端点，请先补齐底图标注后再确认连接')

    if a['station'] == b['station'] and a['voltage'] == b['voltage']:
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='same_station_variant',
                    reason='同一物理站的多价格变体共享标点，不能建立站间线路')

    if a['voltage'] == b['voltage']:
        if kind == 'transformer':
            return dict(ok=False, can_confirm=False, auto_confirm=False, code='same_voltage_transformer',
                        reason='同电压异站连接应为站间线路，不能标记为站内变压器')
        return dict(ok=True, can_confirm=True, auto_confirm=True, kind='line', code='ok',
                    reason='同电压异站，自动创建并确认站间线路')

    # Cross-voltage connection
    if kind == 'line':
        return dict(ok=False, can_confirm=False, auto_confirm=False, code='cross_voltage_line',
                    reason='跨电压连接不能标记为站间线路，请核实站点归属或修正电压')

    existing_same_edge = next((e for e in data.get('edges', []) if edge_key(e) == pair), None)
    verified_same_station = bool(
        confirmed_same_station
        or (a.get('physical_station_id') and a.get('physical_station_id') == b.get('physical_station_id'))
        or (existing_same_edge and existing_same_edge.get('station_verified'))
    )
    if verified_same_station:
        return dict(ok=True, can_confirm=True, auto_confirm=True, kind='transformer', code='ok',
                    reason='跨电压且已核实同一物理站，创建并确认站内变压器')
    return dict(ok=True, can_confirm=False, auto_confirm=False, needs_station_verification=True,
                kind='transformer', code='cross_voltage_unverified',
                reason='跨电压连接尚未核实为同一物理站（仅同名或坐标重合不足以自动认定），请人工核实站点归属或修正电压')


def catalog_path() -> Path:
    return data_path(MODULE / 'local_data/拓扑编辑/catalog.json')


def applied_path() -> Path:
    return catalog_path().with_name('applied.json')


def station_name(raw: str) -> str:
    text = unicodedata.normalize('NFKC', raw).strip()
    # A voltage prefix can describe the station, while the final label is the bus.
    text = re.sub(r'^其他', '', text)
    text = re.sub(r'^\s*\d+\s*[_-]?\s*k\s*v\s*', '', text, flags=re.I)
    text = re.split(r'\(?\s*\d+\s*[_-]?\s*k\s*v', text, maxsplit=1, flags=re.I)[0]
    text = re.sub(r'(?:#.*|\s*M\d+.*|\d+母.*|母线.*)$', '', text, flags=re.I).strip(' ()_-')
    return normalize_price_node_name(text)


def _number(value):
    if value is None or str(value).strip() == '':
        return None
    try:
        result = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError('电价存在非数值内容') from exc
    if not result.is_finite():
        raise ValueError('电价存在非有限数值')
    value = float(result)
    if not math.isfinite(value):
        raise ValueError('电价超出有效数值范围')
    return value


def read_catalog(path: Path) -> dict:
    """Read every eligible sheet; deduplicate by station, voltage and full curve."""
    # 界面启动会导入本模块取 applied_path()；Excel 读取只在真正导入
    # 拓扑工作簿时加载 openpyxl，避免在 UI 线程拉起重依赖。
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)
    headers = None
    unique = {}
    rows_read = 0
    ignored = 0
    try:
        for sheet in book.worksheets:
            columns = None
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                if columns is None:
                    columns = _column_map(row)
                    if columns:
                        pairs = sorted(zip(columns['time_headers'], columns['time_columns']))
                        current = [t for t, _ in pairs]
                        if len(set(current)) != len(current):
                            raise ValueError(f'{sheet.title} 存在重复时点')
                        if headers is not None and headers != current:
                            raise ValueError('各工作表的分时时点不一致，无法同步')
                        headers = current
                    continue
                if columns['node'] >= len(row) or not row[columns['node']]:
                    continue
                raw = str(row[columns['node']]).strip()
                voltage = price_node_voltage(raw)
                if voltage not in (None, 500, 220):
                    ignored += 1
                    continue
                station = station_name(raw)
                if not station:
                    raise ValueError(f'{sheet.title} 第 {row_number} 行无法识别站名')
                try:
                    curve = [_number(row[i] if i < len(row) else None) for _, i in pairs]
                except ValueError as exc:
                    raise ValueError(f'{sheet.title} 第 {row_number} 行：{exc}') from exc
                key = (station, voltage, tuple(curve))
                # Keep identity fingerprints, never a list of source names.
                fingerprint = hashlib.sha256(unicodedata.normalize('NFKC', raw).encode()).hexdigest()
                item = unique.setdefault(key, dict(station=station, voltage=voltage, source_voltage=voltage,
                                                  curve=curve, keys=[]))
                if fingerprint not in item['keys']:
                    item['keys'].append(fingerprint)
                rows_read += 1
    finally:
        book.close()
    if not unique:
        raise ValueError('未找到带分时时点的500kV、220kV或待确认节点')
    entries = sorted(unique.values(), key=lambda n: (n['station'], n['voltage'] or 0, repr(n['curve'])))
    for n in entries:
        n['keys'].sort()
        n['curve_headers'] = headers
    return dict(headers=headers, entries=entries, rows=rows_read,
                duplicates=rows_read-len(entries), ignored=ignored, source=Path(path).name)


def seed_catalog() -> dict:
    edges, _ = parse_topology_edges(MODULE / 'node_topology.md')
    positions = json.loads((MODULE / 'data/500kv_node_positions.json').read_text(encoding='utf-8'))
    records = {n['name']: n.get('anchor') for n in positions['nodes']}
    nodes = []
    names = sorted({e.a for e in edges} | {e.b for e in edges})
    for name in names:
        nodes.append(dict(id=hashlib.sha256(('500:'+name).encode()).hexdigest()[:32], station=station_name(name), voltage=500,
                          name=name, curve=[], keys=[], anchor=records.get(name),
                          present=True, pending=False, city=''))
    ids = {name: n['id'] for name, n in zip(names, nodes)}
    connections = [dict(a=ids[e.a], b=ids[e.b], kind='line', group=e.group) for e in edges]
    return dict(version=1, revision=0, headers=[], nodes=nodes, edges=connections,
                image=positions['image'], source='内置500kV拓扑', summary={})


def load_catalog(path: Path | None = None) -> dict:
    path = path or catalog_path()
    if not path.exists():
        return seed_catalog()
    data = json.loads(path.read_text(encoding='utf-8'))
    validate_catalog(data)
    return data


def synchronize(data: dict, imported: dict) -> dict:
    result = deepcopy(data)
    old_groups = defaultdict(list)
    new_groups = defaultdict(list)
    for n in result['nodes']:
        old_groups[n['station'], n.get('source_voltage', n['voltage'])].append(n)
        # Unmatched manual transit stations stay visible and are not counted as missing price nodes.
        if not n.get('manual'):
            n['present'] = False
    for n in imported['entries']:
        new_groups[n['station'], n['voltage']].append(n)
    added = updated = pending = 0
    for key, incoming in new_groups.items():
        old = old_groups[key]
        matches = {}
        used = set()
        # Match only mutually unique identities, then unchanged full curves.
        for predicate in (
            lambda a, b: bool(set(a['keys']) & set(b['keys'])),
            lambda a, b: not a.get('manual') and a.get('curve_headers', data['headers']) == imported['headers'] and a['curve'] == b['curve'],
        ):
            candidates = {i: [n for n in old if n['id'] not in used and predicate(n, item)]
                          for i, item in enumerate(incoming) if i not in matches}
            counts = Counter(n['id'] for values in candidates.values() for n in values)
            for i, values in candidates.items():
                if len(values) == 1 and counts[values[0]['id']] == 1:
                    matches[i] = values[0]
                    used.add(values[0]['id'])
        if len(old) == len(incoming) == 1 and not matches:
            # Manual stations promote only when station & explicit voltage (500/220) match unambiguously.
            if not old[0].get('manual') or key[1] in (500, 220):
                matches[0] = old[0]
                used.add(old[0]['id'])
        for i, item in enumerate(incoming):
            if i in matches:
                target = matches[i]
                was_manual = bool(target.get('manual'))
                target.update(deepcopy(item), present=True)
                if was_manual:
                    target['manual'] = False
                    target['pending'] = False
                if target.get('voltage_override') is not None:
                    target['voltage'] = target['voltage_override']
                updated += 1
            else:
                # Any unexplained old variant (including unpromoted manual station) makes a new candidate ambiguous.
                ambiguous = any(n['id'] not in used for n in old)
                target = dict(id=uuid4().hex, name=item['station'], anchor=None,
                              city='', present=True, pending=ambiguous, manual=False, **deepcopy(item))
                # Share a known physical station location, never its electrical edges.
                locations = {json.dumps(n['map_anchor'], sort_keys=True) for n in old if n.get('map_anchor') is not None}
                if result.get('base_map') and len(locations) == 1:
                    target['map_anchor'] = json.loads(next(iter(locations)))
                result['nodes'].append(target)
                added += 1
            pending += int(target['pending'])
    result.update(headers=imported['headers'], source=imported['source'])
    result['summary'] = dict(added=added, updated=updated,
                             missing=sum(not n['present'] for n in result['nodes']),
                             pending=pending, duplicates=imported['duplicates'], ignored=imported['ignored'])
    return result


def resolve_variant(data: dict, candidate_id: str, old_id: str | None) -> str:
    candidate = next(n for n in data['nodes'] if n['id'] == candidate_id)
    if not candidate['present'] or not candidate['pending']:
        raise ValueError('请选择待确认的新价格节点')
    if old_id is None:
        candidate['pending'] = False
        return candidate_id
    old = next(n for n in data['nodes'] if n['id'] == old_id)
    if (old['present'] and not old.get('manual')) or (old['station'], old.get('source_voltage', old['voltage'])) != (candidate['station'], candidate.get('source_voltage', candidate['voltage'])):
        raise ValueError('只能对应同站同电压的缺失节点或手工中转站')
    old.update(curve=candidate['curve'], curve_headers=candidate.get('curve_headers', data['headers']),
               keys=candidate['keys'], present=True, pending=False, manual=False)
    data['nodes'].remove(candidate)
    for e in data['edges']:
        e['a'] = old_id if e['a'] == candidate_id else e['a']
        e['b'] = old_id if e['b'] == candidate_id else e['b']
    validate_catalog(data)
    return old_id


def generate_schematic(data: dict, *, reset_layout: bool = False) -> dict:
    """Project annotated stations into the existing analysis coordinate system."""
    validate_catalog(data)
    if not data.get('base_map'):
        raise ValueError('请先导入底图并标注站点')
    result = deepcopy(data)
    base = result['base_map']
    marked = [n for n in result['nodes'] if n.get('map_anchor') is not None and n['present']]
    confirmed = [e for e in result['edges'] if e.get('reviewed') and
                 all(any(n['id'] == e[k] for n in marked) for k in ('a', 'b'))]
    if not confirmed:
        raise ValueError('请先标注线路两端，并至少核对确认一条连接')
    groups = defaultdict(list)
    for n in marked:
        groups[n['station'], n['voltage']].append(n)
    for variants in groups.values():
        for index, n in enumerate(sorted(variants, key=lambda n: n['id'])):
            if n.get('diagram_manual') and n['anchor'] is not None and not reset_layout:
                continue
            offset = (index - (len(variants)-1)/2) * max(result['image']['width'], result['image']['height']) * .04
            n['anchor'] = dict(
                x=max(0, min(result['image']['width'], n['map_anchor']['x']/base['width']*result['image']['width']+offset)),
                y=n['map_anchor']['y']/base['height']*result['image']['height'])
            n['diagram_manual'] = False
    result['schematic_generated'] = True
    validate_catalog(result)
    return result


def validate_catalog(data: dict) -> None:
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('nodes'), list) or not isinstance(data.get('edges'), list):
        raise ValueError('拓扑文件格式无效')
    if not isinstance(data.get('source'), str):
        raise ValueError('节点库来源无效')
    if not isinstance(data.get('revision'), int) or data['revision'] < 0:
        raise ValueError('拓扑版本号无效')
    headers = data.get('headers')
    if not isinstance(headers, list) or any(not isinstance(t, str) for t in headers) or len(set(headers)) != len(headers):
        raise ValueError('分时时点无效')
    image = data.get('image')
    if not isinstance(image, dict) or any(not isinstance(image.get(k), (int, float)) or
            not math.isfinite(image[k]) or image[k] <= 0 for k in ('width', 'height')):
        raise ValueError('画布尺寸无效')
    base = data.get('base_map')
    if base is not None:
        if (not isinstance(base, dict) or not isinstance(base.get('id'), str)
                or not re.fullmatch(r'[0-9a-f]{64}', base['id'])
                or not isinstance(base.get('name'), str)
                or any(isinstance(base.get(k), bool) or not isinstance(base.get(k), (int, float))
                       or not math.isfinite(base[k]) or base[k] <= 0 for k in ('width', 'height'))):
            raise ValueError('底图信息无效')
    if 'schematic_generated' in data and not isinstance(data['schematic_generated'], bool):
        raise ValueError('简图状态无效')
    ids = set()
    for n in data['nodes']:
        if not isinstance(n, dict):
            raise ValueError('节点格式无效')
        if not isinstance(n.get('city', ''), str) or len(n.get('city', '')) > 100:
            raise ValueError('节点地市无效')
        if not isinstance(n.get('id'), str) or not n['id'] or n['id'] in ids:
            raise ValueError('节点ID重复或无效')
        ids.add(n['id'])
        if not isinstance(n.get('name'), str) or not n['name'].strip() or len(n['name']) > 200:
            raise ValueError('节点名称无效')
        if n.get('voltage') not in (None, 220, 500):
            raise ValueError('电压分类无效')
        if not isinstance(n.get('station'), str) or not n['station'] or not isinstance(n.get('keys'), list):
            raise ValueError('节点身份信息无效')
        if not all(isinstance(n.get(k), bool) for k in ('present', 'pending')):
            raise ValueError('节点状态无效')
        if 'manual' in n and not isinstance(n['manual'], bool):
            raise ValueError('节点手工标记无效')
        if 'physical_station_id' in n and n['physical_station_id'] is not None and not isinstance(n['physical_station_id'], str):
            raise ValueError('节点物理站标识无效')
        curve = n.get('curve')
        if not isinstance(curve, list) or (curve and len(curve) != len(n.get('curve_headers', data['headers']))):
            raise ValueError('电价曲线长度与时点不一致')
        if any(v is not None and (isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v)) for v in curve):
            raise ValueError('电价曲线存在无效数值')
        point = n.get('map_anchor')
        if point is not None and (not base or not isinstance(point, dict) or set(point) != {'x', 'y'}
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                       or not 0 <= v <= base['width' if k == 'x' else 'height'] for k, v in point.items())):
            raise ValueError('底图标注坐标无效')
        candidate = n.get('map_candidate')
        if candidate is not None:
            if (not isinstance(candidate, dict) or not isinstance(candidate.get('text'), str)
                    # Accept legacy provenance so existing Windows annotation files remain readable.
                    or candidate.get('ocr_engine') not in ('macos-vision', 'ppocrv6')
                    or candidate.get('vision_status') not in ('未配置', '已复核', '不一致')):
                raise ValueError('待核对初标信息无效')
            if 'warning' in candidate and (not isinstance(candidate['warning'], str) or len(candidate['warning']) > 300):
                raise ValueError('待核对初标警示无效')
            if 'grade' in candidate and candidate['grade'] not in VALID_CANDIDATE_GRADES:
                raise ValueError('待核对初标分级无效')
            if 'grade_reason' in candidate and (not isinstance(candidate['grade_reason'], str) or len(candidate['grade_reason']) > 300):
                raise ValueError('待核对初标分级原因无效')
            if 'rule_version' in candidate and not isinstance(candidate['rule_version'], str):
                raise ValueError('待核对初标规则版本无效')
            point = candidate.get('point')
            if (not base or not isinstance(point, dict) or set(point) != {'x', 'y'}
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                           or not 0 <= v <= base['width' if k == 'x' else 'height'] for k, v in point.items())):
                raise ValueError('待核对初标坐标无效')
        if 'diagram_manual' in n and not isinstance(n['diagram_manual'], bool):
            raise ValueError('简图布局状态无效')
        anchor = n.get('anchor')
        if anchor is not None and (set(anchor) != {'x', 'y'} or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
            or not 0 <= v <= data['image']['width' if k == 'x' else 'height'] for k, v in anchor.items())):
            raise ValueError('节点坐标超出画布')
    by_id = {n['id']: n for n in data['nodes']}
    seen = set()
    for e in data['edges']:
        if not isinstance(e, dict) or any(not isinstance(e.get(k), str) for k in ('a', 'b', 'kind')):
            raise ValueError('线路格式无效')
        if 'reviewed' in e and not isinstance(e['reviewed'], bool):
            raise ValueError('线路核对状态无效')
        if 'station_verified' in e and not isinstance(e['station_verified'], bool):
            raise ValueError('物理站核实状态无效')
        key = tuple(sorted((e['a'], e['b'])))
        if e['a'] not in ids or e['b'] not in ids or e['a'] == e['b'] or key in seen:
            raise ValueError('存在重复连接、自连接或不存在的端点')
        if e.get('kind') not in ('line', 'transformer'):
            raise ValueError('连接类型无效')
        if e['kind'] == 'line' and by_id[e['a']]['voltage'] != by_id[e['b']]['voltage']:
            raise ValueError('跨电压连接须标记为站内变压器')
        seen.add(key)


def save_catalog(data: dict, path: Path | None = None, *, check_revision: bool = True) -> dict:
    path = path or catalog_path()
    validate_catalog(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_cm = directory_lock(path.parent) if fcntl is None else path.with_suffix('.lock').open('a')
    with lock_cm as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'revision': 0}
        if check_revision and previous['revision'] != data['revision']:
            raise ValueError('拓扑已在其他窗口更新，请导出当前编辑后重新打开')
        result = deepcopy(data)
        result['revision'] = previous['revision'] + 1
        temporary = None
        try:
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(result, handle, ensure_ascii=False, allow_nan=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
    return result


def _has_valid_adjacent_pair(curve_a: list, curve_b: list) -> bool:
    if len(curve_a) < 2 or len(curve_a) != len(curve_b):
        return False
    for i in range(1, len(curve_a)):
        if (curve_a[i] is not None and curve_b[i] is not None
                and curve_a[i - 1] is not None and curve_b[i - 1] is not None):
            return True
    return False


def _node_curve_status(node: dict, headers: list[str]) -> str:
    """Return 'priced', 'manual_priceless', or 'invalid_curve'."""
    curve = node.get('curve') or []
    if node.get('manual') and not curve:
        return 'manual_priceless'
    if not headers or len(curve) != len(headers):
        return 'invalid_curve'
    if node.get('curve_headers') is not None and node['curve_headers'] != headers:
        return 'invalid_curve'
    return 'priced'


def _analysis_names(nodes: list[dict]) -> dict[str, str]:
    counts = Counter(n['name'] for n in nodes)
    return {n['id']: n['name'] + (f"〔{n['id'][:8]}〕" if counts[n['name']] > 1 else '') for n in nodes}


_OUT_OF_SCOPE = {
    'transformer': '站内变压器不计入500kV站间价差线路',
    'voltage': '非500kV线路（220kV或待确认）不计入500kV价差分析',
    'absent': '端点在当前电价表中缺失',
    'unmapped': '端点缺少底图标注坐标',
    'unplaced': '端点尚未生成或放置简图坐标',
    'unreviewed': '线路尚未核对确认',
}


def _python_edge_codes(edges, by_id, status, has_base_map):
    seen = set()
    for index, edge in enumerate(edges):
        key = edge_key(edge)
        if key in seen:
            continue
        seen.add(key)
        a, b = by_id[edge['a']], by_id[edge['b']]
        pair = status[edge['a']], status[edge['b']]
        if edge['kind'] != 'line':
            code = 'transformer'
        elif a['voltage'] != 500 or b['voltage'] != 500:
            code = 'voltage'
        elif not a['present'] or not b['present']:
            code = 'absent'
        elif has_base_map and (a.get('map_anchor') is None or b.get('map_anchor') is None):
            code = 'unmapped'
        elif a.get('anchor') is None or b.get('anchor') is None:
            code = 'unplaced'
        elif has_base_map and not edge.get('reviewed'):
            code = 'unreviewed'
        elif 'manual_priceless' in pair:
            code = 'manual_priceless'
        elif 'invalid_curve' in pair:
            code = 'invalid_curve'
        elif not _has_valid_adjacent_pair(a['curve'], b['curve']):
            code = 'no_adjacent_prices'
        else:
            code = 'calculable'
        yield index, code


def _native_scope(nodes, edges, headers, has_base_map):
    # The editor runs this on interactive previews. Starting a process and
    # encoding all node masks costs more than checking them locally.
    if backend_mode() != 'rust':
        return None
    return invoke('sections', 'editor_scope', {
        'base_map': has_base_map, 'count': len(headers),
        'nodes': [
            dict(id=n['id'], present=n['present'], kv500=n['voltage'] == 500,
                 anchored=n.get('anchor') is not None, mapped=n.get('map_anchor') is not None,
                 manual=bool(n.get('manual')),
                 matching_headers=n.get('curve_headers') is None or n['curve_headers'] == headers,
                 points=''.join('0' if v is None else '1' for v in n.get('curve') or []))
            for n in nodes
        ],
        'edges': [dict(a=e['a'], b=e['b'], line=e['kind'] == 'line',
                       reviewed=bool(e.get('reviewed'))) for e in edges],
    })


def _scope_classification(data: dict) -> dict:
    """Keep catalog order, original node/edge objects and shared UI reasons."""
    nodes = data.get('nodes', [])
    edges = data.get('edges', [])
    headers = data.get('headers') or []
    has_base_map = bool(data.get('base_map'))
    by_id = {n['id']: n for n in nodes}
    result = _native_scope(nodes, edges, headers, has_base_map)
    if result is None:
        status = {n['id']: _node_curve_status(n, headers) for n in nodes}
        classified = _python_edge_codes(edges, by_id, status, has_base_map)
    else:
        status = dict(zip(by_id, result['status'], strict=True))
        classified = result['edges']

    topology_edges, calculable_edges, skipped_edges, out_of_scope_edges = [], [], [], []
    connected_ids = set()
    for index, code in classified:
        edge = edges[index]
        a, b = by_id[edge['a']], by_id[edge['b']]
        item = dict(edge_key='|'.join(edge_key(edge)), a_id=edge['a'], b_id=edge['b'],
                    a_name=a['name'], b_name=b['name'])
        if code in _OUT_OF_SCOPE:
            out_of_scope_edges.append(dict(item, kind=edge['kind'], reason=_OUT_OF_SCOPE[code]))
            continue
        topology_edges.append(edge)
        connected_ids.update((edge['a'], edge['b']))
        if code == 'calculable':
            calculable_edges.append(item)
            continue
        if code == 'no_adjacent_prices':
            reason = '两端缺少共同有效的相邻时点电价'
        else:
            label = {'manual_priceless': '手工中转站无电价', 'invalid_curve': '节点缺少有效电价曲线'}[code]
            names = '、'.join(n['name'] for n in (a, b) if status[n['id']] == code)
            reason = f'{label}（{names}）'
        skipped_edges.append(dict(item, code=code, reason=reason))

    connected_nodes = [n for n in nodes if n['id'] in connected_ids]
    return dict(
        eligible_nodes=connected_nodes,
        topology_edges=topology_edges,
        calculable_edges=calculable_edges,
        skipped_edges=skipped_edges,
        out_of_scope_edges=out_of_scope_edges,
        invalid_curve_nodes=[n for n in connected_nodes if status[n['id']] == 'invalid_curve'],
    )


def preflight_check(data: dict, baseline: dict | None = None) -> dict:
    """Read-only unified preflight check shared by UI preview and formal apply."""
    blockers = []
    warnings = []

    try:
        validate_catalog(data)
    except ValueError as exc:
        blockers.append(dict(code='invalid_structure', title='数据结构无效', detail=str(exc), items=[]))
        return dict(
            can_apply=False,
            revision=data.get('revision', 0) if isinstance(data, dict) else 0,
            blockers=blockers,
            warnings=warnings,
            info=dict(eligible_nodes=0, topology_edges=0, calculable_edges=0, skipped_edges=0,
                      out_of_scope_edges=0, skipped_list=[], out_of_scope_list=[]),
            diff=dict(has_baseline=False, label='暂无基线', added_edges=[], removed_edges=[],
                      previous_calculable=None, current_calculable=0),
        )

    headers = data.get('headers') or []
    has_base_map = bool(data.get('base_map'))
    if not headers:
        blockers.append(dict(code='no_prices', title='未导入节点电价表',
                             detail='请先导入 .xlsx 节点电价表，否则无法计算价差。', items=[]))
    if has_base_map and not data.get('schematic_generated'):
        blockers.append(dict(code='schematic_required', title='需要生成或更新简图',
                             detail='底图标注或连接已变更，请先进入“③ 生成简图”生成最新简图。', items=[]))

    pending_500 = [n for n in data['nodes'] if n['present'] and n['pending'] and n['voltage'] == 500]
    if pending_500:
        blockers.append(dict(
            code='pending_500kv',
            title=f'500kV 同站多价格待确认（{len(pending_500)} 个）',
            detail='请先在拓扑编辑器中确认多价格节点对应关系。',
            items=[dict(type='node', id=n['id'], label=n['name'], detail='待确认多价格') for n in pending_500],
        ))

    scope = _scope_classification(data)
    names = _analysis_names(scope['eligible_nodes'])
    illegal_nodes = [n for n in scope['eligible_nodes'] if is_illegal_analysis_name(names[n['id']])]
    if illegal_nodes:
        blockers.append(dict(
            code='illegal_names',
            title=f'分析范围内存在非法节点名称（{len(illegal_nodes)} 个）',
            detail='用于分析的节点名称不能包含连字符、逗号、顿号、冒号、换行或以 # 开头。',
            items=[dict(type='node', id=n['id'], label=n['name'], detail='名称含非法字符') for n in illegal_nodes],
        ))

    if headers and scope['invalid_curve_nodes']:
        blockers.append(dict(
            code='invalid_curves',
            title=f'常规节点或手工站电价曲线异常（{len(scope["invalid_curve_nodes"])} 个）',
            detail='分析范围内的普通节点缺少完整电价曲线，或手工站存在残缺曲线。',
            items=[dict(type='node', id=n['id'], label=n['name'],
                        detail='手工站残缺曲线' if n.get('manual') else '缺少本次电价曲线')
                   for n in scope['invalid_curve_nodes']],
        ))

    if len(scope['calculable_edges']) == 0:
        detail = '当前没有可计算价差的 500kV 站间线路。'
        if scope['skipped_edges']:
            detail += f'（进入分析拓扑的 {len(scope["topology_edges"])} 条线路均因缺价或无有效相邻时点被跳过，不会自动跨越无价中转站推导线路。）'
        blockers.append(dict(
            code='zero_calculable_edges',
            title='可计算线路为零',
            detail=detail,
            items=[dict(type='edge', id=item['edge_key'], label=f"{item['a_name']} — {item['b_name']}",
                        detail=item['reason']) for item in scope['skipped_edges']],
        ))

    # --- Warnings ---
    manual_skipped = [item for item in scope['skipped_edges'] if item['code'] == 'manual_priceless']
    if manual_skipped:
        warnings.append(dict(
            code='manual_priceless_skipped',
            title=f'部分线路因手工中转站无电价被跳过（{len(manual_skipped)} 条）',
            detail='这些线路保留在拓扑展示中，但不参与价差计算，也不会补零或跨站推导。',
            items=[dict(type='edge', id=item['edge_key'], label=f"{item['a_name']} — {item['b_name']}",
                        detail=item['reason']) for item in manual_skipped],
        ))

    # Isolated present 500kV stations
    edge_endpoints = {e[k] for e in data['edges'] for k in ('a', 'b')}
    isolated = [n for n in data['nodes'] if n['present'] and n['voltage'] == 500 and n['id'] not in edge_endpoints]
    if isolated:
        warnings.append(dict(
            code='isolated_stations',
            title=f'孤立 500kV 站点（{len(isolated)} 个）',
            detail='以下 500kV 站点尚未连接任何线路。',
            items=[dict(type='node', id=n['id'], label=n['name'], detail='无连接线路') for n in isolated],
        ))

    # Suspected duplicate stations (same station+voltage, non-pending, multiple present nodes)
    by_station_voltage = defaultdict(list)
    for n in data['nodes']:
        if n['present']:
            by_station_voltage[(n['station'], n['voltage'])].append(n)
    suspected_dups = [
        n for group in by_station_voltage.values()
        if len(group) > 1 and any(item.get('manual') for item in group)
        for n in group
    ]
    if suspected_dups:
        warnings.append(dict(
            code='suspected_duplicates',
            title=f'疑似重复站点（{len(suspected_dups)} 个）',
            detail='同一站名和电压下同时存在手工站与其他节点，请核对是否需要合并。',
            items=[dict(type='node', id=n['id'], label=n['name'],
                        detail='手工中转站' if n.get('manual') else '电价节点') for n in suspected_dups],
        ))

    # Unmarked present stations
    unmarked_nodes = [
        n for n in data['nodes']
        if n['present'] and (n.get('map_anchor') is None if has_base_map else n.get('anchor') is None)
    ]
    if unmarked_nodes:
        warnings.append(dict(
            code='unmarked_nodes',
            title=f'待标注站点（{len(unmarked_nodes)} 个）',
            detail='未完成坐标标注的站点不会进入分析拓扑。',
            items=[dict(type='node', id=n['id'], label=n['name'],
                        detail='未标注底图坐标' if has_base_map else '未入图') for n in unmarked_nodes],
        ))

    # Unreviewed edges (when base_map exists)
    if has_base_map:
        by_id = {n['id']: n for n in data['nodes']}
        unreviewed_edges = [e for e in data['edges'] if not e.get('reviewed')]
        if unreviewed_edges:
            warnings.append(dict(
                code='unreviewed_edges',
                title=f'未核对连接（{len(unreviewed_edges)} 条）',
                detail='未核对确认的连接不会进入生成简图与分析。',
                items=[dict(type='edge', id='|'.join(edge_key(e)),
                            label=f"{by_id[e['a']]['name']} — {by_id[e['b']]['name']}",
                            detail='待核对') for e in unreviewed_edges],
            ))

    # Unknown voltage
    unknown_voltage = [n for n in data['nodes'] if n['present'] and n['voltage'] is None]
    if unknown_voltage:
        warnings.append(dict(
            code='unknown_voltage',
            title=f'电压待确认站点（{len(unknown_voltage)} 个）',
            detail='电压未定节点不能直接确认连接，也不会计入 500kV 分析。',
            items=[dict(type='node', id=n['id'], label=n['name'], detail='电压待确认') for n in unknown_voltage],
        ))

    # --- Baseline Diff ---
    diff = dict(has_baseline=False, label='暂无基线', added_edges=[], removed_edges=[],
                previous_calculable=None, current_calculable=len(scope['calculable_edges']))
    if baseline is not None:
        try:
            validate_catalog(baseline)
            base_scope = _scope_classification(baseline)
            curr_map = {item['edge_key']: item for item in scope['calculable_edges']}
            prev_map = {item['edge_key']: item for item in base_scope['calculable_edges']}
            added_keys = sorted(set(curr_map) - set(prev_map))
            removed_keys = sorted(set(prev_map) - set(curr_map))
            diff = dict(
                has_baseline=True,
                label=f'对比上次应用（{len(prev_map)} → {len(curr_map)} 条可计算）',
                added_edges=[curr_map[k] for k in added_keys],
                removed_edges=[prev_map[k] for k in removed_keys],
                previous_calculable=len(prev_map),
                current_calculable=len(curr_map),
            )
            if len(curr_map) < len(prev_map) or removed_keys:
                warnings.append(dict(
                    code='calculable_edges_reduced',
                    title=f'可计算线路减少（移除 {len(removed_keys)} 条，净变化 {len(curr_map) - len(prev_map):+d} 条）',
                    detail='请确认减少的线路是否为预期调整。',
                    items=[dict(type='edge', id=item['edge_key'],
                                label=f"{item['a_name']} — {item['b_name']}",
                                detail='较上次应用减少') for item in diff['removed_edges']],
                ))
        except ValueError:
            pass

    return dict(
        can_apply=len(blockers) == 0,
        revision=data['revision'],
        blockers=blockers,
        warnings=warnings,
        info=dict(
            eligible_nodes=len(scope['eligible_nodes']),
            topology_edges=len(scope['topology_edges']),
            calculable_edges=len(scope['calculable_edges']),
            skipped_edges=len(scope['skipped_edges']),
            out_of_scope_edges=len(scope['out_of_scope_edges']),
            skipped_list=scope['skipped_edges'],
            out_of_scope_list=scope['out_of_scope_edges'],
        ),
        diff=diff,
    )


def analysis_selection(data: dict) -> tuple[list[dict], list[dict]]:
    validate_catalog(data)
    if data.get('base_map') and not data.get('schematic_generated'):
        raise ValueError('请先核对连接并生成简图，再应用到分析')
    if any(n['present'] and n['pending'] and n['voltage'] == 500 for n in data['nodes']):
        raise ValueError('500kV同站多价格仍有待确认节点，请先在拓扑编辑器中处理')
    scope = _scope_classification(data)
    if not scope['topology_edges']:
        raise ValueError('至少需要一条两端已定位、有效的500kV站间线路')
    return scope['eligible_nodes'], scope['topology_edges']


def materialize_analysis(data: dict, directory: Path, *, collect_prices: list | None = None,
                         export_prices: Path | None = None) -> tuple[Path, Path, Path]:
    """Adapt the editor snapshot to the existing Markdown/XLSX/map pipeline."""
    from openpyxl import Workbook
    nodes, edges = analysis_selection(data)
    if not data['headers']:
        raise ValueError('请先导入节点电价表')
    scope = _scope_classification(data)
    if not scope['calculable_edges']:
        raise ValueError('当前没有可计算价差的500kV线路，请补齐电价或至少保留一条两端均有价的500kV线路')
    directory.mkdir(parents=True, exist_ok=True)
    names = _analysis_names(nodes)
    if any(is_illegal_analysis_name(value) for value in names.values()):
        raise ValueError('用于分析的节点名称不能包含连字符、逗号、顿号、冒号或换行')
    topology = directory / '编辑拓扑.md'
    topology.write_text('# 编辑拓扑\n\n## 1. 节点分区\n\n### 人工编辑\n' +
                        '、'.join(names.values()) + '\n\n## 2. 已确认的接线拓扑\n\n### 人工编辑\n' +
                        '\n'.join(names[e['a']]+'-'+names[e['b']] for e in edges) + '\n', encoding='utf-8')
    rows = [['节点名称', '数据项', *data['headers']]]
    for n in nodes:
        status = _node_curve_status(n, data['headers'])
        if status == 'manual_priceless':
            # Unpriced manual transit stations stay in topology/positions but are skipped in price export (never zero-filled).
            continue
        if status != 'priced':
            raise ValueError('所选节点缺少本次电价曲线，请重新导入电价表')
        rows.append([names[n['id']], '节点电价', *n['curve']])
    prices = export_prices if export_prices is not None else directory / '编辑拓扑电价.xlsx'
    if collect_prices is not None:
        collect_prices.extend(rows)
    if collect_prices is None or export_prices is not None:
        from shared.common.storage import save_office_atomic
        workbook = Workbook()
        try:
            sheet = workbook.active
            sheet.title = '500kV节点电价'
            for row in rows:
                sheet.append(row)
                sheet.cell(sheet.max_row, 1).data_type = 's'
            save_office_atomic(workbook, prices)
        finally:
            workbook.close()
    positions = directory / 'data/500kv_node_positions.json'
    positions.parent.mkdir(exist_ok=True)
    positions.write_text(json.dumps(dict(image=data['image'], nodes=[
        dict(name=names[n['id']], anchor=n['anchor'], status='verified', city=n.get('city', '')) for n in nodes
    ]), ensure_ascii=False), encoding='utf-8')
    return topology, prices, positions
