//! OCR text ranking and spatial filtering. Python retains normalization and image data.
use super::{editor::one_edit, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;

struct Word<'a> {
    text: &'a str,
    chars: Vec<char>,
}

fn words(input: Vec<&str>) -> Vec<Word<'_>> {
    input
        .into_iter()
        .map(|text| Word {
            text,
            chars: text.chars().collect(),
        })
        .collect()
}

fn score(node: &[Word], text: &[Word], exact: f64, is_node: bool) -> f64 {
    let mut best = 0.0_f64;
    for a in node {
        for b in text {
            if a.text == b.text {
                return if is_node { exact } else { exact - 0.12 };
            }
            let (m, n) = (a.chars.len(), b.chars.len());
            if m.min(n) < 2 {
                continue;
            }
            if a.text.contains(b.text) || b.text.contains(a.text) {
                let coverage = m.min(n) as f64 / m.max(n) as f64;
                best = best.max(0.62 + coverage * 0.18);
            }
            if one_edit(&a.chars, &b.chars) {
                best = best.max(0.68);
            }
        }
    }
    if is_node {
        best
    } else {
        (best - 0.08).max(0.0)
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Source {
    Primary,
    Ppocrv6,
    Alternative,
}

impl Source {
    fn weight(&self) -> f64 {
        match self {
            Self::Primary => 1.0,
            Self::Ppocrv6 => 0.96,
            Self::Alternative => 0.92,
        }
    }
}

#[derive(Deserialize)]
struct Record<'a> {
    id: &'a str,
    node: bool,
    confidence: f64,
    texts: Vec<(usize, Source)>,
}

#[derive(Deserialize)]
struct Query<'a> {
    #[serde(borrow)]
    variants: Vec<&'a str>,
    // An empty list must never turn into an unrestricted search.
    allowed: Option<Vec<usize>>,
}

pub(super) fn candidates(p: &Value) -> Result<Value> {
    let records = Vec::<Record>::deserialize(&p["records"])?;
    let queries = Vec::<Query>::deserialize(&p["queries"])?;
    let texts: Vec<_> = Vec::<Vec<&str>>::deserialize(&p["texts"])?
        .into_iter()
        .map(words)
        .collect();
    let limit = Option::<usize>::deserialize(&p["limit"])?.unwrap_or(usize::MAX);
    let all: Vec<_> = (0..records.len()).collect();
    let mut rows = Vec::with_capacity(queries.len());
    for query in queries {
        let node = words(query.variants);
        let mut best = HashMap::<&str, (usize, usize, f64)>::new();
        for &i in query.allowed.as_deref().unwrap_or(&all) {
            let r = records.get(i).ok_or("invalid OCR record index")?;
            for (j, (index, source)) in r.texts.iter().enumerate() {
                let text = texts.get(*index).ok_or("invalid OCR text index")?;
                let value = score(&node, text, source.weight(), r.node);
                if value < 0.67 {
                    continue;
                }
                // Python compares rounded scores, retaining the first record on ties.
                let rounded = format!("{value:.3}").parse::<f64>()?;
                let entry = best.entry(r.id).or_insert((i, j, rounded));
                if rounded > entry.2 {
                    *entry = (i, j, rounded);
                }
            }
        }
        let mut ranked: Vec<_> = best.into_values().collect();
        ranked.sort_unstable_by(|a, b| {
            let (ra, rb) = (&records[a.0], &records[b.0]);
            b.2.total_cmp(&a.2)
                .then_with(|| rb.confidence.partial_cmp(&ra.confidence).unwrap())
                .then_with(|| ra.id.cmp(rb.id))
        });
        ranked.truncate(limit);
        rows.push(ranked);
    }
    Ok(json!(rows))
}

#[derive(Deserialize)]
struct Label {
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    first: bool,
    second: bool,
    facility: bool,
    suffix: bool,
}

impl Label {
    fn bin(&self) -> (i64, i64) {
        (
            (self.x / 128.0).floor() as i64,
            (self.y / 128.0).floor() as i64,
        )
    }
    fn pair(&self, other: &Label) -> (bool, bool) {
        let h = self.height.max(other.height);
        if self.height.min(other.height) < 0.55 * h {
            return (false, false);
        }
        let dx = other.x - self.x - self.width;
        let dy = other.y - self.y - self.height;
        let horizontal = self.first
            && other.second
            && -0.35 * self.width.min(other.width) <= dx
            && dx <= 0.4 * h
            && (self.y + self.height / 2.0 - other.y - other.height / 2.0).abs() <= 0.35 * h;
        let stacked = self.facility
            && other.suffix
            && -0.35 * h <= dy
            && dy <= 0.7 * h
            && (self.x + self.width / 2.0 - other.x - other.width / 2.0).abs()
                <= 0.5 * self.width.max(other.width);
        (horizontal, stacked)
    }
}

