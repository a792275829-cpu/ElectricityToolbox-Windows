//! Direction summaries for display. Keep isolated directions in the time series.
use super::Result;
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::{json, Value};

fn windows(times: &[&str], indexes: &[usize]) -> String {
    let mut parts = Vec::new();
    let mut i = 0;
    while i < indexes.len() {
        let first = indexes[i];
        while i + 1 < indexes.len() && indexes[i + 1] == indexes[i] + 1 {
            i += 1;
        }
        let last = indexes[i];
        parts.push(if first == last {
            times[first].to_string()
        } else {
            format!("{}-{}", times[first], times[last])
        });
        i += 1;
    }
    parts.join("; ")
}

pub(super) fn flows(p: &Value) -> Result<Value> {
    let times = Vec::<&str>::deserialize(&p["times"])?;
    let nodes = Vec::<&str>::deserialize(&p["nodes"])?;
    let edges = Vec::<[usize; 2]>::deserialize(&p["edges"])?;
    let minimum = usize::deserialize(&p["minimum"])?;
    let bytes = STANDARD.decode(p["prices"].as_str().ok_or("missing prices")?)?;
    let n = times.len();
    if n == 0 || nodes.len().checked_mul(n).and_then(|v| v.checked_mul(8)) != Some(bytes.len()) {
        return Err("invalid price matrix".into());
    }
    let prices: Vec<_> = bytes
        .chunks_exact(8)
        .map(|b| f64::from_le_bytes(b.try_into().unwrap()))
        .collect();
    let mut result = Vec::with_capacity(edges.len());
    for [a, b] in edges {
        if a >= nodes.len() || b >= nodes.len() {
            return Err("invalid node index".into());
        }
        let names = [
            format!("{}->{}", nodes[a], nodes[b]),
            format!("{}->{}", nodes[b], nodes[a]),
        ];
        let mut series = String::with_capacity(n);
        let mut diffs = Vec::with_capacity(n);
        for t in 0..n {
            let d = prices[b * n + t] - prices[a * n + t];
            diffs.push(d.abs());
            series.push(if d.is_nan() || d.abs() < 1e-9 {
                '0'
            } else if d > 0. {
                '1'
            } else {
                '2'
            });
        }
        let mut all = [Vec::new(), Vec::new()];
        let mut valid = [Vec::new(), Vec::new()];
        let mut i = 0;
        while i < n {
            let code = series.as_bytes()[i];
            let start = i;
            while i < n && series.as_bytes()[i] == code {
                i += 1;
            }
            if code != b'0' {
                let k = (code - b'1') as usize;
                all[k].extend(start..i);
                if i - start >= minimum {
                    valid[k].extend(start..i);
                }
            }
        }
        // Without a long run, Python keeps only max(count, direction).
        if valid.iter().all(Vec::is_empty) {
            let k = usize::from((all[1].len(), &names[1]) > (all[0].len(), &names[0]));
            valid[k] = std::mem::take(&mut all[k]);
        }
        let mut order = [0, 1];
        order.sort_by_key(|&k| (std::cmp::Reverse(valid[k].len()), &names[k]));
        let mut directions = Vec::new();
        for k in order {
            let indexes = &valid[k];
            if !indexes.is_empty() {
                let max = indexes.iter().map(|&t| diffs[t]).fold(0_f64, f64::max);
                if !max.is_finite() {
                    return Err("price difference overflow".into());
                }
                directions.push(json!({"direction":names[k],"intervals":indexes.len(),
                    "windows":windows(&times,indexes),"max_abs_diff":max}));
            }
        }
        result.push((series, directions));
    }
    Ok(json!(result))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn short_runs_tie_and_missing_point() {
        let bytes: Vec<_> = [0_f64, 0., 0., 0., 1., -2., f64::NAN, 0.]
            .into_iter()
            .flat_map(f64::to_le_bytes)
            .collect();
        let mut p = json!({"times":["a","b","c","d"],"nodes":["A","B"],"edges":[[0,1]],"minimum":4,"prices":STANDARD.encode(bytes)});
        assert_eq!(
            flows(&p).unwrap(),
            json!([["1200",[{"direction":"B->A","intervals":1,"windows":"b","max_abs_diff":2.}]]])
        );
        p["prices"] = json!("");
        assert!(flows(&p).is_err());
    }
}
