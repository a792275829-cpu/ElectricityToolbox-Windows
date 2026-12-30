//! Native 2-tab GPUI workbench for Power Adjust Assistant (功率调整助手).
//!
//! - Tab 1 (`系数生成`): single-station focused coefficient generation workbench with
//!   smart on-demand gap fetching from Qingneng, real-time local preview, full-width
//!   2-column 24-hour editable coefficient table with probability bars & clipboard copy,
//!   and a collapsible declaration template panel.
//! - Tab 2 (`参数设置`): algorithm sensitivity, clamping bounds, probability tiers, and
//!   weather adjustment table.

mod tabs_calc;
mod tabs_data;

use super::*;
use crate::theme::{
    MONO_FONT_FAMILY, Palette, UI_FONT_FAMILY, button, column, control, icon, line, quiet,
};
use gpui_kit::component::input::Input;
use std::collections::{BTreeMap, BTreeSet};

pub(super) const TOOL: &str = "power-adjust";
pub(super) const STD_STATIONS: [&str; 3] = ["归湖", "鮀莲", "海风"];
pub(super) const DEFAULT_LOOKBACK_DAYS: i64 = 14; // 15 inclusive days ending yesterday

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum PaTab {
    #[default]
    Generate,
    Settings,
}

impl PaTab {
    const ALL: [(Self, &'static str); 2] =
        [(Self::Generate, "系数生成"), (Self::Settings, "参数设置")];
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum DatePreset {
    Days7,
    #[default]
    Days15,
    Days30,
    Custom,
}

impl DatePreset {
    pub(super) const PILLS: [(Self, &'static str); 4] = [
        (Self::Days7, "近7天"),
        (Self::Days15, "近15天"),
        (Self::Days30, "近30天"),
        (Self::Custom, "自定义"),
    ];

    pub(super) fn lookback_days(self) -> Option<i64> {
        match self {
            Self::Days7 => Some(6),
            Self::Days15 => Some(14),
            Self::Days30 => Some(29),
            Self::Custom => None,
        }
    }
}

/// Summary of local price-data coverage against the currently selected date range.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct PaCoverage {
    pub can_fetch: bool,
    pub invalid_range: bool,
    pub is_all_mode: bool,
    pub total_days: usize,
    pub covered_days: usize,
    pub missing_count: usize,
    /// Minimal `(start, end)` span covering missing days (for on-demand gap fetch).
    pub missing_dates: Vec<String>,
}

pub(super) fn yesterday_iso() -> String {
    let today = jiff::ZonedDateTime::now().date().to_string();
    crate::theme::shift_date(&today, -1)
}

fn enumerate_dates_inclusive(start: &str, end: &str) -> Option<Vec<String>> {
    let mut cur = start.parse::<jiff::civil::Date>().ok()?;
    let end_d = end.parse::<jiff::civil::Date>().ok()?;
    if cur > end_d {
        return None;
    }
    let mut out = Vec::new();
    // Guard against absurd ranges (> 10 years) in UI preview loops.
    for _ in 0..3660 {
        out.push(cur.to_string());
        if cur == end_d {
            break;
        }
        cur = cur.checked_add(jiff::Span::new().days(1)).ok()?;
    }
    Some(out)
}

pub(super) fn analyze_date_coverage(
    company: &str,
    start_raw: &str,
    end_raw: &str,
    local_dates: &BTreeSet<String>,
    yesterday: &str,
) -> PaCoverage {
    let can_fetch = STD_STATIONS.contains(&company);
    let start = start_raw.trim();
    let end = end_raw.trim();

    if start.is_empty() && end.is_empty() {
        let covered = local_dates.len();
        let default_start = crate::theme::shift_date(yesterday, -DEFAULT_LOOKBACK_DAYS);
        let gap_span = match local_dates.iter().next_back() {
            Some(max_local) if max_local.as_str() >= yesterday => None,
            Some(max_local) => {
                let next_day = crate::theme::shift_date(max_local, 1);
                if !next_day.is_empty() && next_day.as_str() <= yesterday {
                    Some((next_day, yesterday.to_owned()))
                } else {
                    None
                }
            }
            None => Some((default_start, yesterday.to_owned())),
        };
        let missing_dates = gap_span
            .as_ref()
            .and_then(|(s, e)| enumerate_dates_inclusive(s, e))
            .unwrap_or_default();
        return PaCoverage {
            can_fetch,
            invalid_range: false,
            is_all_mode: true,
            total_days: covered,
            covered_days: covered,
            missing_count: missing_dates.len(),
            missing_dates,
        };
    }

    let (eff_start, eff_end) = match (!start.is_empty(), !end.is_empty()) {
        (true, true) => (start.to_owned(), end.to_owned()),
        (true, false) => {
            let end_eff = if start <= yesterday {
                yesterday.to_owned()
            } else {
                start.to_owned()
            };
            (start.to_owned(), end_eff)
        }
        (false, true) => (
            crate::theme::shift_date(end, -DEFAULT_LOOKBACK_DAYS),
            end.to_owned(),
        ),
        (false, false) => unreachable!(),
    };

    let Some(days) = enumerate_dates_inclusive(&eff_start, &eff_end) else {
        return PaCoverage {
            can_fetch,
            invalid_range: true,
            is_all_mode: false,
            total_days: 0,
            covered_days: 0,
            missing_count: 0,
            missing_dates: Vec::new(),
        };
    };

    let total_days = days.len();
    let missing_dates: Vec<_> = days
        .into_iter()
        .filter(|d| !local_dates.contains(d))
        .collect();
    let missing_count = missing_dates.len();
    let covered_days = total_days.saturating_sub(missing_count);
    PaCoverage {
        can_fetch,
        invalid_range: false,
        is_all_mode: false,
        total_days,
        covered_days,
        missing_count,
        missing_dates,
    }
}

pub struct PowerAdjustState {
    pub tab: PaTab,
    pub loaded: bool,
    pub loading: bool,
    pub state: Value,
    pub observed_fetch_task: String,
    pub open_menu: Option<&'static str>,

    // Active station & shared date filter (defaults to last 15 days ending yesterday)
    pub active_company: String,
    pub work_dates: [Entity<InputState>; 2],
    pub work_preset: DatePreset,

    // 24h coefficient generation controls & inline per-hour overrides
    pub rec_weather: String,
    pub rec_extra: Entity<InputState>,
    pub pv_night_fixed_one: bool,
    pub rec_result: Value,
    pub coef_overrides: BTreeMap<usize, f64>,
    pub coef_inputs: Vec<Entity<InputState>>,
    pub syncing_inputs: bool,

    // Tab 2: Settings (algorithm parameters)
    pub param_sens: Entity<InputState>,
    pub param_min: Entity<InputState>,
    pub param_max: Entity<InputState>,
    pub tier_high: Vec<(Entity<InputState>, Entity<InputState>)>,
    pub tier_low: Vec<(Entity<InputState>, Entity<InputState>)>,
    pub weather_rows: Vec<(Entity<InputState>, Entity<InputState>)>,
    pub new_weather_name: Entity<InputState>,
}

pub(super) fn make_input(
    value: &str,
    placeholder: &str,
    masked: bool,
    window: &mut Window,
    cx: &mut Context<Pilot>,
) -> Entity<InputState> {
    let placeholder = placeholder.to_owned();
    let input = cx.new(|cx| {
        let state = InputState::new(window, cx).placeholder(placeholder);
        if masked { state.masked(true) } else { state }
    });
    if !value.is_empty() {
        input.update(cx, |s, cx| s.set_value(value.to_owned(), window, cx));
    }
    cx.observe(&input, |_, _, cx| cx.notify()).detach();
    input
}

impl PowerAdjustState {
    pub fn new(window: &mut Window, cx: &mut Context<Pilot>) -> Self {
        let yesterday = yesterday_iso();
        let start_15 = crate::theme::shift_date(&yesterday, -DEFAULT_LOOKBACK_DAYS);
        let init_dates = [start_15, yesterday];

        let work_dates: [Entity<InputState>; 2] = std::array::from_fn(|idx| {
            let inp = make_input(&init_dates[idx], "YYYY-MM-DD", false, window, cx);
            Pilot::bind_date(&inp, window, cx).detach();
            cx.subscribe_in(
                &inp,
                window,
                |view, entity, event: &InputEvent, window, cx| {
                    if view.power_adjust.syncing_inputs {
                        return;
                    }
                    match event {
                        InputEvent::Blur | InputEvent::PressEnter { .. } => {
                            view.power_adjust.work_preset = DatePreset::Custom;
                            view.pa_refresh_workspace(window, cx);
                        }
                        InputEvent::Change => {
                            let raw = entity.read(cx).value().trim().to_owned();
                            if raw.is_empty() || raw.parse::<jiff::civil::Date>().is_ok() {
                                view.power_adjust.work_preset = DatePreset::Custom;
                                view.pa_refresh_workspace(window, cx);
                            }
                        }
                        _ => {}
                    }
                },
            )
            .detach();
            inp
        });

        let rec_extra = make_input("0", "0", false, window, cx);
        cx.subscribe_in(
            &rec_extra,
            window,
            |view, _, event: &InputEvent, window, cx| {
                if !view.power_adjust.syncing_inputs
                    && matches!(
                        event,
                        InputEvent::Change | InputEvent::Blur | InputEvent::PressEnter { .. }
                    )
                {
                    let raw = view
                        .power_adjust
                        .rec_extra
                        .read(cx)
                        .value()
                        .trim()
                        .to_owned();
                    if raw.is_empty() || raw.parse::<f64>().is_ok_and(f64::is_finite) {
                        view.pa_run_recommend(window, cx);
                    }
                }
            },
        )
        .detach();

        let coef_inputs: Vec<Entity<InputState>> = (0..24)
            .map(|hour| {
                let inp = make_input("", "-", false, window, cx);
                cx.subscribe(&inp, move |view, entity, event: &InputEvent, cx| {
                    if view.power_adjust.syncing_inputs {
                        return;
                    }
                    if matches!(
                        event,
                        InputEvent::Change | InputEvent::Blur | InputEvent::PressEnter { .. }
                    ) {
                        let raw = entity.read(cx).value().trim().to_owned();
                        view.pa_on_coef_input_changed(hour, &raw);
                        cx.notify();
                    }
                })
                .detach();
                inp
            })
            .collect();

        Self {
            tab: PaTab::Generate,
            loaded: false,
            loading: false,
            state: Value::Null,
            observed_fetch_task: String::new(),
            open_menu: None,

            active_company: String::new(),
            work_dates,
            work_preset: DatePreset::Days15,

            rec_weather: "晴".into(),
            rec_extra,
            pv_night_fixed_one: true,
            rec_result: Value::Null,
            coef_overrides: BTreeMap::new(),
            coef_inputs,
            syncing_inputs: false,

            param_sens: make_input("1", "1.0", false, window, cx),
            param_min: make_input("0.6", "0.6", false, window, cx),
            param_max: make_input("1.4", "1.4", false, window, cx),
            tier_high: Vec::new(),
            tier_low: Vec::new(),
            weather_rows: Vec::new(),
            new_weather_name: make_input("", "新天气名称", false, window, cx),
        }
    }
}

pub(super) fn card(p: Palette) -> Div {
    column()
        .gap_3()
        .p(px(14.))
        .rounded(px(8.))
        .border_1()
        .border_color(rgb(p.border))
        .bg(rgb(p.subtle))
}

pub(super) fn card_title(title: &str, subtitle: &str, p: Palette) -> Div {
    line()
        .justify_between()
        .gap_2()
        .flex_wrap()
        .child(
            div()
                .text_size(px(14.))
                .font_weight(FontWeight::SEMIBOLD)
                .text_color(rgb(p.text))
                .child(title.to_owned()),
        )
        .when(!subtitle.is_empty(), |row| {
            row.child(
                div()
                    .text_size(px(12.))
                    .text_color(rgb(p.muted))
                    .child(subtitle.to_owned()),
            )
        })
}

pub(super) fn text_box(input: &Entity<InputState>, width: f32, p: Palette) -> Div {
    line()
        .w(px(width))
        .h(px(30.))
        .rounded(px(6.))
        .border_1()
        .border_color(rgb(p.border))
        .bg(rgb(p.surface))
        .child(Input::new(input).appearance(false))
}

pub(super) fn fmt_f(v: &Value, decimals: usize) -> String {
    match v.as_f64() {
        Some(n) if n.is_finite() => format!("{n:.decimals$}"),
        _ => "-".into(),
    }
}

pub(super) fn fmt_signed(v: &Value, decimals: usize) -> String {
    match v.as_f64() {
        Some(n) if n.is_finite() => format!("{n:+.decimals$}"),
        _ => "-".into(),
    }
}

pub(super) fn fmt_pct_compact(v: &Value) -> String {
    match v.as_f64() {
        Some(n) if n.is_finite() => format!("{:.0}%", n * 100.0),
        _ => "-".into(),
    }
}

pub(super) fn fmt_compact(v: &Value) -> String {
    match v.as_f64() {
        Some(n) if n.is_finite() => {
            if n.fract().abs() < 1e-6 && n.abs() < 1e12 {
                format!("{}", n.round() as i64)
            } else {
                let s = format!("{n:.4}");
                s.trim_end_matches('0').trim_end_matches('.').to_string()
            }
        }
        _ => String::new(),
    }
}

pub(super) fn pill_checkbox(
    id: impl Into<ElementId>,
    label: &str,
    checked: bool,
    disabled: bool,
    p: Palette,
) -> Stateful<Div> {
    let color = if disabled {
        p.muted
    } else if checked {
        p.accent
    } else {
        p.secondary
    };
    let path = if checked {
        "M2 2h12v12H2zM5 8l2 2 4-4"
    } else {
        "M2 2h12v12H2z"
    };
    control(id, label.to_owned().into(), p, false, disabled)
        .role(Role::CheckBox)
        .aria_selected(checked)
        .h(px(30.))
        .px_2()
        .gap(px(6.))
        .border_color(rgb(if checked && !disabled {
            p.accent
        } else {
            p.border
        }))
        .bg(rgb(if checked && !disabled {
            p.selection
        } else {
            p.surface
        }))
        .text_color(rgb(color))
        .child(icon(path, color))
        .child(label.to_owned())
}

impl Pilot {
    pub(crate) fn open_power_adjust(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if !self.power_adjust.loaded && !self.power_adjust.loading {
            self.load_power_adjust_state(false, window, cx);
        }
    }

    pub(crate) fn close_power_adjust_popups(&mut self) -> bool {
        self.power_adjust.open_menu.take().is_some()
    }

    pub(crate) fn observe_power_adjust(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let finished = rows(&self.tasks)
            .iter()
            .rev()
            .find(|task| task["tool_id"] == TOOL && !active(task));
        if let Some(task) = finished {
            let tid = text(&task["id"]);
            if tid == self.power_adjust.observed_fetch_task {
                return;
            }
            self.power_adjust.observed_fetch_task = tid.to_owned();
            if task["state"] == "succeeded" {
                self.load_power_adjust_state(true, window, cx);
            }
        }
    }

    pub(super) fn pa_is_haifeng(&self, company: &str) -> bool {
        company == "海风"
    }

    pub(super) fn pa_effective_algo_coef(&self, hour: usize) -> Option<f64> {
        let is_haifeng = self.pa_is_haifeng(&self.power_adjust.active_company);
        if !is_haifeng && self.power_adjust.pv_night_fixed_one && (hour <= 5 || hour >= 19) {
            return Some(1.0);
        }
        rows(&self.power_adjust.rec_result["recs"])
            .iter()
            .find(|r| r["hour"].as_u64() == Some(hour as u64))
            .and_then(|r| r["coef"].as_f64())
    }

    pub(super) fn pa_final_coef(&self, hour: usize) -> Option<f64> {
        self.power_adjust
            .coef_overrides
            .get(&hour)
            .copied()
            .or_else(|| self.pa_effective_algo_coef(hour))
    }

    pub(super) fn pa_on_coef_input_changed(&mut self, hour: usize, raw: &str) {
        if raw.is_empty() {
            self.power_adjust.coef_overrides.remove(&hour);
            return;
        }
        let Ok(val) = raw.parse::<f64>() else {
            return;
        };
        if !val.is_finite() || val <= 0.0 || val > 5.0 {
            return;
        }
        if let Some(algo) = self.pa_effective_algo_coef(hour) {
            if (val - algo).abs() <= 1e-4 {
                self.power_adjust.coef_overrides.remove(&hour);
                return;
            }
        }
        self.power_adjust.coef_overrides.insert(hour, val);
    }

    pub(super) fn pa_sync_coef_inputs(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.power_adjust.syncing_inputs = true;
        for h in 0..24 {
            let display = self
                .pa_final_coef(h)
                .map(|v| format!("{v:.2}"))
                .unwrap_or_default();
            if let Some(inp) = self.power_adjust.coef_inputs.get(h) {
                if inp.read(cx).value().trim() != display {
                    inp.update(cx, |s, cx| s.set_value(display, window, cx));
                }
            }
        }
        self.power_adjust.syncing_inputs = false;
    }

    pub(super) fn pa_local_price_dates(&self, company: &str) -> BTreeSet<String> {
        let mut set = BTreeSet::new();
        if let Some(arr) = self.power_adjust.state["_price_range"][company]["dates"].as_array() {
            for v in arr {
                if let Some(s) = v.as_str() {
                    if !s.is_empty() {
                        set.insert(s.to_owned());
                    }
                }
            }
        }
        set
    }

    pub(super) fn pa_current_coverage(&self, cx: &Context<Self>) -> PaCoverage {
        let comp = self.power_adjust.active_company.as_str();
        let start = self.power_adjust.work_dates[0]
            .read(cx)
            .value()
            .trim()
            .to_owned();
        let end = self.power_adjust.work_dates[1]
            .read(cx)
            .value()
            .trim()
            .to_owned();
        let local_dates = self.pa_local_price_dates(comp);
        analyze_date_coverage(comp, &start, &end, &local_dates, &yesterday_iso())
    }

    /// Primary workflow action: generate 24h forecast coefficients for the active station.
    /// Fetch only when the selected station has gaps and supports Qingneng.
    pub(super) fn pa_generate_coefficients(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.error.clear();
        self.call(
            "power_adjust.reload",
            json!({}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(state) => {
                    view.power_adjust.state = state;
                    view.pa_generate_from_disk(window, cx);
                }
                Err(error) => view.error = error,
            },
        );
    }

    fn pa_generate_from_disk(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let comp = self.power_adjust.active_company.clone();
        if comp.is_empty() {
            self.error = "请先选择场站。".into();
            return;
        }
        if let Some(error) = self.power_adjust.state["_sheet_errors"][&comp].as_str() {
            let message = format!("「{comp}」{error}");
            self.power_adjust.rec_result = Value::Null;
            self.pa_sync_coef_inputs(window, cx);
            self.error = message;
            return;
        }
        let cov = self.pa_current_coverage(cx);
        if cov.invalid_range {
            self.error = "结束日期不能早于开始日期，请检查分析区间。".into();
            return;
        }

        if let (true, Some(fetch_start), Some(fetch_end)) = (
            cov.can_fetch,
            cov.missing_dates.first(),
            cov.missing_dates.last(),
        ) {
            let values = json!({
                "start_date": fetch_start,
                "end_date": fetch_end,
                "fetch_dates": cov.missing_dates,
                "guihu_selected": comp == "归湖",
                "tuolian_selected": comp == "鮀莲",
                "haifeng_selected": comp == "海风",
            });
            self.prepare_action(
                TOOL.into(),
                "fetch".into(),
                values,
                String::new(),
                window,
                cx,
            );
            return;
        }

        // Local coverage is already complete (or custom station): compute immediately.
        let has_price = self.power_adjust.state["_price"][&comp] == true;
        if !has_price {
            self.error = format!("「{comp}」暂无清能电价数据，请检查场站设置。");
            return;
        }
        self.pa_run_recommend(window, cx);
    }

    pub(super) fn pa_copy_coefs(&mut self, cx: &mut Context<Self>) {
        let mut lines = Vec::with_capacity(24);
        for h in 0..24 {
            if let Some(val) = self.pa_final_coef(h) {
                lines.push(format!("{val:.2}"));
            }
        }
        if lines.len() != 24 {
            self.error = "当前暂无完整的 24 小时预测系数可复制。".into();
            return;
        }
        cx.write_to_clipboard(ClipboardItem::new_string(lines.join("\n")));
    }

    pub(super) fn load_power_adjust_state(
        &mut self,
        reload: bool,
        window: &Window,
        cx: &Context<Self>,
    ) {
        self.power_adjust.loading = true;
        let method = if reload {
            "power_adjust.reload"
        } else {
            "power_adjust.state"
        };
        self.call(method, json!({}), window, cx, |view, result, window, cx| {
            view.power_adjust.loading = false;
            match result {
                Ok(state) => view.apply_pa_state(state, window, cx),
                Err(error) => view.error = error,
            }
        });
    }

    pub(super) fn apply_pa_state(
        &mut self,
        state: Value,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let companies: Vec<String> = rows(&state["companies"])
            .iter()
            .filter_map(|v| v.as_str().map(String::from))
            .collect();
        let price_companies: Vec<String> = state["_price"]
            .as_object()
            .map(|m| m.keys().cloned().collect())
            .unwrap_or_default();

        let current = self.power_adjust.active_company.clone();
        let next_company = if !current.is_empty()
            && (STD_STATIONS.contains(&current.as_str())
                || price_companies.contains(&current)
                || companies.contains(&current))
        {
            current
        } else {
            STD_STATIONS
                .iter()
                .map(|s| (*s).to_string())
                .find(|s| price_companies.contains(s))
                .or_else(|| price_companies.first().cloned())
                .or_else(|| companies.first().cloned())
                .unwrap_or_else(|| STD_STATIONS[0].to_owned())
        };

        if next_company != self.power_adjust.active_company {
            self.power_adjust.active_company = next_company;
            self.power_adjust.coef_overrides.clear();
        }

        if let Some(wt) = state["weather_table"].as_object() {
            if !wt.contains_key(&self.power_adjust.rec_weather) {
                self.power_adjust.rec_weather =
                    wt.keys().next().cloned().unwrap_or_else(|| "晴".into());
            }
        }

        self.sync_pa_settings_inputs(&state, window, cx);
        self.power_adjust.state = state;
        self.power_adjust.loaded = true;

        self.pa_refresh_workspace(window, cx);
    }

    /// Refreshes the 24h coefficient preview for the active station & date filter.
    pub(super) fn pa_refresh_workspace(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let comp = self.power_adjust.active_company.clone();
        if comp.is_empty() {
            self.power_adjust.rec_result = Value::Null;
            self.pa_sync_coef_inputs(window, cx);
            return;
        }
        let has_price = self.power_adjust.state["_price"][&comp] == true;
        if has_price {
            self.pa_run_recommend(window, cx);
        } else {
            self.power_adjust.rec_result = Value::Null;
            self.pa_sync_coef_inputs(window, cx);
        }
    }

    pub(super) fn pa_select_company(
        &mut self,
        company: String,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.power_adjust.active_company == company {
            return;
        }
        self.power_adjust.active_company = company;
        self.power_adjust.coef_overrides.clear();
        self.pa_refresh_workspace(window, cx);
    }

    pub(super) fn pa_apply_date_preset(
        &mut self,
        preset: DatePreset,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.power_adjust.work_preset = preset;
        let Some(days) = preset.lookback_days() else {
            return;
        };
        let end_val = yesterday_iso();
        let start_val = crate::theme::shift_date(&end_val, -days);

        self.power_adjust.syncing_inputs = true;
        self.power_adjust.work_dates[0].update(cx, |i, cx| i.set_value(start_val, window, cx));
        self.power_adjust.work_dates[1].update(cx, |i, cx| i.set_value(end_val, window, cx));
        self.power_adjust.syncing_inputs = false;
    }

    pub(super) fn sync_pa_settings_inputs(
        &mut self,
        state: &Value,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let sens = fmt_compact(&state["sensitivity"]);
        let cmin = fmt_compact(&state["coef_min"]);
        let cmax = fmt_compact(&state["coef_max"]);
        self.power_adjust.param_sens.update(cx, |i, cx| {
            i.set_value(if sens.is_empty() { "1".into() } else { sens }, window, cx)
        });
        self.power_adjust.param_min.update(cx, |i, cx| {
            i.set_value(
                if cmin.is_empty() { "0.6".into() } else { cmin },
                window,
                cx,
            )
        });
        self.power_adjust.param_max.update(cx, |i, cx| {
            i.set_value(
                if cmax.is_empty() { "1.4".into() } else { cmax },
                window,
                cx,
            )
        });

        let build_tiers = |arr: &[Value], window: &mut Window, cx: &mut Context<Self>| {
            arr.iter()
                .map(|t| {
                    (
                        make_input(&fmt_compact(&t["min"]), "阈值%", false, window, cx),
                        make_input(&fmt_compact(&t["coef"]), "系数", false, window, cx),
                    )
                })
                .collect::<Vec<_>>()
        };
        self.power_adjust.tier_high = build_tiers(rows(&state["prob_tiers"]["high"]), window, cx);
        self.power_adjust.tier_low = build_tiers(rows(&state["prob_tiers"]["low"]), window, cx);

        self.power_adjust.weather_rows = state["weather_table"]
            .as_object()
            .map(|m| {
                m.iter()
                    .map(|(k, v)| {
                        (
                            make_input(k, "天气名称", false, window, cx),
                            make_input(&fmt_compact(v), "0", false, window, cx),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default();
    }

    pub(super) fn pa_station_list(&self) -> Vec<String> {
        let mut list: Vec<String> = STD_STATIONS.iter().map(|s| (*s).to_string()).collect();
        for c in rows(&self.power_adjust.state["companies"]) {
            if let Some(s) = c.as_str() {
                if !s.is_empty() && !list.iter().any(|x| x == s) {
                    list.push(s.to_owned());
                }
            }
        }
        list
    }

    pub(super) fn pa_select_box(
        &self,
        menu_id: &'static str,
        current: &str,
        placeholder: &str,
        options: Vec<(String, String)>,
        width: f32,
        p: Palette,
        on_pick: impl Fn(&mut Self, String, &mut Window, &mut Context<Self>) + 'static,
        cx: &Context<Self>,
    ) -> Div {
        let is_open = self.power_adjust.open_menu == Some(menu_id);
        let label = options
            .iter()
            .find(|(val, _)| val == current)
            .map(|(_, lbl)| lbl.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(if current.is_empty() {
                placeholder
            } else {
                current
            })
            .to_owned();
        let on_pick = std::rc::Rc::new(on_pick);

        div()
            .relative()
            .w(px(width))
            .child(
                control(menu_id, label.clone().into(), p, false, false)
                    .w_full()
                    .h(px(30.))
                    .px(px(9.))
                    .justify_between()
                    .gap_1()
                    .rounded(px(6.))
                    .border_color(rgb(if is_open { p.accent } else { p.border }))
                    .bg(rgb(p.surface))
                    .text_color(rgb(if current.is_empty() { p.muted } else { p.text }))
                    .child(div().truncate().flex_1().text_left().child(label))
                    .child(icon("m4 6 4 4 4-4", p.muted))
                    .on_click(cx.listener(move |view, _, _, cx| {
                        view.power_adjust.open_menu =
                            if view.power_adjust.open_menu == Some(menu_id) {
                                None
                            } else {
                                Some(menu_id)
                            };
                        cx.notify();
                    })),
            )
            .when(is_open, |container| {
                let mut list = column()
                    .id((menu_id, 1usize))
                    .w(px(width.max(150.)))
                    .max_h(px(260.))
                    .overflow_y_scroll()
                    .p_1()
                    .gap(px(2.))
                    .rounded(px(8.))
                    .border_1()
                    .border_color(rgb(p.strong))
                    .bg(rgb(p.surface))
                    .shadow_lg()
                    .occlude()
                    .on_mouse_down_out(cx.listener(|view, _, _, cx| {
                        view.power_adjust.open_menu = None;
                        cx.notify();
                    }));
                if options.is_empty() {
                    list = list.child(
                        div()
                            .px_2()
                            .py_1()
                            .text_size(px(12.))
                            .text_color(rgb(p.muted))
                            .child("暂无可选项"),
                    );
                } else {
                    for (idx, (val, lbl)) in options.into_iter().enumerate() {
                        let selected = val == current;
                        let pick = on_pick.clone();
                        list = list.child(
                            quiet((menu_id, idx + 10), lbl, p, false)
                                .w_full()
                                .h(px(28.))
                                .justify_start()
                                .px_2()
                                .when(selected, |row| {
                                    row.bg(rgb(p.selection))
                                        .text_color(rgb(p.accent))
                                        .font_weight(FontWeight::SEMIBOLD)
                                })
                                .on_click(cx.listener(move |view, _, window, cx| {
                                    view.power_adjust.open_menu = None;
                                    pick(view, val.clone(), window, cx);
                                    cx.notify();
                                })),
                        );
                    }
                }
                container.child(div().absolute().left_0().top(px(33.)).child(deferred(
                    anchored().snap_to_window_with_margin(px(8.)).child(list),
                )))
            })
    }

    pub(crate) fn render_power_adjust(
        &self,
        padding: Pixels,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let override_count = self.power_adjust.coef_overrides.len();

        let tab_bar = line()
            .px(padding)
            .pt(px(12.))
            .pb(px(10.))
            .gap_2()
            .justify_between()
            .flex_wrap()
            .border_b_1()
            .border_color(rgb(p.border_subtle))
            .child(
                line()
                    .p(px(2.))
                    .gap(px(2.))
                    .rounded(px(8.))
                    .border_1()
                    .border_color(rgb(p.border))
                    .bg(rgb(p.subtle))
                    .children(PaTab::ALL.into_iter().map(|(tab, label)| {
                        let selected = self.power_adjust.tab == tab;
                        let badge = match tab {
                            PaTab::Generate if override_count > 0 => {
                                Some((format!("微调{override_count}"), p.warning))
                            }
                            _ => None,
                        };
                        quiet(label, label, p, false)
                            .h(px(28.))
                            .px(px(12.))
                            .gap(px(5.))
                            .when(selected, |b| {
                                b.bg(rgb(p.selection))
                                    .text_color(rgb(p.accent))
                                    .font_weight(FontWeight::SEMIBOLD)
                            })
                            .when_some(badge, |b, (text, color)| {
                                b.child(
                                    div()
                                        .px(px(5.))
                                        .rounded(px(4.))
                                        .text_size(px(10.5))
                                        .bg(rgb(if selected { p.surface } else { p.hover }))
                                        .text_color(rgb(color))
                                        .child(text),
                                )
                            })
                            .on_click(cx.listener(move |view, _, window, cx| {
                                view.power_adjust.tab = tab;
                                view.power_adjust.open_menu = None;
                                view.date_picker = None;
                                if tab == PaTab::Generate {
                                    view.pa_refresh_workspace(window, cx);
                                }
                                cx.notify();
                            }))
                    })),
            );

        let body = match self.power_adjust.tab {
            PaTab::Generate => self.render_pa_generate_page(p, cx),
            PaTab::Settings => self.render_pa_settings(p, cx),
        };

        column().flex_1().min_h_0().min_w_0().child(tab_bar).child(
            column()
                .id("pa-scroll-body")
                .flex_1()
                .min_h_0()
                .overflow_y_scroll()
                .px(padding)
                .py(px(14.))
                .gap(px(14.))
                .child(body),
        )
    }

    /// Strict 1:1 dock action mapping per active tab (zero duplicate buttons):
    /// - `系数生成`: exports only (`导出计算过程`, primary `导出申报表`)
    /// - `参数设置`: reset defaults + save parameters
    pub(crate) fn power_adjust_dock(&self, actions: Div, p: Palette, cx: &Context<Self>) -> Div {
        let disabled = self.busy() || self.backend.is_disconnected();
        let comp = self.power_adjust.active_company.as_str();
        let has_active_price = !comp.is_empty() && self.power_adjust.state["_price"][comp] == true;

        match self.power_adjust.tab {
            PaTab::Generate => actions
                .child(
                    button(
                        "pa-dock-rec-exp",
                        "导出计算过程 (.xlsx)",
                        p,
                        false,
                        disabled || !has_active_price,
                    )
                    .h(px(34.))
                    .px(px(14.))
                    .on_click(cx.listener(|view, _, window, cx| {
                        view.pa_export_rec(window, cx);
                    })),
                )
                .child(
                    button(
                        "pa-dock-decl",
                        "导出申报表 (.xlsx)",
                        p,
                        true,
                        disabled || !has_active_price,
                    )
                    .h(px(34.))
                    .px(px(16.))
                    .on_click(cx.listener(|view, _, window, cx| {
                        view.pa_export_decl(window, cx);
                    })),
                ),
            PaTab::Settings => actions
                .child(
                    button("pa-dock-reset", "恢复默认参数", p, false, disabled)
                        .h(px(34.))
                        .px(px(14.))
                        .on_click(cx.listener(|view, _, window, cx| {
                            view.pa_reset_defaults(window, cx);
                        })),
                )
                .child(
                    button("pa-dock-save", "保存全部参数", p, true, disabled)
                        .h(px(34.))
                        .px(px(16.))
                        .on_click(cx.listener(|view, _, window, cx| {
                            view.pa_save_params(window, cx);
                        })),
                ),
        }
    }

    pub(crate) fn power_adjust_overlay(
        &self,
        _p: Palette,
        _cx: &Context<Self>,
    ) -> Option<Stateful<Div>> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::analyze_date_coverage;
    use std::collections::BTreeSet;

    #[test]
    fn coverage_fetches_only_missing_days() {
        let local = dates(&["2026-05-01", "2026-05-03", "2026-05-05"]);
        let cov = analyze_date_coverage("归湖", "2026-05-01", "2026-05-05", &local, "2026-05-05");
        assert_eq!(
            cov.missing_dates,
            ["2026-05-02", "2026-05-04"]
        );
    }

    fn dates(list: &[&str]) -> BTreeSet<String> {
        list.iter().map(|s| (*s).to_owned()).collect()
    }

    #[test]
    fn coverage_detects_missing_tail_days_only() {
        let local = dates(&["2026-05-01", "2026-05-02", "2026-05-03"]);
        let cov = analyze_date_coverage("归湖", "2026-05-01", "2026-05-05", &local, "2026-05-05");
        assert!(cov.can_fetch);
        assert!(!cov.invalid_range);
        assert_eq!(cov.total_days, 5);
        assert_eq!(cov.covered_days, 3);
        assert_eq!(cov.missing_count, 2);
        assert_eq!(
            cov.missing_dates,
            ["2026-05-04", "2026-05-05"]
        );
    }

    #[test]
    fn coverage_complete_range_requires_no_fetch() {
        let local = dates(&["2026-05-01", "2026-05-02", "2026-05-03"]);
        let cov = analyze_date_coverage("鮀莲", "2026-05-01", "2026-05-03", &local, "2026-05-05");
        assert_eq!(cov.missing_count, 0);
        assert_eq!(cov.covered_days, 3);
        assert!(cov.missing_dates.is_empty());
    }

    #[test]
    fn coverage_all_mode_fetches_only_days_after_local_max() {
        let local = dates(&["2026-05-01", "2026-05-02"]);
        let cov = analyze_date_coverage("海风", "", "", &local, "2026-05-05");
        assert!(cov.is_all_mode);
        assert_eq!(cov.covered_days, 2);
        assert_eq!(cov.missing_count, 3);
        assert_eq!(
            cov.missing_dates,
            ["2026-05-03", "2026-05-04", "2026-05-05"]
        );
    }

    #[test]
    fn coverage_custom_station_marks_can_fetch_false() {
        let local = dates(&["2026-05-01"]);
        let cov = analyze_date_coverage("测试站", "2026-05-01", "2026-05-03", &local, "2026-05-05");
        assert!(!cov.can_fetch);
        assert_eq!(cov.missing_count, 2);
    }

    #[test]
    fn coverage_rejects_inverted_range() {
        let local = dates(&[]);
        let cov = analyze_date_coverage("归湖", "2026-05-10", "2026-05-01", &local, "2026-05-10");
        assert!(cov.invalid_range);
        assert!(cov.missing_dates.is_empty());
    }
}