pub(super) fn neighbors(p: &Value) -> Result<Value> {
    let labels = Vec::<Label>::deserialize(&p["labels"])?;
    let mut bins = HashMap::<_, Vec<usize>>::new();
    for (i, label) in labels.iter().enumerate() {
        bins.entry(label.bin()).or_default().push(i);
    }
    let mut pairs = Vec::new();
    for (i, a) in labels.iter().enumerate() {
        let (bx, by) = a.bin();
        // Keep the original x-major traversal order for equally ranked proposals.
        for x in bx.saturating_sub(1)..=bx.saturating_add(1) {
            for y in by.saturating_sub(1)..=by.saturating_add(1) {
                if let Some(items) = bins.get(&(x, y)) {
                    for &j in items {
                        if i == j {
                            continue;
                        }
                        let (horizontal, stacked) = a.pair(&labels[j]);
                        if horizontal || stacked {
                            pairs.push((i, j, horizontal, stacked));
                        }
                    }
                }
            }
        }
    }
    Ok(json!(pairs))
}

#[derive(Deserialize)]
struct Detection<'a> {
    text: &'a str,
    bounds: [f64; 4],
}

impl Detection<'_> {
    fn center_x(&self) -> f64 {
        self.bounds[0] + self.bounds[2] / 2.0
    }
}

pub(super) fn disagreements(p: &Value) -> Result<Value> {
    let records = Vec::<Detection>::deserialize(&p["records"])?;
    let start = p["start"].as_u64().ok_or("missing recrop start")? as usize;
    if start > records.len() {
        return Err("invalid recrop start".into());
    }
    let mut order: Vec<_> = (0..records.len()).collect();
    order.sort_unstable_by(|&i, &j| records[i].center_x().total_cmp(&records[j].center_x()));
    let mut pairs = Vec::new();
    for i in start..records.len() {
        let a = &records[i];
        let cx = a.center_x();
        let cy = a.bounds[1] + a.bounds[3] / 2.0;
        // A one-pixel guard keeps the index conservative for fractional boxes.
        // Python applies the exact strict hypot cutoff before adding evidence.
        let left = order.partition_point(|&j| records[j].center_x() < cx - 31.0);
        let right = order.partition_point(|&j| records[j].center_x() <= cx + 31.0);
        let mut nearby = Vec::new();
        for &j in &order[left..right] {
            let b = &records[j];
            if a.text == b.text {
                continue;
            }
            let [x, y, w, h] = b.bounds;
            let dx = cx - x - w / 2.0;
            let dy = cy - y - h / 2.0;
            if dx * dx + dy * dy <= 900.0 + 1e-9 {
                nearby.push(j);
            }
        }
        // Both directions count for new/new pairs. Preserve audit order.
        if !nearby.is_empty() {
            nearby.sort_unstable();
            pairs.push((i, nearby));
        }
    }
    Ok(json!(pairs))
}

// Input order is Python's stable pre-recrop/confidence order. A duplicate never
// becomes a new anchor, even when a later box is very close to that duplicate.
pub(super) fn deduplicate(p: &Value) -> Result<Value> {
    let rows = Vec::<Detection>::deserialize(&p["records"])?;
    let mut bins = HashMap::<(&str, i64, i64), Vec<usize>>::new();
    let mut owners = Vec::with_capacity(rows.len());
    for (i, a) in rows.iter().enumerate() {
        let cx = a.center_x();
        let cy = a.bounds[1] + a.bounds[3] / 2.;
        let bx = (cx / 32.).floor() as i64;
        let by = (cy / 32.).floor() as i64;
        let mut owner = i;
        for x in bx.saturating_sub(1)..=bx.saturating_add(1) {
            for y in by.saturating_sub(1)..=by.saturating_add(1) {
                if let Some(ids) = bins.get(&(a.text, x, y)) {
                    for &j in ids {
                        if j >= owner {
                            break;
                        }
                        let [left, top, w, h] = rows[j].bounds;
                        let dx = cx - left - w / 2.;
                        let dy = cy - top - h / 2.;
                        let square = dx * dx + dy * dy;
                        if (square - 900.).abs() < 1e-9 && (dx.fract() != 0. || dy.fract() != 0.) {
                            // Keep Python math.hypot's exact rounding at the cutoff.
                            return Ok(json!({"boundary":true}));
                        }
                        if square < 900. {
                            owner = j;
                            break;
                        }
                    }
                }
            }
        }
        if owner == i {
            bins.entry((a.text, bx, by)).or_default().push(i);
        }
        owners.push(owner);
    }
    Ok(json!({"owners":owners}))
}

