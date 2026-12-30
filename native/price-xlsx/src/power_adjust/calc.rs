//! Hourly statistics and coefficient recommendations.

use super::parsers::HourlyMap;
use bigdecimal::{BigDecimal, RoundingMode, ToPrimitive};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, str::FromStr};

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ProbTier {
    pub min: f64,
    pub coef: f64,
}

#[derive(Clone, Debug, Serialize, Deserialize, Default)]
pub struct ProbTiers {
    #[serde(default)]
    pub high: Vec<ProbTier>,
    #[serde(default)]
    pub low: Vec<ProbTier>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FetchConfig {
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default = "default_stations")]
    pub stations: Vec<String>,
}

fn default_true() -> bool {
    true
}

fn default_stations() -> Vec<String> {
    vec!["归湖".into(), "鮀莲".into(), "海风".into()]
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct ImportItem {
    pub company: String,
    #[serde(rename = "type")]
    pub ftype: String,
    #[serde(default)]
    pub src: Option<String>,
    pub path: String,
    #[serde(default)]
    pub added: String,
    #[serde(default)]
    pub alias: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PowerAdjustConfig {
    #[serde(default)]
    pub imports: Vec<ImportItem>,
    #[serde(default = "default_sensitivity")]
    pub sensitivity: f64,
    #[serde(default = "default_coef_min")]
    pub coef_min: f64,
    #[serde(default = "default_coef_max")]
    pub coef_max: f64,
    #[serde(default = "default_weather_table")]
    pub weather_table: BTreeMap<String, f64>,
    #[serde(default = "default_prob_tiers")]
    pub prob_tiers: ProbTiers,
    #[serde(default = "default_fetch_config")]
    pub fetch: FetchConfig,
}

fn default_sensitivity() -> f64 {
    1.0
}
fn default_coef_min() -> f64 {
    0.6
}
fn default_coef_max() -> f64 {
    1.4
}

pub fn default_weather_table() -> BTreeMap<String, f64> {
    BTreeMap::from([
        ("晴".to_string(), 0.0),
        ("多云".to_string(), 0.0),
        ("阴".to_string(), 0.0),
        ("小雨".to_string(), 0.0),
        ("中雨".to_string(), 0.0),
        ("大雨及以上".to_string(), 0.0),
        ("大风".to_string(), 0.0),
        ("寒潮/大幅降温".to_string(), 0.0),
        ("高温".to_string(), 0.0),
    ])
}

pub fn default_prob_tiers() -> ProbTiers {
    ProbTiers {
        high: vec![
            ProbTier {
                min: 95.0,
                coef: 0.6,
            },
            ProbTier {
                min: 85.0,
                coef: 0.7,
            },
            ProbTier {
                min: 75.0,
                coef: 0.8,
            },
            ProbTier {
                min: 65.0,
                coef: 0.9,
            },
            ProbTier {
                min: 55.0,
                coef: 1.0,
            },
        ],
        low: vec![
            ProbTier {
                min: 95.0,
                coef: 1.4,
            },
            ProbTier {
                min: 85.0,
                coef: 1.3,
            },
            ProbTier {
                min: 75.0,
                coef: 1.2,
            },
            ProbTier {
                min: 65.0,
                coef: 1.1,
            },
            ProbTier {
                min: 55.0,
                coef: 1.0,
            },
        ],
    }
}

pub fn default_fetch_config() -> FetchConfig {
    FetchConfig {
        enabled: true,
        stations: default_stations(),
    }
}

impl Default for PowerAdjustConfig {
    fn default() -> Self {
        Self {
            imports: Vec::new(),
            sensitivity: default_sensitivity(),
            coef_min: default_coef_min(),
            coef_max: default_coef_max(),
            weather_table: default_weather_table(),
            prob_tiers: default_prob_tiers(),
            fetch: default_fetch_config(),
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct HourStat {
    pub hour: usize,
    pub n: usize,
    pub n_pos: usize,
    pub n_neg: usize,
    pub n_mid: usize,
    pub p_high: Option<f64>,
    pub p_low: Option<f64>,
    pub avg_spread: Option<f64>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RecRow {
    pub hour: usize,
    pub n: usize,
    pub n_pos: usize,
    pub n_neg: usize,
    pub n_mid: usize,
    pub p_high: Option<f64>,
    pub p_low: Option<f64>,
    pub p_diff: Option<f64>,
    pub avg_spread: Option<f64>,
    pub base: Option<f64>,
    pub weather: Option<f64>,
    pub coef: Option<f64>,
    pub tier: Option<String>,
}

/// Exact decimal ROUND_HALF_UP to 2 decimal places (matches Python `Decimal.quantize("0.01", ROUND_HALF_UP)`).
pub fn round2_half_up(v: f64) -> f64 {
    if !v.is_finite() {
        return v;
    }
    let s = format!("{v}");
    if let Ok(dec) = BigDecimal::from_str(&s) {
        let rounded = dec.with_scale_round(2, RoundingMode::HalfUp);
        if let Some(f) = rounded.to_f64() {
            return if f == 0.0 { 0.0 } else { f };
        }
    }
    let r = (v * 100.0).round() / 100.0;
    if r == 0.0 { 0.0 } else { r }
}

/// Round to 4 decimal places matching Python `round(float(v), 4)` (ties to even), normalizing `-0.0`.
pub fn round4(v: Option<f64>) -> Option<f64> {
    let v = v?;
    if !v.is_finite() {
        return None;
    }
    let r = (v * 10000.0).round_ties_even() / 10000.0;
    Some(if r == 0.0 { 0.0 } else { r })
}

fn format_g(v: f64) -> String {
    if v.fract().abs() < 1e-12 {
        format!("{}", v.round() as i64)
    } else {
        let s = format!("{v:.6}");
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    }
}

/// Compute 24-hour RT-vs-DA spread statistics over `[start, end]`.
pub fn hourly_stats(
    da: &HourlyMap,
    rt: &HourlyMap,
    start: Option<&str>,
    end: Option<&str>,
) -> Vec<HourStat> {
    let common: Vec<&String> = da
        .keys()
        .filter(|d| {
            rt.contains_key(*d)
                && start.is_none_or(|s| d.as_str() >= s)
                && end.is_none_or(|e| d.as_str() <= e)
        })
        .collect();

    let mut stats = Vec::with_capacity(24);
    for h in 0..24 {
        let mut n = 0usize;
        let mut n_pos = 0usize;
        let mut n_neg = 0usize;
        let mut spread_sum = 0.0f64;
        for d in &common {
            if let (Some(a), Some(r)) = (da[*d][h], rt[*d][h]) {
                n += 1;
                let diff = r - a;
                spread_sum += diff;
                if diff > 0.0 {
                    n_pos += 1;
                } else if diff < 0.0 {
                    n_neg += 1;
                }
            }
        }
        let n_mid = n.saturating_sub(n_pos + n_neg);
        let (p_high, p_low, avg_spread) = if n > 0 {
            (
                Some(n_pos as f64 / n as f64),
                Some(n_neg as f64 / n as f64),
                round4(Some(spread_sum / n as f64)),
            )
        } else {
            (None, None, None)
        };
        stats.push(HourStat {
            hour: h,
            n,
            n_pos,
            n_neg,
            n_mid,
            p_high,
            p_low,
            avg_spread,
        });
    }
    stats
}

pub fn tier_match(p: Option<f64>, tiers: &[ProbTier]) -> Option<(f64, f64)> {
    let p = p?;
    let mut best: Option<(f64, f64)> = None;
    for t in tiers {
        if !t.min.is_finite() || !t.coef.is_finite() {
            continue;
        }
        if p * 100.0 >= t.min && best.is_none_or(|(bmin, _)| t.min > bmin) {
            best = Some((t.min, t.coef));
        }
    }
    best
}

pub fn recommend_coefficients(
    stats: &[HourStat],
    cfg: &PowerAdjustConfig,
    weather_adj: f64,
) -> Vec<RecRow> {
    let sens = cfg.sensitivity;
    let cmin = cfg.coef_min;
    let cmax = cfg.coef_max;
    let mut out = Vec::with_capacity(stats.len());

    for s in stats {
        let (Some(p_high), Some(p_low)) = (s.p_high, s.p_low) else {
            out.push(RecRow {
                hour: s.hour,
                n: s.n,
                n_pos: s.n_pos,
                n_neg: s.n_neg,
                n_mid: s.n_mid,
                p_high: None,
                p_low: None,
                p_diff: None,
                avg_spread: s.avg_spread,
                base: None,
                weather: None,
                coef: None,
                tier: None,
            });
            continue;
        };
        if s.n == 0 {
            out.push(RecRow {
                hour: s.hour,
                n: 0,
                n_pos: 0,
                n_neg: 0,
                n_mid: 0,
                p_high: None,
                p_low: None,
                p_diff: None,
                avg_spread: None,
                base: None,
                weather: None,
                coef: None,
                tier: None,
            });
            continue;
        }

        let th = tier_match(Some(p_high), &cfg.prob_tiers.high);
        let tl = tier_match(Some(p_low), &cfg.prob_tiers.low);

        let (tier, base, raw) = if let Some((mn, c)) = th {
            (
                Some(format!("实时高≥{}%→{}", format_g(mn), format_g(c))),
                None,
                c + weather_adj,
            )
        } else if let Some((mn, c)) = tl {
            (
                Some(format!("实时低≥{}%→{}", format_g(mn), format_g(c))),
                None,
                c + weather_adj,
            )
        } else {
            let b = sens * (p_low - p_high);
            (None, Some(b), 1.0 + b + weather_adj)
        };

        let clamped = raw.clamp(cmin, cmax);
        let coef = round2_half_up(clamped);
        out.push(RecRow {
            hour: s.hour,
            n: s.n,
            n_pos: s.n_pos,
            n_neg: s.n_neg,
            n_mid: s.n_mid,
            p_high: Some(p_high),
            p_low: Some(p_low),
            p_diff: Some(p_high - p_low),
            avg_spread: s.avg_spread,
            base,
            weather: Some(weather_adj),
            coef: Some(coef),
            tier,
        });
    }
    out
}
