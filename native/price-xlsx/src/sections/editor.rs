//! Topology editor calculations. Send indices back to preserve Python object identity.
use super::Result;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

#[derive(Deserialize)]
struct Node<'a> {
    id: &'a str,
    present: bool,
    kv500: bool,
    anchored: bool,
    mapped: bool,
    manual: bool,
    matching_headers: bool,
    // Only availability is needed, never the prices themselves.
    points: &'a str,
}

#[derive(Deserialize)]
struct Edge<'a> {
    a: &'a str,
    b: &'a str,
    line: bool,
    reviewed: bool,
}

fn adjacent(a: &str, b: &str) -> bool {
    let mut previous = false;
    for (x, y) in a.bytes().zip(b.bytes()) {
        let valid = x == b'1' && y == b'1';
        if valid && previous {
            return true;
        }
        previous = valid;
    }
    false
}

pub(super) fn scope(p: &Value) -> Result<Value> {
    let mapped = p["base_map"].as_bool().ok_or("missing base_map")?;
    let count = p["count"].as_u64().ok_or("missing count")? as usize;
    let nodes = Vec::<Node>::deserialize(&p["nodes"])?;
    let edges = Vec::<Edge>::deserialize(&p["edges"])?;
    let mut by_id = HashMap::new();
    let mut status = Vec::new();
    for (index, node) in nodes.iter().enumerate() {
        if by_id.insert(node.id, index).is_some() {
            return Err("节点ID重复".into());
        }
        status.push(if node.manual && node.points.is_empty() {
            "manual_priceless"
        } else if count == 0 || node.points.len() != count || !node.matching_headers {
            "invalid_curve"
        } else {
            "priced"
        });
    }
    let mut seen = HashSet::new();
    let mut classified = Vec::new();
    for (index, edge) in edges.iter().enumerate() {
        let &i = by_id.get(edge.a).ok_or("线路端点不存在")?;
        let &j = by_id.get(edge.b).ok_or("线路端点不存在")?;
        if !seen.insert((i.min(j), i.max(j))) {
            continue;
        }
        let (a, b) = (&nodes[i], &nodes[j]);
        // The first applicable exclusion determines the message shown by the editor.
        let code = if !edge.line {
            "transformer"
        } else if !a.kv500 || !b.kv500 {
            "voltage"
        } else if !a.present || !b.present {
            "absent"
        } else if mapped && (!a.mapped || !b.mapped) {
            "unmapped"
        } else if !a.anchored || !b.anchored {
            "unplaced"
        } else if mapped && !edge.reviewed {
            "unreviewed"
        } else if [status[i], status[j]].contains(&"manual_priceless") {
            "manual_priceless"
        } else if [status[i], status[j]].contains(&"invalid_curve") {
            "invalid_curve"
        } else if !adjacent(a.points, b.points) {
            "no_adjacent_prices"
        } else {
            "calculable"
        };
        classified.push((index, code));
    }
    Ok(json!({"status": status, "edges": classified}))
}

// Exactly one insertion, deletion or substitution, counted in Unicode characters.
// Equal strings and transpositions are not distance-one matches.
pub(super) fn one_edit(a: &[char], b: &[char]) -> bool {
    let (a, b) = if a.len() <= b.len() { (a, b) } else { (b, a) };
    if b.len() - a.len() > 1 {
        return false;
    }
    let prefix = a.iter().zip(b).take_while(|(x, y)| x == y).count();
    if a.len() == b.len() {
        prefix < a.len() && a[prefix + 1..] == b[prefix + 1..]
    } else {
        a[prefix..] == b[prefix + 1..]
    }
}

pub(super) fn near_matches(p: &Value) -> Result<Value> {
    let variants = Vec::<&str>::deserialize(&p["variants"])?;
    let queries = Vec::<Vec<&str>>::deserialize(&p["queries"])?;
    let mut lengths = HashMap::<usize, Vec<Vec<char>>>::new();
    for variant in variants {
        let chars: Vec<_> = variant.chars().collect();
        if chars.len() >= 3 {
            lengths.entry(chars.len()).or_default().push(chars);
        }
    }
    let matches = queries
        .iter()
        .map(|query| {
            query.iter().any(|word| {
                let chars: Vec<_> = word.chars().collect();
                let n = chars.len();
                n >= 3
                    && (n - 1..=n + 1).any(|size| {
                        lengths
                            .get(&size)
                            .is_some_and(|bucket| bucket.iter().any(|v| one_edit(&chars, v)))
                    })
            })
        })
        .collect::<Vec<_>>();
    Ok(json!(matches))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ocr_distance_counts_characters_and_respects_minimum() {
        let p = json!({"variants":["甲乙丙", "丁戊"], "queries":[["甲乙丙"],["乙甲丙"],
            ["甲乙丁"],["丁甲乙丙"],["甲乙丙丁"],["丁己"],["甲乙"],[],["甲丁戊","甲乙己"]]});
        assert_eq!(
            near_matches(&p).unwrap(),
            json!([false, false, true, true, true, false, false, false, true])
        );
    }

    #[test]
    fn shared_prices_must_be_consecutive() {
        assert!(adjacent("0110", "1111"));
        assert!(!adjacent("1011", "1110"));
        assert!(!adjacent("1", "1"));
    }
}
