"""Non-destructive, tiled station prelabels; candidates never become analysis anchors."""
from __future__ import annotations

from copy import deepcopy
from collections import Counter
from functools import lru_cache
from io import BytesIO
import json
import math
import os
import re
from pathlib import Path
import subprocess
import tempfile

from PIL import Image, ImageOps
from shared.section import basemap as maps
from shared.section import topology as model
from shared.section.annotation_geometry import match_text_batch, detect_circle_candidates, name_variants, levenshtein, rectangle_distance
from shared.common.storage import WORKSPACE_ROOT, data_path
from shared.native.domain import backend_mode, invoke, with_native_session
from shared.native.excel import native_session_ready

DEFAULT_OCR_ENGINE = 'ppocrv6'
GRADING_RULE_VERSION = 'v1-conservative'
BATCH_VERIFIED_SYMBOL_KINDS = ('circle',)
HIGH_CONFIDENCE_MIN_MATCH_SCORE = 0.95
HIGH_CONFIDENCE_MIN_CIRCLE_SCORE = 0.85
HIGH_CONFIDENCE_MIN_CIRCLE_MARGIN = 0.08


def validate_prelabel_limit(limit) -> int | None:
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError('初标数量须为正整数或 null（全部未标注）')
    return limit


def grade_candidate_row(row: dict, *, voltage: int | None, ambiguous: bool = False) -> tuple[str, str]:
    """Classify a prelabel candidate conservatively; missing warning is never a safety signal."""
    if row.get('ocr_conflict'):
        return 'conflict', '多次 OCR 站名冲突，需人工定位'
    if ambiguous:
        return 'conflict', '同名多位置或跨电压歧义，需人工定位'
    if row.get('vision_status') == '不一致':
        return 'conflict', '视觉复核结果不一致，需人工定位'
    if row.get('competing_labels'):
        return 'conflict', '邻近存在其他站名归属竞争，需人工定位'
    if row.get('facility_symbol_conflict'):
        return 'conflict', '站名与设施图符类型冲突，需人工定位'
    if row.get('partial_symbol_conflicts'):
        return 'conflict', '邻近存在未拟合局部符号冲突，需人工定位'
    if row.get('warning'):
        return 'conflict', str(row['warning'])
    if not row.get('point'):
        return 'unmatched', str(row.get('reason') or '未识别到可用候选')
    if voltage not in (500, 220):
        return 'review_required', '电压未明确，仅支持人工快审'
    if row.get('vision_status') != '已复核':
        return 'review_required', '未经视觉复核，首版保守仅支持人工快审'
    symbol_kind = row.get('symbol_kind', 'circle')
    if symbol_kind not in BATCH_VERIFIED_SYMBOL_KINDS:
        return 'review_required', f'图符类型 {symbol_kind} 未经批量验证，仅支持人工快审'
    if not row.get('circle_refined'):
        return 'review_required', '圆周精定位证据不足，需人工复核'
    if float(row.get('match_score') or 0) < HIGH_CONFIDENCE_MIN_MATCH_SCORE:
        return 'review_required', '站名匹配分未达高可信阈值，需人工复核'
    if float(row.get('circle_score') or 0) < HIGH_CONFIDENCE_MIN_CIRCLE_SCORE:
        return 'review_required', '符号定位分未达高可信阈值，需人工复核'
    if float(row.get('circle_margin') or 0) < HIGH_CONFIDENCE_MIN_CIRCLE_MARGIN:
        return 'review_required', '候选符号区分度不足，需人工复核'
    return 'high_confidence', '站名唯一、电压明确、圆点精定位且视觉复核一致'


def grade_stored_candidate(node: dict) -> tuple[str, str]:
    """Re-verify a stored map_candidate on a node before allowing batch confirmation."""
    candidate = node.get('map_candidate')
    if not isinstance(candidate, dict):
        return 'unmatched', '缺少待核对初标候选'
    if candidate.get('rule_version') != GRADING_RULE_VERSION:
        return 'review_required', '旧版候选缺少当前规则版本证据，仅支持人工快审'
    return grade_candidate_row(candidate, voltage=node.get('voltage'), ambiguous=False)


def batch_confirm_high_confidence(data: dict, group_keys: list[tuple[str, int]] | None = None) -> dict:
    """Atomically promote verified high-confidence candidate groups; fails without partial writes."""
    model.validate_catalog(data)
    if not data.get('base_map'):
        raise ValueError('请先导入底图')
    by_group = {}
    for n in data['nodes']:
        if n['present'] and not n.get('map_anchor') and n.get('map_candidate'):
            by_group.setdefault((n['station'], n['voltage']), []).append(n)

    if group_keys is not None:
        normalized = []
        for item in group_keys:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError('批量确认分组参数无效')
            normalized.append((item[0], item[1]))
        target_keys = list(dict.fromkeys(normalized))
    else:
        target_keys = sorted(by_group.keys(), key=lambda g: (str(g[0]), g[1] or 0))

    if not target_keys:
        raise ValueError('当前筛选范围内没有可批量确认的高可信站点')

    approved = []
    excluded = []
    for g in target_keys:
        nodes = by_group.get(g)
        if not nodes:
            if group_keys is not None:
                raise ValueError(f'站点「{g[0]}」已标注或无待核对候选，已取消本次批量确认')
            continue
        grades = [grade_stored_candidate(n) for n in nodes]
        if any(grade != 'high_confidence' for grade, _ in grades):
            reason = next(r for gr, r in grades if gr != 'high_confidence')
            if group_keys is not None:
                raise ValueError(f'站点「{g[0]}」未通过高可信复核（{reason}），已取消本次批量确认')
            excluded.append(dict(station=g[0], voltage=g[1], reason=reason))
            continue
        approved.append(g)

    if not approved:
        raise ValueError('没有通过高可信校验的站点可供批量确认')

    result = deepcopy(data)
    approved_set = set(approved)
    confirmed_nodes = 0
    for n in result['nodes']:
        if n['present'] and (n['station'], n['voltage']) in approved_set and not n.get('map_anchor') and n.get('map_candidate'):
            n['map_anchor'] = deepcopy(n['map_candidate']['point'])
            del n['map_candidate']
            confirmed_nodes += 1
    result['schematic_generated'] = False
    model.validate_catalog(result)
    return dict(
        data=result,
        confirmed_groups=len(approved),
        confirmed_nodes=confirmed_nodes,
        excluded=excluded,
        rule_version=GRADING_RULE_VERSION,
    )


def tiles(width, height, size=1500, overlap=300):
    """Integer origins, full resolution, overlapping right/bottom edge tiles."""
    def starts(length):
        return sorted(set([*range(0, max(1, length-size+1), size-overlap), max(0, length-size)]))
    return [(x, y, min(x+size, width), min(y+size, height)) for y in starts(height) for x in starts(width)]


def _bounds(record):
    return [record['box'][k] for k in ('x', 'y', 'width', 'height')]


def _detections(records):
    return [dict(text=r['text'], bounds=_bounds(r)) for r in records]


