//! Station declaration templates and algorithm settings.

use super::*;

impl Pilot {
    pub(super) fn pa_bind_station_template(
        &self,
        station: String,
        window: &Window,
        cx: &Context<Self>,
    ) {
        let title = "选择归湖、鮀莲、海风共用申报表模板 (.xls/.xlsx)";
        let picked = platform::pick_file(window, title, None, &["xls", "xlsx"]);
        cx.spawn_in(window, async move |view, cx| {
            if let Some(path) = picked.await {
                let _ = view.update_in(cx, |view, window, cx| {
                    view.call(
                        "power_adjust.import",
                        json!({
                            "path": path,
                            "ftype": "decl",
                            "company": station,
                            "link_company": station,
                        }),
                        window,
                        cx,
                        |view, result, window, cx| match result {
                            Ok(resp) => {
                                view.apply_pa_state(resp["state"].clone(), window, cx);
                            }
                            Err(error) => view.error = error,
                        },
                    );
                });
            }
        })
        .detach();
    }

    pub(super) fn pa_save_params(&mut self, window: &Window, cx: &Context<Self>) {
        let parse_f = |inp: &Entity<InputState>, fallback: f64| -> f64 {
            inp.read(cx)
                .value()
                .trim()
                .parse::<f64>()
                .ok()
                .filter(|v| v.is_finite())
                .unwrap_or(fallback)
        };
        let sens = parse_f(&self.power_adjust.param_sens, 1.0);
        let cmin = parse_f(&self.power_adjust.param_min, 0.6);
        let cmax = parse_f(&self.power_adjust.param_max, 1.4);

        let collect_tiers = |rows_in: &[(Entity<InputState>, Entity<InputState>)]| -> Vec<Value> {
            rows_in
                .iter()
                .filter_map(|(mn, co)| {
                    let m = mn.read(cx).value().trim().parse::<f64>().ok()?;
                    let c = co.read(cx).value().trim().parse::<f64>().ok()?;
                    Some(json!({"min": m, "coef": c}))
                })
                .collect()
        };
        let mut wt = serde_json::Map::new();
        for (name_in, val_in) in &self.power_adjust.weather_rows {
            let k = name_in.read(cx).value().trim().to_owned();
            if !k.is_empty() {
                let v = parse_f(val_in, 0.0);
                wt.insert(k, json!(v));
            }
        }

        self.call(
            "power_adjust.save_params",
            json!({
                "sensitivity": sens,
                "coef_min": cmin,
                "coef_max": cmax,
                "weather_table": wt,
                "prob_tiers": {
                    "high": collect_tiers(&self.power_adjust.tier_high),
                    "low": collect_tiers(&self.power_adjust.tier_low),
                },
                "fetch": {
                    "enabled": true,
                    "stations": STD_STATIONS,
                },
            }),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(resp) => {
                    view.apply_pa_state(resp["state"].clone(), window, cx);
                }
                Err(error) => view.error = error,
            },
        );
    }

    pub(super) fn pa_reset_defaults(&mut self, window: &Window, cx: &Context<Self>) {
        self.call(
            "power_adjust.reset_defaults",
            json!({}),
            window,
            cx,
            |view, result, window, cx| match result {
                Ok(resp) => {
                    view.apply_pa_state(resp["state"].clone(), window, cx);
                }
                Err(error) => view.error = error,
            },
        );
    }

    pub(super) fn render_pa_settings(&self, p: Palette, cx: &Context<Self>) -> Div {
        let disabled = self.busy() || self.backend.is_disconnected();

        // Card 1: Core algorithm parameters
        let core_card = card(p)
            .child(card_title(
                "核心算法参数",
                "未命中分档时按 1 + 灵敏度 × (p_low - p_high) + 天气调整 计算，并限幅至 [下限, 上限]",
                p,
            ))
            .child(
                line()
                    .gap_3()
                    .flex_wrap()
                    .child(
                        line()
                            .gap_2()
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .text_color(rgb(p.secondary))
                                    .child("概率灵敏度"),
                            )
                            .child(text_box(&self.power_adjust.param_sens, 84., p)),
                    )
                    .child(
                        line()
                            .gap_2()
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .text_color(rgb(p.secondary))
                                    .child("系数下限"),
                            )
                            .child(text_box(&self.power_adjust.param_min, 84., p)),
                    )
                    .child(
                        line()
                            .gap_2()
                            .child(
                                div()
                                    .text_size(px(12.5))
                                    .text_color(rgb(p.secondary))
                                    .child("系数上限"),
                            )
                            .child(text_box(&self.power_adjust.param_max, 84., p)),
                    ),
            );

        // Card 2: Probability tiers (High & Low side by side)
        let build_tier_col = |title: &str,
                              is_high: bool,
                              rows_list: &[(Entity<InputState>, Entity<InputState>)]|
         -> Div {
            let mut col = column()
                .flex_1()
                .min_w(px(280.))
                .gap_2()
                .p_3()
                .rounded(px(6.))
                .border_1()
                .border_color(rgb(p.border))
                .bg(rgb(p.surface))
                .child(
                    line()
                        .justify_between()
                        .child(
                            div()
                                .font_weight(FontWeight::SEMIBOLD)
                                .child(title.to_owned()),
                        )
                        .child(
                            button(
                                if is_high { "pa-add-th" } else { "pa-add-tl" },
                                "+ 加一档",
                                p,
                                false,
                                disabled,
                            )
                            .h(px(26.))
                            .on_click(cx.listener(
                                move |view, _, window, cx| {
                                    let pair = if is_high {
                                        (
                                            make_input("90", "阈值%", false, window, cx),
                                            make_input("0.65", "系数", false, window, cx),
                                        )
                                    } else {
                                        (
                                            make_input("90", "阈值%", false, window, cx),
                                            make_input("1.35", "系数", false, window, cx),
                                        )
                                    };
                                    if is_high {
                                        view.power_adjust.tier_high.push(pair);
                                    } else {
                                        view.power_adjust.tier_low.push(pair);
                                    }
                                    cx.notify();
                                },
                            )),
                        ),
                );
            for (idx, (mn, co)) in rows_list.iter().enumerate() {
                col = col.child(
                    line()
                        .gap_2()
                        .child(text_box(mn, 72., p))
                        .child(
                            div()
                                .text_size(px(12.))
                                .text_color(rgb(p.muted))
                                .child("% 以上 → 系数"),
                        )
                        .child(text_box(co, 72., p))
                        .child(
                            quiet(
                                (if is_high { "pa-del-th" } else { "pa-del-tl" }, idx),
                                "删",
                                p,
                                disabled,
                            )
                            .h(px(26.))
                            .text_color(rgb(p.danger))
                            .on_click(cx.listener(
                                move |view, _, _, cx| {
                                    let target = if is_high {
                                        &mut view.power_adjust.tier_high
                                    } else {
                                        &mut view.power_adjust.tier_low
                                    };
                                    if idx < target.len() {
                                        target.remove(idx);
                                    }
                                    cx.notify();
                                },
                            )),
                        ),
                );
            }
            if rows_list.is_empty() {
                col = col.child(
                    div()
                        .text_size(px(12.))
                        .text_color(rgb(p.muted))
                        .child("（无分档，全部走灵敏度公式）"),
                );
            }
            col
        };

        let tier_card = card(p)
            .child(card_title(
                "概率分档表",
                "优先匹配实时高价档位，再匹配实时低价档位；保存时自动降序去重",
                p,
            ))
            .child(
                line()
                    .items_start()
                    .gap_3()
                    .flex_wrap()
                    .child(build_tier_col(
                        "实时 > 日前（高价档）",
                        true,
                        &self.power_adjust.tier_high,
                    ))
                    .child(build_tier_col(
                        "实时 < 日前（低价档）",
                        false,
                        &self.power_adjust.tier_low,
                    )),
            );

        // Card 3: Weather adjustment table
        let mut wt_grid = line().gap_2().flex_wrap();
        for (idx, (name_in, val_in)) in self.power_adjust.weather_rows.iter().enumerate() {
            wt_grid = wt_grid.child(
                line()
                    .gap_1()
                    .p(px(6.))
                    .rounded(px(6.))
                    .border_1()
                    .border_color(rgb(p.border))
                    .bg(rgb(p.surface))
                    .child(text_box(name_in, 108., p))
                    .child(text_box(val_in, 66., p))
                    .child(
                        quiet(("pa-del-wt", idx), "×", p, disabled)
                            .h(px(26.))
                            .w(px(24.))
                            .px_0()
                            .text_color(rgb(p.danger))
                            .on_click(cx.listener(move |view, _, _, cx| {
                                if idx < view.power_adjust.weather_rows.len() {
                                    view.power_adjust.weather_rows.remove(idx);
                                }
                                cx.notify();
                            })),
                    ),
            );
        }
        let weather_card = card(p)
            .child(card_title(
                "天气调整系数表",
                "叠加在分档系数或灵敏度公式结果上",
                p,
            ))
            .child(wt_grid)
            .child(
                line()
                    .gap_2()
                    .child(text_box(&self.power_adjust.new_weather_name, 140., p))
                    .child(
                        button("pa-add-wt", "+ 添加天气项", p, false, disabled)
                            .h(px(30.))
                            .on_click(cx.listener(|view, _, window, cx| {
                                let name = view
                                    .power_adjust
                                    .new_weather_name
                                    .read(cx)
                                    .value()
                                    .trim()
                                    .to_owned();
                                if !name.is_empty() {
                                    let row = (
                                        make_input(&name, "天气名称", false, window, cx),
                                        make_input("0", "0", false, window, cx),
                                    );
                                    view.power_adjust.weather_rows.push(row);
                                    view.power_adjust
                                        .new_weather_name
                                        .update(cx, |i, cx| i.set_value("", window, cx));
                                    cx.notify();
                                }
                            })),
                    ),
            );

        column()
            .gap_3()
            .child(core_card)
            .child(tier_card)
            .child(weather_card)
    }
}
