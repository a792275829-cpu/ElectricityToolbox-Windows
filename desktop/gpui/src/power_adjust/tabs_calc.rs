//! Tab 1 (`系数生成`): compact top generation control card (station, date presets,
//! weather/extra modifiers, coverage status, integrated smart-gap-fetch Generate button),
//! hero full-width 2-column 24-hour editable coefficient table with probability bars and
//! clipboard copy, plus export RPCs.

use super::*;

impl Pilot {
    pub(super) fn pa_overrides_json(&self) -> Value {
        let mut map = serde_json::Map::new();
        for (&h, &v) in &self.power_adjust.coef_overrides {
            map.insert(h.to_string(), json!(v));
        }
        Value::Object(map)
    }

    pub(super) fn pa_run_recommend(&mut self, window: &Window, cx: &Context<Self>) {
        let company = self.power_adjust.active_company.clone();
        if company.is_empty() {
            return;
        }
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
        let weather = self.power_adjust.rec_weather.clone();
        let extra = self
            .power_adjust
            .rec_extra
            .read(cx)
            .value()
            .trim()
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite())
            .unwrap_or(0.0);
        self.call(
            "power_adjust.recommend",
            json!({
                "company": company,
                "start": start,
                "end": end,
                "weather": weather,
                "extra": extra,
            }),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(data) => {
                    view.power_adjust.rec_result = data;
                    view.pa_sync_coef_inputs(window, cx);
                }
                Err(error) => {
                    view.power_adjust.rec_result = Value::Null;
                    view.pa_sync_coef_inputs(window, cx);
                    view.error = error;
                }
            },
        );
    }

    pub(super) fn pa_export_rec(&self, window: &Window, cx: &Context<Self>) {
        let company = self.power_adjust.active_company.clone();
        if company.is_empty() {
            return;
        }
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
        let weather = self.power_adjust.rec_weather.clone();
        let extra = self
            .power_adjust
            .rec_extra
            .read(cx)
            .value()
            .trim()
            .parse::<f64>()
            .unwrap_or(0.0);
        let pv_night = self.power_adjust.pv_night_fixed_one;
        let overrides = self.pa_overrides_json();
        let today = jiff::ZonedDateTime::now().date();
        let default_name = format!("{company}_系数计算过程_{today}.xlsx");
        let downloads = paths::downloads_dir();
        let picked = platform::save_file(
            window,
            "导出系数计算过程",
            Some(&downloads),
            Some(&default_name),
            &["xlsx"],
        );
        cx.spawn_in(window, async move |view, cx| {
            if let Some(path) = picked.await {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.call(
                        "power_adjust.export_rec",
                        json!({
                            "company": company,
                            "start": start,
                            "end": end,
                            "weather": weather,
                            "extra": extra,
                            "pv_night_fixed_one": pv_night,
                            "overrides": overrides,
                            "save_path": path,
                        }),
                        window,
                        cx,
                        |view, result, _, _| match result {
                            Ok(_) => {}
                            Err(error) => view.error = error,
                        },
                    );
                });
            }
        })
        .detach();
    }

    pub(super) fn pa_export_decl(&self, window: &Window, cx: &Context<Self>) {
        let company = self.power_adjust.active_company.clone();
        if company.is_empty() {
            return;
        }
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
        let weather = self.power_adjust.rec_weather.clone();
        let extra = self
            .power_adjust
            .rec_extra
            .read(cx)
            .value()
            .trim()
            .parse::<f64>()
            .unwrap_or(0.0);
        let suggested = text(&self.power_adjust.rec_result["suggested_name"]).to_owned();
        let pv_night = self.power_adjust.pv_night_fixed_one;
        let overrides = self.pa_overrides_json();
        let downloads = paths::downloads_dir();
        let picked = platform::save_file(
            window,
            "导出申报表 (.xlsx)",
            Some(&downloads),
            if suggested.is_empty() {
                None
            } else {
                Some(suggested.as_str())
            },
            &["xlsx"],
        );
        cx.spawn_in(window, async move |view, cx| {
            if let Some(path) = picked.await {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.pa_submit_decl(
                        json!({
                            "company": company,
                            "start": start,
                            "end": end,
                            "weather": weather,
                            "extra": extra,
                            "pv_night_fixed_one": pv_night,
                            "overrides": overrides,
                            "save_path": path.with_extension("xlsx"),
                        }),
                        window,
                        cx,
                    );
                });
            }
        })
        .detach();
    }

    fn pa_submit_decl(&self, mut request: Value, window: &Window, cx: &Context<Self>) {
        self.call(
            "power_adjust.export_decl",
            request.clone(),
            window,
            cx,
            move |view, result, window, cx| match result {
                Ok(resp) => {
                    if let Some(warning) = resp["confirmation_required"].as_str() {
                        request["confirmed_gaps"] = json!(warning);
                        view.pa_confirm_decl(request, 0, window, cx);
                        return;
                    }
                    if resp["verified"] != true {
                        view.error = "申报表未通过回读校验。".into();
                    }
                }
                Err(error) => view.error = error,
            },
        );
    }

    fn pa_confirm_decl(
        &self,
        request: Value,
        offset: usize,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let Some(warning) = request["confirmed_gaps"].as_str() else {
            return;
        };
        let mut lines = warning.lines().skip(offset);
        let page = lines.by_ref().take(8).collect::<Vec<_>>().join("\n");
        let more = lines.next().is_some();
        let prompt = window.prompt(
            PromptLevel::Warning,
            "历史电价不完整，是否使用现有样本导出申报表？",
            Some(&page),
            &[
                "取消",
                if more {
                    "查看下一页"
                } else {
                    "确认导出"
                },
            ],
            cx,
        );
        cx.spawn_in(window, async move |view, cx| {
            let answer = prompt.await;
            let _ = view.update_in(cx, |view, window, cx| {
                if answer != Ok(1) {
                    return;
                } else if more {
                    view.pa_confirm_decl(request, offset + 8, window, cx);
                } else {
                    view.pa_submit_decl(request, window, cx);
                }
                cx.notify();
            });
        })
        .detach();
    }

    fn render_station_pills(&self, p: Palette, cx: &Context<Self>) -> Div {
        let stations = self.pa_station_list();
        line()
            .p(px(2.))
            .gap(px(2.))
            .rounded(px(7.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.surface))
            .children(stations.into_iter().enumerate().map(|(idx, st)| {
                let has_data = self.power_adjust.state["_price"][&st] == true;
                let selected = self.power_adjust.active_company == st;
                let st_click = st.clone();
                quiet(("pa-work-st", idx), st, p, false)
                    .h(px(26.))
                    .px(px(11.))
                    .when(selected, |b| {
                        b.bg(rgb(p.selection))
                            .text_color(rgb(p.accent))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .when(!has_data && !selected, |b| b.text_color(rgb(p.muted)))
                    .on_click(cx.listener(move |view, _, window, cx| {
                        view.pa_select_company(st_click.clone(), window, cx);
                        cx.notify();
                    }))
            }))
    }

    fn render_date_preset_pills(&self, p: Palette, cx: &Context<Self>) -> Div {
        let current = self.power_adjust.work_preset;
        line()
            .p(px(2.))
            .gap(px(2.))
            .rounded(px(7.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.surface))
            .children(
                DatePreset::PILLS
                    .into_iter()
                    .enumerate()
                    .map(|(idx, (preset, label))| {
                        let selected = current == preset;
                        quiet(("pa-work-preset", idx), label, p, false)
                            .h(px(26.))
                            .px(px(9.))
                            .when(selected, |b| {
                                b.bg(rgb(p.selection))
                                    .text_color(rgb(p.accent))
                                    .font_weight(FontWeight::SEMIBOLD)
                            })
                            .on_click(cx.listener(move |view, _, window, cx| {
                                view.pa_apply_date_preset(preset, window, cx);
                                view.pa_refresh_workspace(window, cx);
                                cx.notify();
                            }))
                    }),
            )
    }

    /// Top compact 2-row generation control card (replaces old separate fetch & sync cards).
    fn render_pa_control_card(&self, p: Palette, cx: &Context<Self>) -> Div {
        let disabled = self.busy() || self.backend.is_disconnected();
        let comp = self.power_adjust.active_company.as_str();
        let comp_owned = comp.to_owned();
        let is_haifeng = self.pa_is_haifeng(comp);
        let cov = self.pa_current_coverage(cx);

        let fetch_running = rows(&self.tasks)
            .iter()
            .any(|task| task["tool_id"] == TOOL && active(task));

        let (cov_text, cov_text_color) = if cov.invalid_range {
            ("日期格式或起止顺序无效".to_owned(), p.danger)
        } else if cov.covered_days > 0 {
            (format!("清能完整数据 {} 天", cov.covered_days), p.secondary)
        } else {
            ("暂无完整日数据".to_owned(), p.muted)
        };

        let data_file = rows(&self.power_adjust.state["imports"])
            .iter()
            .find(|it| {
                it["company"] == comp
                    && it["type"] == "fetch_data"
                    && it["exists"] == true
                    && text(&it["path"]).ends_with(".xlsx")
            })
            .map(|it| text(&it["path"]).to_owned());

        let decl_file = self.power_adjust.state["_decl_files"][comp]
            .as_array()
            .and_then(|a| a.last())
            .and_then(Value::as_str);

        let weathers: Vec<(String, String)> = self.power_adjust.state["weather_table"]
            .as_object()
            .map(|m| m.keys().map(|k| (k.clone(), k.clone())).collect())
            .unwrap_or_else(|| vec![("晴".into(), "晴".into())]);

        let gen_label = if fetch_running {
            "生成中…"
        } else {
            "生成"
        };

        // Row 1: Station switcher + Coverage badge + Active station template
        let row1 = line()
            .justify_between()
            .gap_2()
            .flex_wrap()
            .child(self.render_station_pills(p, cx))
            .child(
                line()
                    .gap_2()
                    .flex_wrap()
                    .child(
                        line()
                            .px(px(9.))
                            .py(px(4.))
                            .rounded(px(6.))
                            .bg(rgb(p.surface))
                            .border_1()
                            .border_color(rgb(p.border_subtle))
                            .child(
                                div()
                                    .text_size(px(11.5))
                                    .text_color(rgb(cov_text_color))
                                    .child(cov_text),
                            ),
                    )
                    .when_some(data_file, |row, path| {
                        row.child(
                            button("pa-open-data", "编辑数据表", p, false, fetch_running)
                                .h(px(28.))
                                .px(px(10.))
                                .text_size(px(12.))
                                .when(!fetch_running, |b| {
                                    b.on_click(
                                        cx.listener(move |view, _, _, _| view.open_path(&path)),
                                    )
                                }),
                        )
                    })
                    .when(!comp.is_empty(), |row| {
                        let st = comp_owned.clone();
                        let (label, color) = if decl_file.is_some() {
                            ("三站共用模板 · 更换", p.accent)
                        } else {
                            ("绑定三站共用模板", p.warning)
                        };
                        row.child(
                            button("pa-quick-bind-decl", label, p, false, disabled)
                                .h(px(28.))
                                .px(px(10.))
                                .text_size(px(12.))
                                .when(!disabled, |b| {
                                    b.text_color(rgb(color)).on_click(cx.listener(
                                        move |view, _, window, cx| {
                                            view.pa_bind_station_template(st.clone(), window, cx);
                                        },
                                    ))
                                }),
                        )
                    }),
            );

        // Row 2: Date presets + date inputs + weather + extra + PV night toggle | Generate
        let row2 = line()
            .justify_between()
            .gap_2()
            .flex_wrap()
            .pt_2()
            .border_t_1()
            .border_color(rgb(p.border_subtle))
            .child(
                line()
                    .gap_2()
                    .flex_wrap()
                    .child(self.render_date_preset_pills(p, cx))
                    .child(self.dates_row("分析区间", &self.power_adjust.work_dates, false, p, cx))
                    .child(
                        div()
                            .ml_1()
                            .text_size(px(12.))
                            .text_color(rgb(p.secondary))
                            .child("天气"),
                    )
                    .child(self.pa_select_box(
                        "pa-rec-weather",
                        &self.power_adjust.rec_weather,
                        "晴",
                        weathers,
                        98.,
                        p,
                        |view, val, window, cx| {
                            view.power_adjust.rec_weather = val;
                            view.pa_run_recommend(window, cx);
                        },
                        cx,
                    ))
                    .child(
                        div()
                            .text_size(px(12.))
                            .text_color(rgb(p.secondary))
                            .child("微调"),
                    )
                    .child(text_box(&self.power_adjust.rec_extra, 56., p))
                    .when(!is_haifeng, |bar| {
                        bar.child(
                            pill_checkbox(
                                "pa-pv-night",
                                "夜间(0–5/19–23时)写1",
                                self.power_adjust.pv_night_fixed_one,
                                disabled,
                                p,
                            )
                            .on_click(cx.listener(
                                |view, _, window, cx| {
                                    view.power_adjust.pv_night_fixed_one =
                                        !view.power_adjust.pv_night_fixed_one;
                                    view.pa_sync_coef_inputs(window, cx);
                                    cx.notify();
                                },
                            )),
                        )
                    }),
            )
            .child(
                line().gap_2().child(
                    button(
                        "pa-generate-cta",
                        gen_label,
                        p,
                        true,
                        disabled || fetch_running || cov.invalid_range,
                    )
                    .h(px(32.))
                    .px(px(16.))
                    .on_click(cx.listener(|view, _, window, cx| {
                        view.pa_generate_coefficients(window, cx);
                    })),
                ),
            );

        card(p).gap_2().child(row1).child(row2)
    }

    /// Compact 12-row half-table for hours `start_h..end_h` inside the hero 2-column 24h grid.
    fn render_coef_half_table(
        &self,
        recs: &[Value],
        start_h: usize,
        end_h: usize,
        is_haifeng: bool,
        p: Palette,
    ) -> Div {
        let mut half = column()
            .flex_1()
            .min_w(px(340.))
            .rounded(px(7.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.surface))
            .child(
                line()
                    .px(px(10.))
                    .py(px(6.))
                    .bg(rgb(p.subtle))
                    .border_b_1()
                    .border_color(rgb(p.border))
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_size(px(11.5))
                    .text_color(rgb(p.secondary))
                    .child(div().w(px(44.)).child("时段"))
                    .child(div().flex_1().text_right().child("高 / 低价概率"))
                    .child(div().w(px(66.)).text_right().child("均价差"))
                    .child(div().w(px(90.)).text_right().child("最终系数")),
            );

        for h in start_h..end_h {
            let rec_row = recs.iter().find(|r| r["hour"].as_u64() == Some(h as u64));
            let is_overridden = self.power_adjust.coef_overrides.contains_key(&h);
            let night_fixed =
                !is_haifeng && self.power_adjust.pv_night_fixed_one && (h <= 5 || h >= 19);

            let p_high_val = rec_row
                .and_then(|r| r["p_high"].as_f64())
                .map(|v| v.clamp(0.0, 1.0));
            let p_low_val = rec_row
                .and_then(|r| r["p_low"].as_f64())
                .map(|v| v.clamp(0.0, 1.0));
            let p_high_col = match (p_high_val, p_low_val) {
                (Some(ph), Some(pl)) if ph > pl && ph >= 0.5 => p.danger,
                (Some(_), _) => p.secondary,
                _ => p.muted,
            };
            let p_low_col = match (p_high_val, p_low_val) {
                (Some(ph), Some(pl)) if pl > ph && pl >= 0.5 => p.success,
                (_, Some(_)) => p.secondary,
                _ => p.muted,
            };

            let spread_val = rec_row.and_then(|r| r["avg_spread"].as_f64());
            let spread_color = match spread_val {
                Some(v) if v > 0.0 => p.danger,
                Some(v) if v < 0.0 => p.success,
                _ => p.muted,
            };

            let row_bg = if is_overridden || (h - start_h) % 2 == 1 {
                p.subtle
            } else {
                p.surface
            };

            // Mini proportional high/low probability bar (42px wide, 5px tall)
            const BAR_W: f32 = 42.0;
            let (high_w, low_w) = match (p_high_val, p_low_val) {
                (Some(ph), Some(pl)) => {
                    let sum = (ph + pl).max(1.0);
                    let hw = ((ph / sum) as f32 * BAR_W).round();
                    let lw = ((pl / sum) as f32 * BAR_W).round().min(BAR_W - hw);
                    (hw, lw)
                }
                _ => (0.0, 0.0),
            };
            let prob_bar = line()
                .w(px(BAR_W))
                .h(px(5.))
                .rounded(px(3.))
                .bg(rgb(p.border_subtle))
                .overflow_hidden()
                .when(high_w > 0.0, |bar| {
                    bar.child(div().w(px(high_w)).h_full().bg(rgb(p.danger)))
                })
                .when(low_w > 0.0, |bar| {
                    bar.child(div().w(px(low_w)).h_full().bg(rgb(p.success)))
                });

            let coef_editor = if let Some(inp) = self.power_adjust.coef_inputs.get(h) {
                line().w(px(90.)).justify_end().child(
                    line()
                        .w(px(68.))
                        .h(px(24.))
                        .rounded(px(5.))
                        .border_1()
                        .border_color(rgb(if is_overridden {
                            p.warning
                        } else if night_fixed {
                            p.border_subtle
                        } else {
                            p.border
                        }))
                        .bg(rgb(if is_overridden {
                            p.selection
                        } else {
                            p.surface
                        }))
                        .child(Input::new(inp).appearance(false)),
                )
            } else {
                line().w(px(90.)).justify_end().child(
                    rec_row
                        .map(|r| fmt_f(&r["coef"], 2))
                        .unwrap_or_else(|| "-".into()),
                )
            };

            half = half.child(
                line()
                    .px(px(10.))
                    .py(px(3.5))
                    .border_b_1()
                    .border_color(rgb(p.border_subtle))
                    .bg(rgb(row_bg))
                    .font_family(MONO_FONT_FAMILY)
                    .text_size(px(12.))
                    .child(
                        div()
                            .w(px(44.))
                            .font_family(UI_FONT_FAMILY)
                            .text_color(rgb(if night_fixed && !is_overridden {
                                p.muted
                            } else {
                                p.text
                            }))
                            .child(format!("{h:02}:00")),
                    )
                    .child(
                        line()
                            .flex_1()
                            .justify_end()
                            .gap(px(6.))
                            .child(prob_bar)
                            .child(
                                line()
                                    .w(px(74.))
                                    .justify_end()
                                    .gap(px(3.))
                                    .child(
                                        div().text_color(rgb(p_high_col)).child(
                                            rec_row
                                                .map(|r| fmt_pct_compact(&r["p_high"]))
                                                .unwrap_or_else(|| "-".into()),
                                        ),
                                    )
                                    .child(div().text_color(rgb(p.muted)).child("/"))
                                    .child(
                                        div().text_color(rgb(p_low_col)).child(
                                            rec_row
                                                .map(|r| fmt_pct_compact(&r["p_low"]))
                                                .unwrap_or_else(|| "-".into()),
                                        ),
                                    ),
                            ),
                    )
                    .child(
                        div()
                            .w(px(66.))
                            .text_right()
                            .text_color(rgb(spread_color))
                            .child(
                                rec_row
                                    .map(|r| fmt_signed(&r["avg_spread"], 1))
                                    .unwrap_or_else(|| "-".into()),
                            ),
                    )
                    .child(coef_editor),
            );
        }

        half
    }

    /// Hero full-width 24-hour coefficient table card (primary focus of the module).
    fn render_pa_coef_card(&self, p: Palette, cx: &Context<Self>) -> Div {
        let disabled = self.busy() || self.backend.is_disconnected();
        let comp = self.power_adjust.active_company.as_str();
        let is_haifeng = self.pa_is_haifeng(comp);
        let has_price = !comp.is_empty() && self.power_adjust.state["_price"][comp] == true;
        let cov = self.pa_current_coverage(cx);

        let rec = &self.power_adjust.rec_result;
        let recs = rows(&rec["recs"]);
        let ov_count = self.power_adjust.coef_overrides.len();
        // Compact header summary metrics (average final coefficient + high/low dominant hours)
        let mut coef_sum = 0.0_f64;
        let mut coef_cnt = 0_usize;
        let mut high_hours = 0_usize;
        let mut low_hours = 0_usize;
        if !recs.is_empty() {
            for h in 0..24 {
                if let Some(c) = self.pa_final_coef(h) {
                    coef_sum += c;
                    coef_cnt += 1;
                }
            }
            for r in recs {
                let ph = r["p_high"].as_f64().unwrap_or(0.0);
                let pl = r["p_low"].as_f64().unwrap_or(0.0);
                if ph > pl && ph >= 0.5 {
                    high_hours += 1;
                } else if pl > ph && pl >= 0.5 {
                    low_hours += 1;
                }
            }
        }
        let avg_coef = if coef_cnt > 0 {
            Some(coef_sum / coef_cnt as f64)
        } else {
            None
        };

        let stat_pill = |label: String, color: u32| {
            div()
                .px(px(8.))
                .py(px(2.5))
                .rounded(px(5.))
                .bg(rgb(p.surface))
                .border_1()
                .border_color(rgb(p.border_subtle))
                .font_family(MONO_FONT_FAMILY)
                .text_size(px(11.5))
                .text_color(rgb(color))
                .child(label)
        };

        let header = line()
            .justify_between()
            .flex_wrap()
            .gap_2()
            .child(
                line()
                    .gap_2()
                    .flex_wrap()
                    .child(
                        div()
                            .text_size(px(14.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .text_color(rgb(p.text))
                            .child("24 小时预测系数"),
                    )
                    .when(!recs.is_empty(), |row| {
                        row.when_some(avg_coef, |r, avg| {
                            r.child(stat_pill(format!("均系数 {avg:.2}"), p.text))
                        })
                        .child(stat_pill(format!("高价 {high_hours}h"), p.danger))
                        .child(stat_pill(format!("低价 {low_hours}h"), p.success))
                    }),
            )
            .child(
                line()
                    .gap_2()
                    .when(ov_count > 0, |row| {
                        row.child(
                            div()
                                .px(px(7.))
                                .py(px(2.5))
                                .rounded(px(5.))
                                .bg(rgb(p.selection))
                                .text_size(px(11.5))
                                .font_weight(FontWeight::MEDIUM)
                                .text_color(rgb(p.warning))
                                .child(format!("已微调 {ov_count} 项")),
                        )
                        .child(
                            button("pa-reset-overrides", "恢复算法值", p, false, disabled)
                                .h(px(26.))
                                .px(px(9.))
                                .on_click(cx.listener(|view, _, window, cx| {
                                    view.power_adjust.coef_overrides.clear();
                                    view.pa_sync_coef_inputs(window, cx);
                                    cx.notify();
                                })),
                        )
                    })
                    .child(
                        button("pa-copy-coefs", "复制 24h 系数", p, false, recs.is_empty())
                            .h(px(26.))
                            .px(px(10.))
                            .on_click(cx.listener(|view, _, _, cx| {
                                view.pa_copy_coefs(cx);
                                cx.notify();
                            })),
                    ),
            );

        let mut container = card(p).gap_3().child(header);
        if !recs.is_empty() {
            container = container.child(
                line()
                    .items_start()
                    .gap_3()
                    .flex_wrap()
                    .child(self.render_coef_half_table(recs, 0, 12, is_haifeng, p))
                    .child(self.render_coef_half_table(recs, 12, 24, is_haifeng, p)),
            );
        } else {
            let empty_hint = if cov.can_fetch {
                format!(
                    "当前区间暂无「{comp}」样本数据，点击上方「生成」即可自动从清能拉取并计算 24 小时预测系数。"
                )
            } else if has_price {
                format!("当前日期区间内暂无「{comp}」样本数据，请调整分析区间。")
            } else {
                format!("点击「生成」获取「{comp}」的清能电价数据。")
            };
            container = container.child(
                div()
                    .px_4()
                    .py(px(26.))
                    .rounded(px(7.))
                    .border_1()
                    .border_color(rgb(p.border_subtle))
                    .bg(rgb(p.surface))
                    .text_center()
                    .text_size(px(12.5))
                    .text_color(rgb(p.muted))
                    .child(empty_hint),
            );
        }

        container
    }

    /// Redesigned Tab 1 (`系数生成`):
    /// 1. Compact 2-row Generation Control Card (station + dates + modifiers + Generate CTA)
    /// 2. Hero Full-Width 2-Column 24h Coefficient Table
    pub(super) fn render_pa_generate_page(&self, p: Palette, cx: &Context<Self>) -> Div {
        column()
            .gap_3()
            .child(self.render_pa_control_card(p, cx))
            .child(self.render_pa_coef_card(p, cx))
    }
}