def _dedup_owners(records):
    mode = backend_mode()
    threshold = 200_000 if native_session_ready() else 1_000_000
    if mode == 'rust' or (mode == 'auto' and len(records) >= 400 and
            sum(n*n for n in Counter(r['text'] for r in records).values()) >= threshold):
        native = invoke('sections', 'ocr_deduplicate', dict(records=_detections(records)))
        if native is not None and not native.get('boundary'):
            yield from native['owners']
            return
    by_text = {}
    for i, r in enumerate(records):
        b = r['box']; x, y = b['x']+b['width']/2, b['y']+b['height']/2
        bucket = by_text.setdefault(r['text'], [])
        for j in bucket:
            o = records[j]
            if math.hypot(x-o['box']['x']-o['box']['width']/2, y-o['box']['y']-o['box']['height']/2) < 30:
                yield j
                break
        else:
            bucket.append(i)
            yield i


def deduplicate(records):
    ordered = sorted(records, key=lambda r: (not r.get('pre_recrop', False), -r['confidence']))
    if len(ordered) < 2:
        return ordered
    result = []
    for i, owner in enumerate(_dedup_owners(ordered)):
        r = ordered[i]
        if owner != i:
            existing = ordered[owner]
            existing.setdefault('views', []).extend(v for v in r.get('views', []) if v not in existing.get('views', []))
            existing.setdefault('view_disagreements', []).extend(d for d in r.get('view_disagreements', []) if d not in existing.get('view_disagreements', []))
            existing['ocr_conflict'] = existing.get('ocr_conflict', False) or r.get('ocr_conflict', False)
            continue
        result.append(r)
    return result


OCR_RECIPE = 'native1500-edge-budget-v8'
UPGRADABLE_OCR_RECIPES = {'native1500-retry2x-spatial-labels-v7', 'native1500-baseline', 'native1500-retry2x-v2', 'native1500-retry2x-native-proposals-v3', 'native1500-retry2x-native-token-proposals-v4', 'native1500-retry2x-native-label-proposals-v5', 'native1500-retry2x-native-label-boundaries-v6'}
ALGORITHM_VERSION = 'station-ownership-edge-evidence-v13-location-groups'


def _disagreement_pairs(records, start):
    """Compare recrops with all views, retaining both directions for two recrops."""
    count = (len(records) - start) * len(records)
    mode = backend_mode()
    pairs = None
    if count and (mode == 'rust' or (mode == 'auto' and count >= 200_000)):
        pairs = invoke('sections', 'ocr_disagreements', dict(
            start=start,
            records=_detections(records),
        ))
    if pairs is not None:
        candidates = ((records[i], (records[j] for j in indices)) for i, indices in pairs)
    else:
        candidates = ((a, records) for a in records[start:])
    for a, nearby in candidates:
        b = a['box']
        cx, cy = b['x'] + b['width']/2, b['y'] + b['height']/2
        for other in nearby:
            if other['text'] == a['text']:
                continue
            c = other['box']
            if math.hypot(cx - c['x'] - c['width']/2, cy - c['y'] - c['height']/2) < 30:
                yield a, other


def edge_supplement(image, records, read_detection, *, margin=100, budget=12, size=1500, station_names=()):
    """Reuse complete neighboring views before bounded lossless re-detection.

    Legacy provenance is geometric inference only. Geometry/symbol detection uses
    the full image, so symbol ownership never triggers repeated OCR by itself.
    """
    records = deepcopy(records)
    for record in records:
        record['pre_recrop'] = True
    bounds_list = tiles(*image.size, size=size)
    proposals = []; used = {}; calls = 0
    def contains(bounds, box, padding=0):
        l,t,r,b = bounds
        return l <= box['x']-padding and t <= box['y']-padding and r >= box['x']+box['width']+padding and b >= box['y']+box['height']+padding
    for record in sorted(records, key=lambda r: not bool(re.search(r'[\u4e00-\u9fff]{2}', r['text']))):
        box = record['box']
        if not record.get('views'):
            record['views'] = [dict(id=f'tile:{i}', bounds=list(bounds), scale=1,
                                    provenance='inferred-legacy-containment')
                               for i,bounds in enumerate(bounds_list) if contains(bounds,box)]
        risks = []
        for view in record['views']:
            l,t,r,b = view['bounds']
            distances = [box['x']-l,box['y']-t,r-box['x']-box['width'],b-box['y']-box['height']]
            if min(distances) <= margin:
                risks.append(view)
        if not risks:
            continue
        proposal = dict(record_id=record.get('id'),text=record['text'],box=deepcopy(box),
                        original_views=deepcopy(risks),reason='100px边缘风险（不等于已截断）',views=[])
        proposals.append(proposal)
        # Include a local symbol and wire context; no information beyond the map exists.
        context = 120
        if (box['x'] < context or box['y'] < context or
            box['x']+box['width'] > image.width-context or box['y']+box['height'] > image.height-context):
            proposal.update(status='physical-image-edge',reason='原图边缘上下文不足；补裁无法恢复图外信息')
            continue
        reusable = [dict(id=f'tile:{i}',bounds=list(b),scale=1) for i,b in enumerate(bounds_list) if contains(b,box,context)]
        if reusable:
            proposal.update(status='reused-neighbor',views=reusable[:1])
            continue
        shared = next((bounds for bounds in used if contains(bounds,box,context)), None)
        if shared is not None:
            proposal.update(status='reused-recrop',views=[dict(bounds=list(shared),scale=1)])
            continue
        cx,cy=box['x']+box['width']/2,box['y']+box['height']/2
        l=max(0,min(image.width-size,int(cx-size/2)));t=max(0,min(image.height-size,int(cy-size/2)))
        bounds=(l,t,min(image.width,l+size),min(image.height,t+size))
        if bounds not in used:
            if calls >= budget:
                proposal.update(status='budget-exhausted',reason='补裁总预算耗尽，保持未决')
                continue
            calls += 1
            used[bounds] = []
            for item in read_detection(image.crop(bounds).convert('RGB')):
                item=deepcopy(item); b=item['box']
                item['box']=dict(x=l+b['x'],y=t+b['y'],width=b['width'],height=b['height'])
                item.update(category='node',views=[dict(id=f'edge:{calls}',bounds=list(bounds),scale=1,provenance='actual-inference',text=item['text'],confidence=item['confidence'],box=deepcopy(item['box']))])
                used[bounds].append(item)
        proposal.update(status='centered-recrop',views=[dict(bounds=list(bounds),scale=1)])
    additions=[r for values in used.values() for r in values]
    # Preserve different strings at the same pixels, and make the ambiguity explicit.
    combined=records+additions
    for a, other in _disagreement_pairs(combined, len(records)):
        # Fragments/substrings remain evidence, not rival facility names.
        disagreement = dict(text=a['text'], other_text=other['text'],
                            box=deepcopy(a['box']), other_box=deepcopy(other['box']))
        for target in (a, other):
            if disagreement not in target.setdefault('view_disagreements', []):
                target['view_disagreements'].append(disagreement)
        own_hits = vocabulary_hits(a['text'], station_names)
        other_hits = vocabulary_hits(other['text'], station_names)
        if own_hits and other_hits and own_hits != other_hits:
            a['ocr_conflict'] = other['ocr_conflict'] = True
    combined=deduplicate(combined)
    audit=dict(margin_px=margin,context_px=120,budget=budget,max_views_per_region=3,
               actual_detection_calls=calls,proposals=proposals,
               legacy_provenance_inferred=any(v.get('provenance','').startswith('inferred') for r in records for v in r.get('views',[])),
               symbol_scope='full-original-image; no symbol tile truncation',
               second_direction_calls=0)
    if combined:
        combined[0]['edge_audit']=audit
    return combined