// Triangle inequality: if a circle center is at distances d and <= d+t
// from the two rectangles, their separation cannot exceed 2*d+t.
pub(super) fn ownership(p: &Value) -> Result<Value> {
    let labels = Vec::<[f64; 4]>::deserialize(&p["labels"])?;
    let sources = Vec::<[f64; 4]>::deserialize(&p["sources"])?;
    let limit = p["limit"].as_f64().ok_or("missing ownership distance")?;
    let mut order: Vec<_> = (0..labels.len()).collect();
    order.sort_unstable_by(|&i, &j| labels[i][0].total_cmp(&labels[j][0]));
    let max_width = labels.iter().map(|b| b[2]).fold(0_f64, f64::max);
    let mut candidates = Vec::new();
    for [x, y, w, h] in sources {
        let left = order.partition_point(|&j| labels[j][0] < x - limit - max_width);
        let right = order.partition_point(|&j| labels[j][0] <= x + w + limit);
        let mut ids = Vec::new();
        if let Some(range) = order.get(left..right) {
            for &j in range {
                let [a, b, c, d] = labels[j];
                if a + c >= x - limit && b + d >= y - limit && b <= y + h + limit {
                    ids.push(j);
                }
            }
        }
        ids.sort_unstable();
        candidates.push(ids);
    }
    Ok(json!(candidates))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_anchor_wins_even_across_bins() {
        let p = json!({"records":[
            {"text":"甲","bounds":[40,0,2,2]},
            {"text":"甲","bounds":[0,0,2,2]},
            {"text":"甲","bounds":[20,0,2,2]},
            {"text":"甲","bounds":[70,0,2,2]},
            {"text":"乙","bounds":[0,0,2,2]}
        ]});
        assert_eq!(deduplicate(&p).unwrap()["owners"], json!([0, 1, 0, 3, 4]));
    }

    #[test]
    fn recrop_candidates_preserve_input_order_and_both_directions() {
        let p = json!({"start":2, "records":[
            {"text":"东","bounds":[26,0,2,2]},
            {"text":"西","bounds":[-23,0,2,2]},
            {"text":"中","bounds":[0,0,2,2]},
            {"text":"东","bounds":[1,0,2,2]},
            {"text":"远","bounds":[1,45,2,2]}
        ]});
        assert_eq!(
            disagreements(&p).unwrap(),
            json!([[2, [0, 1, 3]], [3, [1, 2]]])
        );
    }

    #[test]
    fn restricted_search_never_expands_and_ties_keep_first() {
        let mut p = json!({
            "queries":[{"variants":["甲乙"]},{"variants":["甲乙"],"allowed":[]},
                       {"variants":["甲乙"],"allowed":[1,0]}],
            "records":[{"id":"x","confidence":0.7,"node":true,"texts":[[0,"primary"]]},
                       {"id":"x","confidence":0.9,"node":true,"texts":[[0,"primary"]]}],
            "texts":[["甲乙"]]
        });
        assert_eq!(
            candidates(&p).unwrap(),
            json!([[[0, 0, 1.0]], [], [[1, 0, 1.0]]])
        );
        p["queries"][0]["allowed"] = json!([2]);
        assert!(candidates(&p).is_err());
        p["queries"][0]["allowed"] = json!([0]);
        p["records"][0]["texts"][0][0] = json!(1);
        assert!(candidates(&p).is_err());
    }

    #[test]
    fn unicode_substrings_and_edits_are_distinct() {
        let node = words(vec!["甲乙"]);
        assert_eq!(score(&node, &words(vec!["甲乙丙丁"]), 1.0, true), 0.71);
        assert_eq!(score(&node, &words(vec!["甲丙"]), 1.0, true), 0.68);
        assert_eq!(score(&node, &words(vec!["甲"]), 1.0, true), 0.0);
        assert_eq!(score(&node, &words(vec!["甲乙"]), 0.92, false), 0.8);
    }
}