_OWNERSHIP_LIMIT = 400


def _ownership_index(sources, labels):
    mode = backend_mode()
    threshold = 25_000 if native_session_ready() else 200_000
    if not sources or not labels or mode == 'python' or (
            mode == 'auto' and len(sources) * len(labels) < threshold):
        return {}
    rows = invoke('sections', 'ocr_ownership', dict(
        sources=[_bounds(r) for r in sources], labels=[_bounds(r) for _, r in labels],
        limit=_OWNERSHIP_LIMIT + 1,
    ))
    if rows is None:
        return {}
    return {id(r): [labels[i] for i in indices] for r, indices in zip(sources, rows, strict=True)}


def competing_labels(chosen, record, station, labels, *, index=None):
    """Comparable nearby station labels make automatic circle ownership unsafe.

    This is an abstention signal, not a voltage or nearest-label classifier.
    Never switch to a lower-ranked circle after finding competing evidence.
    """
    own_distance = rectangle_distance(chosen['x'], chosen['y'], record['box'])
    tolerance = chosen.get('radius', 30) * .25
    if index and 2 * own_distance + tolerance <= _OWNERSHIP_LIMIT:
        labels = index.get(id(record), labels)
    competitors = []
    variants = name_variants(station)
    for name, other in labels:
        if name == station or other['id'] == record['id']:
            continue
        distance = rectangle_distance(chosen['x'], chosen['y'], other['box'])
        if distance <= own_distance + tolerance and not name_variants(name) & variants:
            competitors.append(dict(station=name, record_id=other['id'], distance=round(distance, 2)))
    return sorted(competitors, key=lambda item: (item['distance'], item['station'], item['record_id']))


def partial_symbol_conflicts(chosen, circles):
    """A strong nearby partial ring contradicts assignment to a distant full ring.

    Partial fits lack a trustworthy center. Preserve them as semantic-review
    evidence, rather than silently replacing the station with a neighbor.
    """
    if not chosen.get('refined') or 'label_distance' not in chosen:
        return []
    return [c for c in circles if c.get('refined') is False
            and c.get('edge_support', 0) >= .75 and c.get('dark_ring_coverage', 0) >= .7
            and c.get('label_distance', float('inf')) + chosen['radius'] < chosen['label_distance']]


def factory_generator_candidate(station, record, circles, labels):
    """Resolve a contested nearest node only with an unopposed generator glyph.

    This is a narrow diagram-specific proposal, never an inference of voltage.
    Two nearby generators or any equally near station label remain unresolved.
    """
    if not station.endswith('厂'):
        return None
    generators = [c for c in circles if c.get('generator_glyph', {}).get('kind') == 'sine-generator'
                  and c.get('refined') and c.get('dark_ring_coverage', 0) >= .9
                  and c.get('label_distance', float('inf')) < 90]
    if len(generators) != 1:
        return None
    candidate = generators[0]
    if competing_labels(candidate, record, station, labels) or partial_symbol_conflicts(candidate, circles):
        return None
    return candidate


def optional_runtime():
    configured = os.environ.get('TOPOLOGY_OCR_PYTHON')
    if configured:
        return Path(configured).expanduser()
    candidates = [
        WORKSPACE_ROOT / 'modules/analysis/section_analysis/local_data/模型环境/ppocr/Scripts/python.exe',
        WORKSPACE_ROOT / 'modules/analysis/section_analysis/local_data/模型环境/ppocr/bin/python',
    ]
    for local in candidates:
        found = next((path for path in (data_path(local), local) if path.is_file()), None)
        if found is not None:
            return found
    return None


def external_recognize(image, station_names, enhanced, base_records=None, edge_only=False):
    """Run the same implementation in an explicitly configured optional environment."""
    from shared.common.platform import hidden_process_options
    runtime = optional_runtime()
    if runtime is None or not runtime.is_file():
        raise ValueError('TOPOLOGY_OCR_PYTHON 指向的解释器不存在')
    with tempfile.TemporaryDirectory(prefix='topology-ppocr-') as folder:
        root = Path(folder)
        image.save(root/'image.png')
        request = dict(image=str(root/'image.png'), station_names=list(station_names), enhanced=enhanced, base_records=base_records, edge_only=edge_only)
        (root/'request.json').write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
        env = dict(os.environ); env.pop('TOPOLOGY_OCR_PYTHON', None)
        # Source-debug launchers may set these for their bundled interpreter.
        # The optional environment must load its own standard library/dependencies.
        env.pop('PYTHONHOME', None); env.pop('PYTHONPATH', None)
        try:
            subprocess.run([str(runtime), '-m', 'shared.section.prelabel',
                            str(root/'request.json'), str(root/'result.json')], cwd=WORKSPACE_ROOT,
                           env=env, check=True, capture_output=True, timeout=1800,
                           **hidden_process_options())
        except subprocess.CalledProcessError as exc:
            raise ValueError(f'独立PP-OCRv6环境执行失败（退出码 {exc.returncode}），未更新草稿；请用该解释器运行小样命令检查首条异常') from None
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError('独立PP-OCRv6环境无法启动或运行超时，未更新草稿') from None
        return json.loads((root/'result.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=32)
def _variant_index(names):
    index = {}
    for name in names:
        for variant in name_variants(name):
            index.setdefault(variant, set()).add(name)
    return index


def _hits_from_index(index, text):
    return set().union(*(index.get(v, set()) for v in name_variants(text, ocr=True)))


def vocabulary_hits(text, station_names):
    return _hits_from_index(_variant_index(tuple(station_names)), text)


def _near_matches(variants, queries):
    if not queries or not variants:
        return [False] * len(queries)
    result = invoke('sections', 'ocr_near_matches', {
        'variants': list(variants), 'queries': [list(query) for query in queries],
    })
    if result is not None:
        return result
    return [
        any(len(v) >= 3 and len(w) >= 3 and abs(len(v) - len(w)) <= 1
            and levenshtein(v, w) == 1 for v in query for w in variants)
        for query in queries
    ]


def retry_difficult(image, records, station_names, read_crop, limit=120):
    """Retain raw OCR; alternatives are evidence, never forced vocabulary corrections."""
    names = tuple(sorted(set(station_names)))
    index = _variant_index(names)
    # Batch distinct unmatched labels. Exact matches take precedence over edits.
    hits_by_text = {}
    unmatched = {}
    for record in records:
        text = record['text']
        if text in hits_by_text:
            continue
        variants = name_variants(text, ocr=True)
        hits_by_text[text] = set().union(*(index.get(v, set()) for v in variants))
        if not hits_by_text[text]:
            unmatched[text] = variants
    near = dict(zip(unmatched, _near_matches(index, unmatched.values()), strict=True))
    retried = 0
    for record in records:
        text = record['text']
        hits = hits_by_text[text]
        if not (near.get(text) or hits and record['confidence'] < .92) or retried >= limit:
            continue
        b = record['box']
        bounds = (max(0, int(b['x'])-6), max(0, int(b['y'])-6),
                  min(image.width, math.ceil(b['x']+b['width'])+6),
                  min(image.height, math.ceil(b['y']+b['height'])+6))
        crop = image.crop(bounds)
        crop = crop.resize((crop.width*2, crop.height*2), Image.Resampling.LANCZOS)
        alternatives = []
        for treatment, view in (('color2x', crop), ('gray2x', ImageOps.autocontrast(ImageOps.grayscale(crop)).convert('RGB'))):
            for value, score in read_crop(view):
                if value:
                    alternatives.append(dict(text=value, confidence=float(score), treatment=treatment))
        record['alternatives'] = alternatives
        evidence = [hits] + [vocabulary_hits(a['text'], names) for a in alternatives]
        all_hits = set().union(*evidence)
        record['ocr_conflict'] = len(all_hits) > 1
        record['ocr_retried'] = True
        # A correction must be independently reproduced by both treatments.
        agreed = set.intersection(*(set().union(*(vocabulary_hits(a['text'], names)
                  for a in alternatives if a['treatment'] == t and a['confidence'] >= .9))
                  for t in ('color2x', 'gray2x')))
        record['retry_agreed'] = len(agreed) == 1 and not record['ocr_conflict']
        retried += 1
    return records


def recover_text_proposals(image, records, station_names, proposals, read_crop, limit=120, *, proposal_engine='ppocr-detection', min_proposal_confidence=.9):
    """Use secondary boxes only after PP-OCR independently reads the exact name twice."""
    names = sorted(set(station_names))
    found = set()
    for r in records:
        if (r.get('ocr_conflict') or r.get('status') in ('ignored', 'omission')
                or r.get('ocr_retried') and not r.get('retry_agreed')
                or r.get('confidence', 0) < .8):
            continue
        found.update(vocabulary_hits(r['text'], names))
        if r.get('retry_agreed'):
            for a in r.get('alternatives', []):
                found.update(vocabulary_hits(a['text'], names))
    missing = set(names)-found
    added = []
    attempts = 0
    for proposal in sorted(proposals, key=lambda p: -p['confidence']):
        hits = vocabulary_hits(proposal['text'], names)
        if proposal['confidence'] < min_proposal_confidence or len(hits) != 1 or not hits & missing:
            continue
        if attempts >= limit:
            break
        attempts += 1
        b = proposal['box']
        bounds = (max(0, int(b['x'])-6), max(0, int(b['y'])-6),
                  min(image.width, math.ceil(b['x']+b['width'])+6),
                  min(image.height, math.ceil(b['y']+b['height'])+6))
        regions = [('padded', bounds)]
        # Character widths only propose bounded pixel regions. They never
        # supply replacement text. A failed merged-token read can include a
        # neighboring line number even with six pixels of usual padding.
        unit = proposal.get('boundary_unit')
        if unit:
            for offset in (0, .12, -.12):
                left = max(0, int(b['x']+offset*unit))
                right = min(image.width, math.ceil(b['x']+b['width']+offset*unit))
                regions.append((f'boundary:{offset}', (left, bounds[1], right, bounds[3])))
        alternatives = []
        for variant, region in regions:
            crop = image.crop(region)
            if not crop.width or not crop.height:
                continue
            crop = crop.resize((crop.width*2, crop.height*2), Image.Resampling.LANCZOS)
            votes = []
            conflicting_read = False
            for treatment, view in (('color2x', crop), ('gray2x', ImageOps.autocontrast(ImageOps.grayscale(crop)).convert('RGB'))):
                accepted = {}
                for value, score in read_crop(view):
                    alternatives.append(dict(text=value, confidence=float(score), treatment=treatment,
                                             crop_variant=variant, crop_bounds=region))
                    read_hits = vocabulary_hits(value, names)
                    if score >= .9 and read_hits and read_hits != hits:
                        conflicting_read = True
                    if score >= .9 and read_hits == hits:
                        accepted[value] = float(score)
                votes.append(accepted)
            if conflicting_read:
                break
            agreed = set(votes[0]) & set(votes[1])
            if len(agreed) != 1:
                continue
            text = agreed.pop()
            added.append(dict(text=text, confidence=min(v[text] for v in votes), box=deepcopy(b),
                              category='node', ocr_recovered=True, proposal_engine=proposal_engine,
                              proposal_text=proposal['text'], source_record_id=proposal.get('source_record_id'), alternatives=alternatives,
                              proposal_source=deepcopy(proposal.get('proposal_source')),
                              crop_variant=variant, crop_bounds=region,
                              ocr_retried=True, retry_agreed=True, ocr_conflict=False))
            break
    return records+added


def merged_label_proposals(records, station_names, *, min_confidence=.9):
    """Propose crops at explicit token boundaries, never a fuzzy name edit.

    A merged box may contain numeric bus graphics or adjacent labels. Estimated
    character widths propose a region only; independent image reads must confirm
    its text before it can participate in name matching or circle association.
    """
    proposals = []
    index = _variant_index(tuple(station_names))
    def hits(value):
        return _hits_from_index(index, value)
    for record in records:
        raw = record['text']
        if record.get('confidence', 0) < min_confidence or record.get('status') in ('ignored', 'omission'):
            continue
        spans = {(m.start(), m.end(), m.group(), 'bus')
                 for m in re.finditer(r'[\u4e00-\u9fff]{2,8}[ABY]{1,2}(?:电厂|厂|站)?', raw)}
        spans.update((m.start(), m.end(), m.group(), 'numeric')
                     for m in re.finditer(r'[\u4e00-\u9fff]{2,8}(?=\d)', raw))
        spans.update((m.start(), m.end(), m.group(), 'letter-number')
                     for m in re.finditer(r'[\u4e00-\u9fff]{2,8}(?=[A-Z]\d)', raw))
        # Split a Chinese-only merged box only when both halves independently
        # identify catalog stations and the whole is not an established name.
        if not hits(raw):
            for block in re.finditer(r'[\u4e00-\u9fff]{4,16}',raw):
                value=block.group()
                if hits(value):
                    continue
                for split in range(2,len(value)-1):
                    if len(hits(value[:split])) == len(hits(value[split:])) == 1:
                        start=block.start()
                        spans.update(((start,start+split,value[:split],'paired-names'),
                                      (start+split,block.end(),value[split:],'paired-names')))
        for begin, finish, token, kind in sorted(spans):
            if len(hits(token)) != 1 or (begin, finish) == (0, len(raw)):
                continue
            b = record['box']
            weights = [1.0 if '\u4e00' <= c <= '\u9fff' else .6 for c in raw]
            total = sum(weights)
            start = sum(weights[:begin])/total
            end = sum(weights[:finish])/total
            # Two treatments of the source pixels must agree; the estimated
            # token box itself is never a station coordinate.
            box = dict(x=b['x']+b['width']*start, y=b['y'],
                       width=b['width']*(end-start), height=b['height'])
            boxes = [box]
            if kind == 'numeric' and b['height'] > b['width']/total*1.25:
                narrow = dict(box, height=b['width']/total*1.25)
                boxes.insert(0, narrow)
            for proposed in boxes:
                proposals.append(dict(text=token, confidence=record['confidence'], box=proposed,
                                      boundary_unit=b['width']/total,
                                      source_record_id=record.get('id'),
                                      proposal_source=dict(id=record.get('id'), text=raw, box=deepcopy(b), kind=kind)))
    return proposals


def recover_merged_labels(image, records, station_names, read_crop):
    proposals = merged_label_proposals(records, station_names)
    return recover_text_proposals(image, records, station_names, proposals, read_crop,
                                  limit=120, proposal_engine='ppocr-label-token')


def _joined_neighbors(eligible):
    mode = backend_mode()
    bins = {}
    for r in eligible:
        b = r['box']
        bins.setdefault((int(b['x']//128), int(b['y']//128)), []).append(r)
    # Same-bin pair count estimates density without enumerating neighboring pairs.
    if eligible and (mode == 'rust' or (mode == 'auto' and sum(len(v)**2 for v in bins.values()) >= 10000)):
        labels = []
        for r in eligible:
            b, text = r['box'], r['text']
            labels.append(dict(x=b['x'], y=b['y'], width=b['width'], height=b['height'],
                               first=len(text) <= 2, second=len(text) <= 3,
                               facility=bool(re.fullmatch(r'[\u4e00-\u9fff]{2,8}', text)),
                               suffix=text in ('储能站', '光伏电站')))
        pairs = invoke('sections', 'ocr_neighbors', {'labels': labels})
        if pairs is not None:
            for i, j, horizontal, stacked in pairs:
                if eligible[i] is not eligible[j]:
                    yield eligible[i], eligible[j], horizontal, stacked
            return

    for a in eligible:
        first = a['box']; bx, by = int(first['x']//128), int(first['y']//128)
        nearby = [r for x in range(bx-1,bx+2) for y in range(by-1,by+2) for r in bins.get((x,y), [])]
        for b in nearby:
            if a is b:
                continue
            second = b['box']; height = max(first['height'], second['height'])
            if min(first['height'], second['height']) < .55*height:
                continue
            gap = second['x']-first['x']-first['width']
            aligned = abs(first['y']+first['height']/2-second['y']-second['height']/2) <= .35*height
            horizontal = (len(a['text']) <= 2 and len(b['text']) <= 3
                          and -.35*min(first['width'],second['width']) <= gap <= .4*height and aligned)
            vertical_gap = second['y']-first['y']-first['height']
            stacked = (b['text'] in ('储能站','光伏电站') and re.fullmatch(r'[\u4e00-\u9fff]{2,8}',a['text'])
                       and -.35*height <= vertical_gap <= .7*height
                       and abs(first['x']+first['width']/2-second['x']-second['width']/2)
                       <= .5*max(first['width'],second['width']))
            if horizontal or stacked:
                yield a, b, horizontal, bool(stacked)


def joined_label_proposals(records, station_names):
    """Adjacent fragments or a facility suffix propose pixels, never corrected text."""
    index = _variant_index(tuple(station_names))
    def hits(text):
        return _hits_from_index(index, text)
    eligible = [r for r in records if r.get('confidence', 0) >= .3
                and r.get('status') not in ('ignored', 'omission') and not r.get('ocr_conflict')
                and re.fullmatch(r'[\u4e00-\u9fff]{1,8}[ABY]?', r['text'])]
    proposals = []; seen = set()
    for a, b, horizontal, stacked in _joined_neighbors(eligible):
        text = a['text'] + b['text']
        matched = hits(text)
        horizontal = horizontal and len(matched) == 1
        if not (horizontal or stacked):
            continue
        first, second = a['box'], b['box']
        x, y = min(first['x'],second['x']), min(first['y'],second['y'])
        box = dict(x=x,y=y,width=max(first['x']+first['width'],second['x']+second['width'])-x,
                   height=max(first['y']+first['height'],second['y']+second['height'])-y)
        key = (text, *(round(box[k]) for k in ('x','y','width','height')))
        if key in seen:
            continue
        seen.add(key)
        proposals.append(dict(text=text, box=box, parts=[a,b], layout='horizontal' if horizontal else 'stacked-facility',
                              exact_name=bool(matched), confidence=min(a['confidence'],b['confidence'])))
    return sorted(proposals, key=lambda p: (-p['exact_name'], -p['confidence']))


def recover_joined_labels(image, records, station_names, proposals, read_crop, *, limit=80):
    """Confirm the whole horizontal name or both stacked lines in two treatments."""
    names = sorted(set(station_names)); found = set()
    for r in records:
        if r.get('confidence',0) >= .8 and not r.get('ocr_conflict') and (not r.get('ocr_retried') or r.get('retry_agreed')):
            found.update(vocabulary_hits(r['text'],names))
    added = []; cache = {}; attempts = 0
    for proposal in proposals:
        if vocabulary_hits(proposal['text'],names) & found:
            continue
        if attempts >= limit:
            break
        attempts += 1; alternatives = []; votes = []
        parts = [dict(box=proposal['box'])] if proposal['layout']=='horizontal' else proposal['parts']
        for treatment in ('color2x','gray2x'):
            strings = ['']; confidence = 1.0
            for i, part in enumerate(parts):
                padding = 3 if proposal['layout']=='horizontal' else 6
                b = part['box']; bounds = (max(0,int(b['x'])-padding),max(0,int(b['y'])-padding),
                    min(image.width,math.ceil(b['x']+b['width'])+padding),min(image.height,math.ceil(b['y']+b['height'])+padding))
                key = (bounds,treatment)
                if key not in cache:
                    crop = image.crop(bounds); crop = crop.resize((crop.width*2,crop.height*2),Image.Resampling.LANCZOS)
                    if treatment=='gray2x':
                        crop = ImageOps.autocontrast(ImageOps.grayscale(crop)).convert('RGB')
                    cache[key] = list(read_crop(crop))
                reads = cache[key]
                alternatives.extend(dict(text=t,confidence=float(s),treatment=treatment,part=i,crop_bounds=bounds) for t,s in reads)
                good = [(t,float(s)) for t,s in reads if s >= .9 and re.fullmatch(r'[\u4e00-\u9fff]{1,12}[ABY]?',t)]
                if len(good)!=1:
                    strings = []; break
                strings = [prefix+good[0][0] for prefix in strings];confidence=min(confidence,good[0][1])
            votes.append({t:confidence for t in strings if len(vocabulary_hits(t,names))==1})
        agreed = set(votes[0]) & set(votes[1])
        if len(agreed)!=1:
            continue
        text = agreed.pop()
        added.append(dict(text=text,confidence=min(v[text] for v in votes),box=deepcopy(proposal['box']),
                          category='node',ocr_recovered=True,proposal_engine='ppocr-spatial-join',
                          proposal_text=proposal['text'],proposal_source=dict(layout=proposal['layout'],parts=deepcopy(proposal['parts'])),
                          part_reads=alternatives,
                          alternatives=[dict(text=t,confidence=s,treatment=treatment) for treatment,vote in zip(('color2x','gray2x'),votes) for t,s in vote.items()],
                          ocr_retried=True,retry_agreed=True,ocr_conflict=False))
    return records+added


def redetect_facility_lines(image, records, read_detection, *, limit=16):
    """Re-detect only tall mixed facility boxes; all outputs remain proposals."""
    if read_detection is None:
        return []
    proposals = []; count = 0
    for r in sorted(records,key=lambda r:-r.get('confidence',0)):
        b = r['box']; characters = max(1,len(r['text']))
        if (r.get('status') in ('ignored','omission') or not re.search(r'储能站|光伏电站',r['text'])
                or b['height'] <= 1.4*b['width']/characters):
            continue
        if count >= limit:
            break
        count += 1
        left,top=max(0,int(b['x'])-8),max(0,int(b['y'])-8)
        crop=image.crop((left,top,min(image.width,math.ceil(b['x']+b['width'])+8),min(image.height,math.ceil(b['y']+b['height'])+8)))
        crop=crop.resize((crop.width*2,crop.height*2),Image.Resampling.LANCZOS)
        for i,item in enumerate(read_detection(crop)):
            box=item['box']
            proposals.append(dict(item,id=f"local:{r.get('id')}:{i}",box=dict(x=left+box['x']/2,y=top+box['y']/2,width=box['width']/2,height=box['height']/2),
                                  proposal_source=dict(engine='ppocr-local-detection',source_record_id=r.get('id'),box=deepcopy(b))))
    return proposals






def supplement_detected_boxes(image, records, station_names, read_crop, read_detection=None):
    if read_detection is None:
        return records
    auxiliary = redetect_facility_lines(image, records, read_detection)
    joins = joined_label_proposals(records + auxiliary, station_names)
    return recover_joined_labels(image, records, station_names, joins, read_crop)


@with_native_session
def recognize(image: Image.Image, engine=DEFAULT_OCR_ENGINE, *, station_names=(), enhanced=True, base_records=None, edge_only=False):
    """OCR original-resolution tiles with the optional PP-OCRv6 environment."""
    if engine != 'ppocrv6':
        raise ValueError('未知 OCR 引擎，仅支持 PP-OCRv6')
    records = [] if base_records is None else deepcopy(base_records)
    try:
        from paddleocr import PaddleOCR
        paddle = PaddleOCR(text_detection_model_name='PP-OCRv6_medium_det',
                           text_recognition_model_name='PP-OCRv6_medium_rec',
                           use_doc_orientation_classify=False, use_doc_unwarping=False,
                           use_textline_orientation=False,
                           text_det_limit_type='max', text_det_limit_side_len=1500,
                           cpu_threads=4)
    except ImportError as exc:
        if optional_runtime() is not None:
            return external_recognize(image, station_names, enhanced, base_records, edge_only)
        raise ValueError('未安装可选 PP-OCRv6；请配置 TOPOLOGY_OCR_PYTHON 指向独立 PaddleOCR 与 PaddlePaddle 环境，或用 --ocr-cache 回放') from exc
    with tempfile.TemporaryDirectory(prefix='topology-ocr-') as tmp:
        root = Path(tmp)
        for i, bounds in enumerate(tiles(*image.size) if base_records is None else []):
            tile = image.crop(bounds).convert('RGB'); path = root/'tile.png'; tile.save(path)
            left, top = bounds[:2]
            first_record = len(records)
            for prediction in paddle.predict(str(path)):
                content = prediction.json['res']
                for text, score, box in zip(content['rec_texts'], content['rec_scores'], content['rec_boxes']):
                    x0, y0, x1, y1 = map(float, box)
                    records.append(dict(text=text, confidence=float(score), category='node', box=dict(x=left+x0, y=top+y0, width=x1-x0, height=y1-y0)))
            for record in records[first_record:]:
                record['views']=[dict(id=f'tile:{i}',bounds=list(bounds),scale=1,provenance='actual-inference',text=record['text'],confidence=record['confidence'],box=deepcopy(record['box']))]
        if enhanced and station_names:
            from paddleocr import TextRecognition
            recognizer = TextRecognition(model_name='PP-OCRv6_medium_rec', cpu_threads=4)
            def read_crop(view):
                import numpy as np
                return [(p.json['res']['rec_text'], p.json['res']['rec_score'])
                        for p in recognizer.predict(np.array(view))]
            records = deduplicate(records) if edge_only else retry_difficult(image, deduplicate(records), station_names, read_crop)
            def read_detection(view):
                path=root/'local-detection.png';view.save(path)
                found=[]
                for prediction in paddle.predict(str(path)):
                    content=prediction.json['res']
                    for value,score,box in zip(content['rec_texts'],content['rec_scores'],content['rec_boxes']):
                        x0,y0,x1,y1=map(float,box)
                        found.append(dict(text=value,confidence=float(score),box=dict(x=x0,y=y0,width=x1-x0,height=y1-y0)))
                return found
            records = edge_supplement(image, records, read_detection, station_names=station_names)
            if not edge_only:
                records = supplement_detected_boxes(image, records, station_names, read_crop, read_detection)
                records = recover_merged_labels(image, records, station_names, read_crop)
    for i, r in enumerate(records):
        r['id'] = str(i)
    return deduplicate(records)


def sample_groups(groups, matches, limit):
    """Round-robin density strata plus unresolved names, no anchor ground truth used."""
    target = len(groups) if limit is None else min(limit, len(groups))
    strata = []
    for voltage in sorted({g[1] for g in groups}):
        found, missing = [], []
        for group in (g for g in groups if g[1] == voltage):
            candidates = matches[group]
            if not candidates:
                missing.append(group); continue
            box = candidates[0].record['box']
            x, y = box['x'], box['y']
            density = sum(bool(matches[g]) and math.hypot(matches[g][0].record['box']['x']-x, matches[g][0].record['box']['y']-y) < 400 for g in groups)
            found.append((density, group))
        found.sort(key=lambda pair: (pair[0], str(pair[1])))
        buckets = [[], [], [], sorted(missing, key=str)]
        for i, (_, group) in enumerate(found):
            buckets[min(2, i*3//max(1, len(found)))].append(group)
        strata.extend(buckets)
    result = []
    while len(result) < target:
        for bucket in strata:
            if bucket and len(result) < target:
                # Spread observations throughout each stratum deterministically.
                result.append(bucket.pop(len(bucket)//2))
    return result


@with_native_session
def prelabel(
    data,
    *,
    limit=30,
    engine=DEFAULT_OCR_ENGINE,
    records=None,
    reviewer=None,
    sample=None,
    enhanced=True,
    include_candidates=False,
    cancel_event=None,
    progress_callback=None,
):
    model.validate_catalog(data)
    if not data.get('base_map'):
        raise ValueError('请先导入底图')
    limit = validate_prelabel_limit(limit)
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ValueError('缺少可选圆点定位依赖；请在源码 .venv 安装 opencv-python-headless') from exc
    image = Image.open(maps.asset_path(data['base_map']['id'])).convert('RGB')
    if image.size != (data['base_map']['width'], data['base_map']['height']):
        raise ValueError('底图尺寸不一致')
    groups = {}
    protected = {(n['station'], n['voltage']) for n in data['nodes']
                 if n.get('map_anchor') or (not include_candidates and n.get('map_candidate'))}
    for n in data['nodes']:
        if n['present'] and n['voltage'] in (500, 220) and (n['station'], n['voltage']) not in protected:
            groups.setdefault((n['station'], n['voltage']), []).append(n['id'])
    if sample is not None:
        if (not sample or (limit is not None and len(sample) > limit)
                or len(set(sample)) != len(sample) or any(g not in groups for g in sample)):
            raise ValueError('固定小样须为不重复、未标注的现有站点及电压，且不超过数量上限')
    counts = dict(high_confidence=0, review_required=0, conflict=0, unmatched=0)
    planned_total = len(sample) if sample is not None else (len(groups) if limit is None else min(limit, len(groups)))
    if progress_callback is not None:
        progress_callback(dict(phase='ocr', processed=0, total=planned_total, counts=dict(counts),
                               message='正在按原始清晰度识别底图文字…'))
    if cancel_event is not None and cancel_event.is_set():
        return dict(data=deepcopy(data), report=dict(
            engine=engine, algorithm_version=ALGORITHM_VERSION if enhanced else 'baseline',
            recipe=OCR_RECIPE if enhanced else 'native1500-baseline', rule_version=GRADING_RULE_VERSION,
            tiles=len(tiles(*image.size)), ocr_boxes=0, ocr_retried=0, ocr_conflicts=0, ocr_recovered=0,
            sample_selection='fixed' if sample is not None else ('all' if limit is None else 'ocr-stratified-exploration'),
            total_eligible=len(groups), sampled=0, processed=0, matched=0, candidates=0, vision_reviewed=0,
            counts=counts, cancelled=True, rows=[],
        ))
    records = recognize(image, engine, station_names=[g[0] for g in groups], enhanced=enhanced) if records is None else records
    if cancel_event is not None and cancel_event.is_set():
        return dict(data=deepcopy(data), report=dict(
            engine=engine, algorithm_version=ALGORITHM_VERSION if enhanced else 'baseline',
            recipe=OCR_RECIPE if enhanced else 'native1500-baseline', rule_version=GRADING_RULE_VERSION,
            tiles=len(tiles(*image.size)), ocr_boxes=len(records),
            ocr_retried=sum(bool(r.get('ocr_retried')) for r in records),
            ocr_conflicts=sum(bool(r.get('ocr_conflict')) for r in records),
            ocr_recovered=sum(bool(r.get('ocr_recovered')) for r in records),
            sample_selection='fixed' if sample is not None else ('all' if limit is None else 'ocr-stratified-exploration'),
            total_eligible=len(groups), sampled=0, processed=0, matched=0, candidates=0, vision_reviewed=0,
            counts=counts, cancelled=True, rows=[],
        ))
    # Index established name variants once. Uncertain OCR stays unresolved;
    # fuzzy all-pairs matching is both slow and unsafe for short Chinese names.
    by_name = {}
    for r in records:
        values = [r['text']] + [a['text'] for a in r.get('alternatives', [])
                              if r.get('retry_agreed') and a.get('confidence', 0) >= .9]
        for value in values:
            for variant in name_variants(value, ocr=True):
                by_name.setdefault(variant, {})[r['id']] = r
    stations = sorted({n['station'] for n in data['nodes'] if n['present']})
    allowed = {}
    for station in dict.fromkeys([g[0] for g in groups] + stations):
        exact = {}
        for variant in name_variants(station):
            exact.update(by_name.get(variant, {}))
        allowed[station] = list(exact.values())
    ranked = match_text_batch(allowed, records, allowed=allowed)
    matches = {}
    for g in groups:
        candidates = ranked[g[0]]
        # Established suffix variants at the same pixels are one location.
        # Keep every OCR record for evidence/ownership, but do not turn a new
        # full suffix into a fictitious second geographic station.
        locations = []
        for candidate in candidates:
            b = candidate.record['box']
            if not any(math.hypot(b['x']+b['width']/2-o.record['box']['x']-o.record['box']['width']/2,
                                  b['y']+b['height']/2-o.record['box']['y']-o.record['box']['height']/2) < 30 for o in locations):
                locations.append(candidate)
        matches[g] = locations

    # Include protected and unsampled stations as competing evidence too.
    labels = []
    for station in stations:
        for candidate in ranked[station]:
            r = candidate.record
            if (candidate.score >= .9 and not r.get('ocr_conflict')
                    and (not r.get('ocr_retried') or r.get('retry_agreed'))
                    and float(r.get('confidence', 0)) >= .8):
                labels.append((station, r))
    selected = list(sample) if sample is not None else sample_groups(list(groups), matches, limit)
    pixels = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
    label_records = {r['id']: r for _, r in labels}
    ownership_index = _ownership_index(
        [matches[g][0].record for g in selected if matches[g]], labels
    ) if enhanced and reviewer is None else {}
    ownership_circles = {}
    result = deepcopy(data); report = []
    cancelled = False
    for index, group in enumerate(selected, 1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        texts = matches[group]
        ambiguous = False
        row = dict(station=group[0], voltage=group[1], text=None, point=None, reason='未匹配站名', vision_status='未配置')
        if texts:
            text = texts[0]; row.update(text=text.matched_text, match_score=text.score, box=text.record['box'], reason='未找到圆点')
            circles = detect_circle_candidates(pixels, text.record['box'], cv2, refine=enhanced, voltage=group[1])
            # A repeated name at different locations or voltage groups is ambiguous.
            ambiguous = sum(t.score >= .9 for t in texts) > 1 or sum(g[0] == group[0] for g in groups) > 1
            conflict = text.record.get('ocr_conflict', False)
            row['views'] = text.record.get('views', [])
            row['view_disagreements'] = text.record.get('view_disagreements', [])
            row['ocr_retried'] = text.record.get('ocr_retried', False)
            row['ocr_conflict'] = conflict
            row['alternatives'] = text.record.get('alternatives', [])
            if conflict:
                row['reason'] = '多次OCR站名冲突，需人工核对'
                grade, grade_reason = grade_candidate_row(row, voltage=group[1], ambiguous=ambiguous)
                row.update(grade=grade, grade_reason=grade_reason, rule_version=GRADING_RULE_VERSION)
                counts[grade] += 1
                report.append(row)
                if progress_callback is not None:
                    progress_callback(dict(phase='matching', processed=index, total=len(selected),
                                           counts=dict(counts), message=f'正在匹配站点 {index}/{len(selected)}…'))
                continue
            if enhanced and ((text.record.get('ocr_retried') and not text.record.get('retry_agreed'))
                             or float(text.record.get('confidence', 0)) < .8 and not text.record.get('retry_agreed')):
                row['reason'] = '站名置信不足或复识别未一致，需人工核对'
                grade, grade_reason = grade_candidate_row(row, voltage=group[1], ambiguous=ambiguous)
                row.update(grade=grade, grade_reason=grade_reason, rule_version=GRADING_RULE_VERSION)
                counts[grade] += 1
                report.append(row)
                if progress_callback is not None:
                    progress_callback(dict(phase='matching', processed=index, total=len(selected),
                                           counts=dict(counts), message=f'正在匹配站点 {index}/{len(selected)}…'))
                continue
            if (circles or reviewer is not None and ambiguous) and text.score >= .9 and (not ambiguous or reviewer is not None):
                chosen = circles[0] if circles else None; row['reason'] = '待人工核对'
                if enhanced and reviewer is None:
                    margin = circles[0]['score']-circles[1]['score'] if len(circles) > 1 else circles[0]['score']
                    # Sparse ring evidence or close alternatives require semantic review.
                    # Preserve legacy injected records used by callers without fit metadata.
                    if margin < .04 or ('refined' in chosen and not chosen['refined']):
                        chosen = None
                        row['reason'] = '圆周证据不足或多个圆点接近，需视觉或人工核对'
                if reviewer is not None:
                    chosen = reviewer(image, group, text.record, circles) if circles else None
                    if ambiguous:
                        accepted = [(chosen, text, circles)] if chosen else []
                        for other in texts[1:4]:
                            if other.score < .9 or other.record.get('ocr_conflict'):
                                continue
                            alternatives = detect_circle_candidates(pixels, other.record['box'], cv2, refine=enhanced, voltage=group[1])
                            if not alternatives:
                                continue
                            alternative = reviewer(image, group, other.record, alternatives)
                            if alternative and not any(math.hypot(alternative['x']-c['x'], alternative['y']-c['y']) < 5 for c, _, _ in accepted):
                                accepted.append((alternative, other, alternatives))
                        # Unreviewed extra locations or conflicting accepted symbols stay unresolved.
                        if len(accepted) == 1 and len(texts) <= 4:
                            chosen, text, circles = accepted[0]
                            row.update(text=text.matched_text, match_score=text.score, box=text.record['box'])
                        else:
                            chosen = None
                    row['vision_status'] = '已复核' if chosen else '不一致'
                    if not chosen:
                        row['reason'] = '视觉复核未通过，需人工定位'
                if chosen and enhanced and reviewer is None and group[1] == 220:
                    if '光伏' in group[0] and not chosen.get('solar_glyph'):
                        row['facility_symbol_conflict'] = dict(expected='solar-panel',point={k:chosen[k] for k in ('x','y')})
                        row['reason'] = '光伏站名与候选图符类型未一致，需视觉或人工核对'
                        chosen = None
                if chosen and enhanced and reviewer is None and group[1] == 220:
                    partials = partial_symbol_conflicts(chosen, circles)
                    if partials:
                        row['partial_symbol_conflicts'] = partials
                        row['reason'] = '邻近有高支持未拟合符号，不能强配远处圆点，需视觉或人工核对'
                        chosen = None
                if chosen and enhanced and reviewer is None:
                    competitors = competing_labels(chosen, text.record, group[0], labels, index=ownership_index)
                    owners = []
                    for competitor in competitors:
                        key = (competitor['record_id'], group[1])
                        if key not in ownership_circles:
                            ownership_circles[key] = detect_circle_candidates(
                                pixels, label_records[key[0]]['box'], cv2, refine=True, voltage=key[1])
                        options = ownership_circles[key]
                        # The other label must independently prefer this same circle
                        # with the existing confidence margin. Proximity alone is
                        # insufficient in dense substations.
                        if (options and options[0].get('refined')
                                and math.hypot(options[0]['x']-chosen['x'], options[0]['y']-chosen['y']) < 12
                                and options[0]['score']-(options[1]['score'] if len(options)>1 else 0) >= .04):
                            owners.append(competitor)
                    if owners:
                        row['competing_labels'] = owners
                        row['reason'] = '圆点附近有其他站名归属竞争，需视觉或人工核对'
                        chosen = None
                        if group[1] == 220:
                            alternative = factory_generator_candidate(group[0], text.record, circles, labels)
                            if alternative:
                                chosen = alternative
                                row['ownership_resolution'] = '厂名、唯一正弦发电机图符及无竞争标签共同支持'
                                row['reason'] = '发电机图符与站名归属一致，待人工核对'
                if chosen:
                    row['ocr_record_id'] = text.record['id']
                    row['ocr_retried'] = text.record.get('ocr_retried', False)
                    row['ocr_conflict'] = text.record.get('ocr_conflict', False)
                    row['alternatives'] = text.record.get('alternatives', [])
                    row['point'] = {k: chosen[k] for k in ('x', 'y')}
                    row['circle_score'] = chosen['score']
                    row['circle_refined'] = bool(chosen.get('refined', False) and not chosen.get('symbol_kind'))
                    row['symbol_refined'] = chosen.get('refined', False)
                    row['circle_support'] = chosen.get('edge_support')
                    row['symbol_kind'] = chosen.get('symbol_kind', 'circle')
                    row['symbol_support'] = chosen.get('symbol_support')
                    if chosen.get('generator_glyph'):
                        row['symbol_kind'] = 'sine-generator'
                        row['generator_glyph'] = chosen['generator_glyph']
                    if chosen.get('solar_glyph'):
                        row['symbol_kind'] = 'solar-panel'
                        row['solar_glyph'] = chosen['solar_glyph']
                    row['circle_margin'] = round(chosen['score']-max((c['score'] for c in circles if c is not chosen), default=0), 3)
            elif ambiguous:
                row['reason'] = '同名多位置或跨电压，需人工定位'
            elif texts[0].score < .9:
                row['reason'] = '站名匹配不足，需人工定位'
        grade, grade_reason = grade_candidate_row(row, voltage=group[1], ambiguous=ambiguous)
        row.update(grade=grade, grade_reason=grade_reason, rule_version=GRADING_RULE_VERSION)
        counts[grade] += 1
        if row['point']:
            candidate = dict(point=row['point'], text=row['text'], ocr_engine=engine,
                             vision_status=row['vision_status'], match_score=row['match_score'],
                             circle_score=row['circle_score'], circle_margin=row['circle_margin'],
                             circle_refined=bool(row.get('circle_refined', False)),
                             grade=grade, grade_reason=grade_reason, rule_version=GRADING_RULE_VERSION)
            if row.get('symbol_kind') != 'circle':
                candidate['symbol_kind'] = row['symbol_kind']
            for n in result['nodes']:
                if n['id'] in groups[group]:
                    n['map_candidate'] = deepcopy(candidate)
        report.append(row)
        if progress_callback is not None:
            progress_callback(dict(phase='matching', processed=index, total=len(selected),
                                   counts=dict(counts), message=f'正在匹配站点 {index}/{len(selected)}…'))
    model.validate_catalog(result)
    return dict(data=result, report=dict(
        engine=engine,
        algorithm_version=ALGORITHM_VERSION if enhanced else 'baseline',
        recipe=OCR_RECIPE if enhanced else 'native1500-baseline',
        rule_version=GRADING_RULE_VERSION,
        tiles=len(tiles(*image.size)),
        ocr_boxes=len(records),
        ocr_retried=sum(bool(r.get('ocr_retried')) for r in records),
        ocr_conflicts=sum(bool(r.get('ocr_conflict')) for r in records),
        ocr_recovered=sum(bool(r.get('ocr_recovered')) for r in records),
        sample_selection='fixed' if sample is not None else ('all' if limit is None else 'ocr-stratified-exploration'),
        total_eligible=len(groups),
        sampled=len(report),
        processed=len(report),
        matched=sum(r['text'] is not None for r in report),
        candidates=sum(r['point'] is not None for r in report),
        vision_reviewed=sum(r['vision_status'] == '已复核' for r in report),
        counts=counts,
        cancelled=cancelled,
        rows=report,
    ))


if __name__ == '__main__':
    import sys
    request = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    with Image.open(request['image']) as source:
        records = recognize(source.convert('RGB'), 'ppocrv6', station_names=request['station_names'], enhanced=request['enhanced'], base_records=request.get('base_records'), edge_only=request.get('edge_only',False))
    Path(sys.argv[2]).write_text(json.dumps(records, ensure_ascii=False), encoding='utf-8')
