//! Master-detail WPS writer workbench synced 1:1 with macOS `gpui-pilot/src/wps.rs`.
use super::*;
use crate::theme::{button, column, line, overlay, quiet, Palette};
use gpui_kit::component::input::Input;
use std::collections::BTreeSet;

const TOOL: &str = "wps-writer";
const REGION_FIELDS: [(&str, &str); 6] = [
    ("source_sheet", "来源工作表"),
    ("source_start", "来源起始"),
    ("source_end", "来源结束"),
    ("target_sheet", "目标工作表"),
    ("target_start", "目标起始"),
    ("target_end", "目标结束"),
];
const ROW_FIELDS: [(&str, &str); 4] = [
    ("name", "配置名称"),
    ("local_file", "本地 Excel"),
    ("source_url", "来源金山文档"),
    ("kdocs_url", "目标金山文档"),
];

pub(crate) enum WpsExit {
    Tool(String),
    Close,
    Entry(usize),
    List,
}

#[derive(Default)]
pub struct Wps {
    pub config: Value,
    selected: BTreeSet<usize>,
    pub draft: Option<Draft>,
    pub(crate) saving: bool,
    save_feedback: Option<Result<(), String>>,
    recovery: Value,
    observed_task: String,
    details: Value,
    sheets: String,
    more: bool,
    connection: bool,
    address: Option<Entity<InputState>>,
    login: Value,
    review: bool,
    show_preview: bool,
    target_summary: bool,
    drilled: bool,
    after_save: Option<WpsExit>,
}

pub struct Draft {
    index: usize,
    raw: Value,
    initial: Value,
    fields: HashMap<&'static str, Entity<InputState>>,
    regions: Vec<[Entity<InputState>; 6]>,
}

fn input(value: &str, window: &mut Window, cx: &mut Context<Pilot>) -> Entity<InputState> {
    let input = cx.new(|cx| InputState::new(window, cx));
    cx.observe(&input, |_, _, cx| cx.notify()).detach();
    input.update(cx, |input, cx| {
        input.set_value(value.to_owned(), window, cx)
    });
    input
}

impl Draft {
    fn make(index: usize, raw: Value, window: &mut Window, cx: &mut Context<Pilot>) -> Self {
        let fields = ROW_FIELDS
            .into_iter()
            .map(|(key, _)| (key, input(text(&raw[key]), window, cx)))
            .collect();
        let regions = rows(&raw["regions"])
            .iter()
            .map(|row| REGION_FIELDS.map(|(key, _)| input(text(&row[key]), window, cx)))
            .collect();
        let mut draft = Self {
            index,
            raw,
            initial: Value::Null,
            fields,
            regions,
        };
        // Compare against the form's original representation, including input normalization.
        draft.initial = draft.value(cx);
        draft
    }

    fn value(&self, cx: &App) -> Value {
        let mut raw = self.raw.clone();
        for (key, field) in &self.fields {
            raw[*key] = json!(field.read(cx).value().as_ref().trim());
        }
        raw["regions"] = json!(
            self.regions
                .iter()
                .map(|region| Value::Object(
                    REGION_FIELDS
                        .iter()
                        .zip(region)
                        .map(|((key, _), input)| {
                            let value = input.read(cx).value();
                            let value = if key.ends_with("_sheet") {
                                value.trim().to_owned()
                            } else {
                                value.trim().to_ascii_uppercase()
                            };
                            (key.to_string(), json!(value))
                        })
                        .collect()
                ))
                .collect::<Vec<_>>()
        );
        raw
    }
}

impl Pilot {
    pub fn wps_values(&self) -> Value {
        self.wps_task_values(&self.wps.selected, json!({}))
    }

    fn wps_task_values(&self, indexes: &BTreeSet<usize>, operation: Value) -> Value {
        json!({
            "config": self.wps.config.to_string(),
            "operation": operation.to_string(),
            "selected_indexes": indexes
                .iter()
                .map(|index| (index + 1).to_string())
                .collect::<Vec<_>>()
                .join(","),
        })
    }

    pub(crate) fn wps_dirty(&self, cx: &App) -> bool {
        self.wps.draft.as_ref().is_some_and(|draft| {
            draft.index >= rows(&self.wps.config["configs"]).len()
                || draft.value(cx) != draft.initial
        })
    }

    pub fn wps_can_run(&mut self, action: &str, cx: &mut Context<Self>) -> bool {
        let message = if self.wps.saving || self.wps_dirty(cx) {
            "请先保存或取消配置编辑。"
        } else if action == "run" && !self.wps.recovery.is_null() {
            "请先核对上次写入结果，或从恢复记录继续。"
        } else if self.wps.selected.is_empty() {
            "请先选择要执行的配置。"
        } else {
            return true;
        };
        self.error = message.into();
        cx.notify();
        false
    }

    pub fn load_wps_recovery(&self, window: &Window, cx: &Context<Self>) {
        self.call(
            "wps.recovery",
            json!({"config": self.wps.config}),
            window,
            cx,
            |view, result, _, _| match result {
                Ok(data) => view.wps.recovery = data,
                Err(error) => view.error = error,
            },
        );
    }

    pub fn observe_wps(&mut self, window: &Window, cx: &Context<Self>) {
        let event = rows(&self.tasks)
            .iter()
            .rev()
            .find(|task| task["tool_id"] == TOOL && !active(task));
        if let Some(task) = event {
            if task["id"] == self.wps.observed_task {
                return;
            }
            self.wps.observed_task = text(&task["id"]).into();
            let action = text(&task["action"]);
            match action {
                "run" => {
                    if task["state"] == "succeeded" {
                        self.wps.selected.clear();
                    }
                    self.load_wps_recovery(window, cx);
                }
                "inspect" if task["state"] == "succeeded" => {
                    self.wps.sheets = format!(
                        "{}\n{}",
                        text(&task["result"]["title"]),
                        sheet_names(&task["result"]["sheets"])
                    );
                }
                "preview" if task["state"] == "succeeded" => {
                    self.wps.details = task["result"].clone();
                    self.wps.show_preview = self.current == TOOL;
                }
                "status" | "login" => self.wps.login = task["result"].clone(),
                _ => (),
            }
        }
    }

    pub(crate) fn open_wps_workspace(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.wps.draft.is_none() && !rows(&self.wps.config["configs"]).is_empty() {
            self.edit_wps(0, window, cx);
        }
        self.wps.drilled = false;
        if self.wps.login.is_null() || self.wps.login["state"] == "unknown" {
            self.check_wps_connection(window, cx);
        }
    }

    fn check_wps_connection(&mut self, window: &Window, cx: &Context<Self>) {
        let mode = self.wps.config["browser_mode"].clone();
        let address = self.wps.config["cdp_url"].clone();
        self.wps.login = json!({"state": "checking"});
        self.call(
            "ui.wps.login_status",
            json!({"config": self.wps.config.to_string()}),
            window,
            cx,
            move |view, result, _, _| {
                if view.wps.login["state"] == "checking"
                    && view.wps.config["browser_mode"] == mode
                    && view.wps.config["cdp_url"] == address
                {
                    view.wps.login = result.unwrap_or_else(|_| json!({"state": "unknown"}));
                }
            },
        );
    }

    fn edit_wps(&mut self, index: usize, window: &mut Window, cx: &mut Context<Self>) {
        let raw = rows(&self.wps.config["configs"])
            .get(index)
            .cloned()
            .unwrap_or_else(|| {
                json!({
                    "name": "",
                    "local_file": "",
                    "source_type": "excel",
                    "source_url": "",
                    "kdocs_url": "",
                    "regions": [{}],
                })
            });
        self.wps.sheets.clear();
        self.wps.save_feedback = None;
        self.wps.drilled = true;
        self.wps.draft = Some(Draft::make(index, raw, window, cx));
        cx.notify();
    }

    fn persist_wps(&mut self, config: Value, window: &Window, cx: &mut Context<Self>) {
        let editing = self.wps.draft.as_ref().map(|draft| draft.index);
        let after_save = self.wps.after_save.take();
        self.wps.saving = true;
        self.call(
            "wps.save",
            json!({"config": config}),
            window,
            cx,
            move |view, result, window, cx| {
                view.wps.saving = false;
                match result {
                    Ok(_) => {
                        view.wps.config = config;
                        view.wps.selected.clear();
                        view.wps.draft = editing.and_then(|index| {
                            rows(&view.wps.config["configs"])
                                .get(index)
                                .cloned()
                                .map(|row| Draft::make(index, row, window, cx))
                        });
                        view.wps.save_feedback = view.wps.draft.as_ref().map(|_| Ok(()));
                        view.load_wps_recovery(window, cx);
                        if let Some(next) = after_save {
                            view.complete_wps_exit(next, window, cx);
                        }
                    }
                    Err(error) if editing.is_some() => {
                        view.wps.save_feedback = Some(Err(error));
                    }
                    Err(error) => view.error = error,
                }
            },
        );
        cx.notify();
    }

    pub(crate) fn validate_wps(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.wps.saving || self.busy() {
            self.wps.after_save = None;
            if !self.wps.saving {
                self.wps.save_feedback = Some(Err("请等待当前任务完成后再保存配置。".into()));
                cx.notify();
            }
            return;
        }
        if !self.wps_dirty(cx) {
            self.wps.save_feedback = None;
            if let Some(next) = self.wps.after_save.take() {
                self.complete_wps_exit(next, window, cx);
            }
            return;
        }
        let Some(draft) = &self.wps.draft else {
            self.wps.after_save = None;
            return;
        };
        let row = draft.value(cx);
        let index = draft.index;
        let error = if text(&row["name"]).is_empty() {
            "请填写配置名称。"
        } else if row["source_type"] == "kdocs" && text(&row["source_url"]).is_empty() {
            "请填写来源表格链接。"
        } else if row["source_type"] != "kdocs" && text(&row["local_file"]).is_empty() {
            "请选择本地来源文件。"
        } else if text(&row["kdocs_url"]).is_empty() {
            "请填写目标表格链接。"
        } else if rows(&row["regions"]).is_empty() {
            "请至少添加一个写入区域。"
        } else {
            ""
        };
        if !error.is_empty() {
            self.wps.after_save = None;
            self.wps.save_feedback = Some(Err(error.into()));
            cx.notify();
            return;
        }
        self.wps.saving = true;
        self.wps.save_feedback = None;
        self.error.clear();
        let backend = self.backend.clone();
        cx.spawn_in(window, async move |view, cx| {
            let checked = cx
                .background_spawn(async move {
                    for (i, region) in rows(&row["regions"]).iter().enumerate() {
                        let errors = backend.request("ui.wps.region.validate", region.clone())?;
                        if let Some((key, error)) =
                            errors.as_object().and_then(|errors| errors.iter().next())
                        {
                            let label = REGION_FIELDS
                                .iter()
                                .find_map(|(field, label)| (*field == key).then_some(*label))
                                .unwrap_or(key);
                            return Err(format!("区域 {} · {} · {}", i + 1, label, text(error)));
                        }
                    }
                    Ok(row)
                })
                .await;
            let _ = view.update_in(cx, |view, window, cx| {
                view.wps.saving = false;
                match checked {
                    Ok(row) => {
                        let mut config = view.wps.config.clone();
                        if let Some(list) = config["configs"].as_array_mut() {
                            if index < list.len() {
                                list[index] = row;
                            } else {
                                list.push(row);
                            }
                            view.persist_wps(config, window, cx);
                        } else {
                            view.wps.after_save = None;
                            view.wps.save_feedback = Some(Err("WPS 配置列表格式无效。".into()));
                        }
                    }
                    Err(error) => {
                        view.wps.after_save = None;
                        view.wps.save_feedback = Some(Err(error));
                    }
                }
                cx.notify();
            });
        })
        .detach();
        cx.notify();
    }

    fn inspect_wps(&mut self, target: bool, window: &mut Window, cx: &mut Context<Self>) {
        let Some(draft) = &self.wps.draft else {
            return;
        };
        let raw = draft.value(cx);
        if !target && raw["source_type"] == "excel" {
            self.call(
                "ui.local.sheets",
                json!({"path": raw["local_file"]}),
                window,
                cx,
                |view, result, _, _| match result {
                    Ok(sheets) => view.wps.sheets = sheet_names(&sheets),
                    Err(error) => view.error = error,
                },
            );
        } else {
            let url = &raw[if target { "kdocs_url" } else { "source_url" }];
            let values = self.wps_task_values(
                &BTreeSet::new(),
                json!({
                    "method": "read_online_document_info",
                    "arguments": {
                        "url": url,
                        "browser_mode": self.wps.config["browser_mode"],
                        "cdp_url": self.wps.config["cdp_url"],
                    }
                }),
            );
            self.prepare_action(
                TOOL.into(),
                "inspect".into(),
                values,
                String::new(),
                window,
                cx,
            );
        }
    }

    fn transfer_wps(&self, export: bool, window: &Window, cx: &Context<Self>) {
        if export {
            let downloads = paths::downloads_dir();
            let picked = platform::save_file(
                window,
                "导出 WPS 配置模板",
                Some(&downloads),
                Some("WPS写入配置.json"),
                &["json"],
            );
            cx.spawn_in(window, async move |view, cx| {
                if let Some(path) = picked.await {
                    let path = if path.extension().is_none() {
                        path.with_extension("json")
                    } else {
                        path
                    };
                    let _ = view.update_in(cx, |view, window, cx| {
                        view.call(
                            "wps.export",
                            json!({"config": view.wps.config, "path": path}),
                            window,
                            cx,
                            |view, result, _, _| {
                                if let Err(error) = result {
                                    view.error = error;
                                }
                            },
                        );
                    });
                }
            })
            .detach();
        } else {
            let picked = platform::pick_file(window, "导入 WPS 配置模板", None, &["json"]);
            cx.spawn_in(window, async move |view, cx| {
                if let Some(path) = picked.await {
                    let _ = view.update_in(cx, |view, window, cx| {
                        view.call(
                            "wps.import",
                            json!({"path": path}),
                            window,
                            cx,
                            |view, result, window, cx| match result {
                                Ok(imported) => {
                                    let mut config = view.wps.config.clone();
                                    if let Some(items) = config["configs"].as_array_mut() {
                                        for mut row in rows(&imported["configs"]).iter().cloned() {
                                            let name = text(&row["name"]).to_owned();
                                            let mut next = name.clone();
                                            let mut n = 2;
                                            while items.iter().any(|item| item["name"] == next) {
                                                next = format!("{name}（{n}）");
                                                n += 1;
                                            }
                                            row["name"] = json!(next);
                                            items.push(row);
                                        }
                                        view.persist_wps(config, window, cx);
                                    }
                                }
                                Err(error) => view.error = error,
                            },
                        );
                    });
                }
            })
            .detach();
        }
    }

    pub fn render_wps(&self, narrow: bool, p: Palette, cx: &Context<Self>) -> Div {
        let disabled = self.busy() || self.wps.saving;
        let entries = rows(&self.wps.config["configs"]);
        let count = self.wps.selected.len();
        let mut form = column().gap_2().p_3().size_full().child(
            line()
                .gap_1()
                .child(
                    quiet(
                        "wps-select-all",
                        format!(
                            "{} 已选 {count} / {}",
                            if count > 0 { "☑" } else { "☐" },
                            entries.len()
                        ),
                        p,
                        disabled || entries.is_empty(),
                    )
                    .h(px(26.))
                    .px_1()
                    .aria_label("全选配置")
                    .on_click(cx.listener(move |view, _, _, cx| {
                        if !disabled {
                            let count = rows(&view.wps.config["configs"]).len();
                            view.wps.selected = if view.wps.selected.len() == count {
                                BTreeSet::new()
                            } else {
                                (0..count).collect()
                            };
                            cx.notify();
                        }
                    })),
                )
                .child(div().flex_1())
                .child(
                    quiet("wps-add", "+ 新建", p, disabled)
                        .aria_label("新建配置")
                        .h(px(26.))
                        .px_1()
                        .on_click(cx.listener(move |view, _, window, cx| {
                            if !disabled {
                                view.switch_wps(
                                    rows(&view.wps.config["configs"]).len(),
                                    window,
                                    cx,
                                );
                            }
                        })),
                )
                .child(
                    column()
                        .relative()
                        .child(
                            quiet("wps-more", "⋯", p, disabled)
                                .aria_label("导入或导出配置")
                                .h(px(26.))
                                .px_1()
                                .on_click(cx.listener(move |view, _, _, cx| {
                                    if !disabled {
                                        view.wps.more = !view.wps.more;
                                        cx.notify();
                                    }
                                })),
                        )
                        .when(self.wps.more, |menu| {
                            menu.child(
                                div().absolute().right_0().top(px(29.)).child(deferred(
                                    anchored()
                                        .anchor(Anchor::TopRight)
                                        .snap_to_window_with_margin(px(8.))
                                        .child(
                                            column()
                                                .id("wps-config-actions")
                                                .occlude()
                                                .p_1()
                                                .w(px(168.))
                                                .rounded(px(8.))
                                                .border_1()
                                                .border_color(rgb(p.border))
                                                .bg(rgb(p.surface))
                                                .shadow_lg()
                                                .on_mouse_down_out(cx.listener(|view, _, _, cx| {
                                                    view.wps.more = false;
                                                    cx.notify();
                                                }))
                                                .children(
                                                    [
                                                        (false, "导入 JSON 模板…"),
                                                        (true, "导出当前配置…"),
                                                    ]
                                                    .map(|(export, label)| {
                                                        quiet(label, label, p, disabled)
                                                            .h(px(28.))
                                                            .justify_start()
                                                            .on_click(cx.listener(
                                                                move |view, _, window, cx| {
                                                                    if !disabled {
                                                                        view.wps.more = false;
                                                                        view.transfer_wps(
                                                                            export, window, cx,
                                                                        );
                                                                        cx.notify();
                                                                    }
                                                                },
                                                            ))
                                                    }),
                                                ),
                                        ),
                                )),
                            )
                        }),
                ),
        );
        let mut list = column()
            .id("wps-config-list")
            .gap_1()
            .min_h_0()
            .overflow_y_scroll();
        for (i, entry) in entries.iter().enumerate() {
            let selected = self.wps.selected.contains(&i);
            let editing = self
                .wps
                .draft
                .as_ref()
                .is_some_and(|draft| draft.index == i);
            let row_group = SharedString::from(format!("wps-row-{i}"));
            list = list.child(
                line()
                    .relative()
                    .group(row_group.clone())
                    .gap(px(6.))
                    .min_h(px(48.))
                    .px_2()
                    .py(px(6.))
                    .rounded(px(8.))
                    .bg(rgb(if editing { p.selection } else { p.surface }))
                    .child(
                        quiet(
                            ("wps-pick", i),
                            if selected { "☑" } else { "☐" },
                            p,
                            disabled,
                        )
                        .aria_label(format!("勾选 {}", text(&entry["name"])))
                        .h(px(24.))
                        .px_0()
                        .on_click(cx.listener(move |view, _, _, cx| {
                            if !disabled {
                                if !view.wps.selected.remove(&i) {
                                    view.wps.selected.insert(i);
                                }
                                cx.notify();
                            }
                        })),
                    )
                    .child(
                        line()
                            .id(("wps-edit", i))
                            .flex_1()
                            .min_w_0()
                            .cursor_pointer()
                            .aria_label(text(&entry["name"]).to_owned())
                            .role(Role::Button)
                            .focusable()
                            .tab_stop(true)
                            .child(
                                column()
                                    .flex_1()
                                    .min_w_0()
                                    .child(
                                        div()
                                            .truncate()
                                            .font_weight(FontWeight::SEMIBOLD)
                                            .child(text(&entry["name"]).to_owned()),
                                    )
                                    .child(
                                        div()
                                            .truncate()
                                            .text_size(px(11.))
                                            .text_color(rgb(p.muted))
                                            .child(if entry["source_type"] == "kdocs" {
                                                "在线表格"
                                            } else {
                                                "本地 Excel"
                                            }),
                                    ),
                            )
                            .on_click(cx.listener(move |view, _, window, cx| {
                                if !disabled {
                                    view.switch_wps(i, window, cx);
                                }
                            })),
                    )
                    .child(
                        div()
                            .text_size(px(11.))
                            .text_color(rgb(p.muted))
                            .child(format!("{} 区", rows(&entry["regions"]).len())),
                    )
                    .child(
                        line()
                            .absolute()
                            .right(px(5.))
                            .gap_1()
                            .p_1()
                            .rounded(px(6.))
                            .bg(rgb(p.surface))
                            .opacity(0.)
                            .group_hover(row_group, |actions| actions.opacity(1.))
                            .child(
                                quiet(("wps-copy", i), "复制", p, disabled)
                                    .px_1()
                                    .h(px(22.))
                                    .focus_visible(|control| control.opacity(1.))
                                    .on_click(cx.listener(move |view, _, window, cx| {
                                        if !disabled && !view.wps_dirty(cx) {
                                            let Some(mut row) =
                                                rows(&view.wps.config["configs"]).get(i).cloned()
                                            else {
                                                return;
                                            };
                                            row["name"] =
                                                json!(format!("{} 副本", text(&row["name"])));
                                            let next = rows(&view.wps.config["configs"]).len();
                                            view.wps.draft =
                                                Some(Draft::make(next, row, window, cx));
                                            view.wps.save_feedback = None;
                                            view.wps.drilled = true;
                                            cx.notify();
                                        }
                                    })),
                            )
                            .child(
                                quiet(("wps-remove", i), "删除", p, disabled)
                                    .px_1()
                                    .h(px(22.))
                                    .focus_visible(|control| control.opacity(1.))
                                    .on_click(cx.listener(move |view, _, window, cx| {
                                        if disabled || view.wps_dirty(cx) {
                                            return;
                                        }
                                        let prompt = window.prompt(
                                            PromptLevel::Warning,
                                            "删除此配置？",
                                            None,
                                            &["删除", "取消"],
                                            cx,
                                        );
                                        cx.spawn_in(window, async move |view, cx| {
                                            if prompt.await == Ok(0) {
                                                let _ = view.update_in(cx, |view, window, cx| {
                                                    let mut config = view.wps.config.clone();
                                                    if let Some(list) = config["configs"]
                                                        .as_array_mut()
                                                        .filter(|list| i < list.len())
                                                    {
                                                        list.remove(i);
                                                        view.persist_wps(config, window, cx);
                                                    }
                                                });
                                            }
                                        })
                                        .detach();
                                    })),
                            ),
                    ),
            );
        }
        form = form.child(list).when(entries.is_empty(), |form| {
            form.child(
                div()
                    .text_center()
                    .text_color(rgb(p.muted))
                    .py_3()
                    .child("点击上方「新建」或「⋯ 导入」添加 WPS 写入配置。"),
            )
        });
        if count > 0 {
            form = form.child(div().flex_1()).child(
                column()
                    .gap_2()
                    .pt_2()
                    .border_t_1()
                    .border_color(rgb(p.border_subtle))
                    .child(
                        quiet(
                            "wps-targets",
                            format!("已选目标（{count} 项 · {} 区）", self.wps_region_count()),
                            p,
                            false,
                        )
                        .justify_start()
                        .px_0()
                        .on_click(cx.listener(|view, _, _, cx| {
                            view.wps.target_summary = !view.wps.target_summary;
                            cx.notify();
                        })),
                    )
                    .when(self.wps.target_summary, |summary| {
                        summary.children(
                            self.wps
                                .selected
                                .iter()
                                .filter_map(|index| entries.get(*index))
                                .map(|entry| {
                                    column().child(text(&entry["name"]).to_owned()).children(
                                        rows(&entry["regions"]).iter().map(|region| {
                                            div().text_color(rgb(p.muted)).child(format!(
                                                "{}!{}:{}",
                                                text(&region["target_sheet"]),
                                                text(&region["target_start"]),
                                                text(&region["target_end"])
                                            ))
                                        }),
                                    )
                                }),
                        )
                    }),
            );
        }
        let draft = self
            .wps
            .draft
            .as_ref()
            .filter(|_| !narrow || self.wps.drilled);
        line()
            .items_start()
            .flex_1()
            .min_h_0()
            .min_w_0()
            .when(!narrow || draft.is_none(), |workspace| {
                workspace.child(
                    div()
                        .h_full()
                        .min_w_0()
                        .flex_shrink_0()
                        .when(narrow, |pane| pane.w_full())
                        .when(!narrow, |pane| pane.w(px(304.)))
                        .bg(rgb(if p.surface == 0xffffff {
                            0xf7f9fb
                        } else {
                            0x14191f
                        }))
                        .border_r_1()
                        .border_color(rgb(p.border_subtle))
                        .child(form),
                )
            })
            .when_some(draft, |workspace, draft| {
                workspace.child(
                    column()
                        .id("wps-detail")
                        .flex_1()
                        .h_full()
                        .min_h_0()
                        .min_w_0()
                        .overflow_y_scroll()
                        .px(px(24.))
                        .py(px(18.))
                        .gap_2()
                        .when(narrow, |detail| {
                            detail.child(
                                quiet("wps-back", "← 返回配置列表", p, disabled)
                                    .w(px(104.))
                                    .on_click(cx.listener(|view, _, window, cx| {
                                        view.leave_wps(window, cx)
                                    })),
                            )
                        })
                        .child(self.render_wps_draft(draft, disabled, p, cx)),
                )
            })
    }

    fn wps_region_count(&self) -> usize {
        let entries = rows(&self.wps.config["configs"]);
        self.wps
            .selected
            .iter()
            .filter_map(|i| entries.get(*i))
            .map(|row| rows(&row["regions"]).len())
            .sum()
    }

    fn switch_wps(&mut self, index: usize, window: &mut Window, cx: &mut Context<Self>) {
        if self
            .wps
            .draft
            .as_ref()
            .is_some_and(|draft| draft.index == index)
        {
            self.wps.drilled = true;
            cx.notify();
            return;
        }
        self.leave_wps_for(WpsExit::Entry(index), window, cx);
    }

    fn leave_wps(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        self.leave_wps_for(WpsExit::List, window, cx);
    }

    pub(crate) fn leave_wps_for(
        &mut self,
        next: WpsExit,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.wps.saving || window.has_active_prompt() {
            return;
        }
        if !self.wps_dirty(cx) {
            self.complete_wps_exit(next, window, cx);
            return;
        }
        let answer = window.prompt(
            PromptLevel::Warning,
            "WPS 配置有未保存修改",
            Some("离开前要保存当前配置吗？"),
            &["保存并继续", "放弃修改", "取消"],
            cx,
        );
        cx.spawn_in(window, async move |view, cx| {
            let choice = answer.await;
            let _ = view.update_in(cx, |view, window, cx| match choice {
                Ok(0) => {
                    view.wps.after_save = Some(next);
                    view.validate_wps(window, cx);
                }
                Ok(1) => {
                    view.wps.draft = None;
                    view.complete_wps_exit(next, window, cx);
                }
                _ => (),
            });
        })
        .detach();
    }

    fn complete_wps_exit(&mut self, next: WpsExit, window: &mut Window, cx: &mut Context<Self>) {
        match next {
            WpsExit::Tool(tool) => self.navigate(&tool, window, cx),
            WpsExit::Close => self.close(window, cx),
            WpsExit::Entry(index) => self.edit_wps(index, window, cx),
            WpsExit::List => {
                self.wps.drilled = false;
                cx.notify();
            }
        }
    }

    pub(crate) fn wps_connection(&self, p: Palette, cx: &Context<Self>) -> Div {
        let logged_out = self.wps.login["state"] == "logged_out";
        let label = match text(&self.wps.login["state"]) {
            "logged_in" => "WPS 已连接",
            "logged_out" => "等待 WPS 登录",
            "checking" => "正在检查 WPS 登录",
            _ => "WPS 未检查",
        };
        let disabled = self.busy() || self.wps.saving;
        column()
            .relative()
            .child(
                button("wps-connection", format!("● {label} ⌄"), p, false, disabled)
                    .h(px(28.))
                    .rounded_full()
                    .aria_label("WPS 浏览器连接")
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if disabled {
                            return;
                        }
                        if logged_out && !view.wps.connection {
                            view.start_action("login", window, cx);
                            return;
                        }
                        if view.wps.address.is_none() {
                            view.wps.address =
                                Some(input(text(&view.wps.config["cdp_url"]), window, cx));
                        }
                        view.wps.connection = !view.wps.connection;
                        cx.notify();
                    })),
            )
            .when(self.wps.connection, |trigger| {
                trigger.child(
                    div().absolute().right_0().top(px(32.)).child(deferred(
                        anchored()
                            .anchor(Anchor::TopRight)
                            .snap_to_window_with_margin(px(8.))
                            .child(
                                column()
                                    .id("wps-connection-menu")
                                    .occlude()
                                    .p_3()
                                    .gap_2()
                                    .w(px(330.))
                                    .rounded(px(8.))
                                    .border_1()
                                    .border_color(rgb(p.border))
                                    .bg(rgb(p.surface))
                                    .shadow_lg()
                                    .on_mouse_down_out(cx.listener(|view, _, _, cx| {
                                        view.wps.connection = false;
                                        cx.notify();
                                    }))
                                    .child("WPS 浏览器连接")
                                    .child(line().gap_2().children(
                                        [("status", "检查登录"), ("login", "打开登录窗口")].map(
                                            |(action, label)| {
                                                button(action, label, p, false, disabled).on_click(
                                                    cx.listener(move |view, _, window, cx| {
                                                        if !disabled {
                                                            view.start_action(action, window, cx);
                                                        }
                                                    }),
                                                )
                                            },
                                        ),
                                    ))
                                    .child(
                                        line().gap_2().children(
                                            [
                                                ("managed_cdp", "内置轻量模式"),
                                                ("cdp", "已有浏览器"),
                                            ]
                                            .map(
                                                |(mode, label)| {
                                                    quiet(mode, label, p, disabled)
                                                        .when(
                                                            self.wps.config["browser_mode"] == mode,
                                                            |tab| tab.bg(rgb(p.selection)),
                                                        )
                                                        .on_click(cx.listener(
                                                            move |view, _, window, cx| {
                                                                if !disabled {
                                                                    let mut config =
                                                                        view.wps.config.clone();
                                                                    config["browser_mode"] =
                                                                        json!(mode);
                                                                    view.save_wps_connection(
                                                                        config, window, cx,
                                                                    );
                                                                }
                                                            },
                                                        ))
                                                },
                                            ),
                                        ),
                                    )
                                    .when_some(self.wps.address.as_ref(), |panel, address| {
                                        panel.child(
                                            line()
                                                .gap_2()
                                                .child(
                                                    div().min_w_0().flex_1().child(
                                                        Input::new(address)
                                                            .disabled(disabled)
                                                            .aria_label("浏览器连接地址"),
                                                    ),
                                                )
                                                .child(
                                                    quiet("wps-save-address", "保存", p, disabled)
                                                        .on_click(cx.listener(
                                                            |view, _, window, cx| {
                                                                let Some(address) =
                                                                    view.wps.address.as_ref()
                                                                else {
                                                                    return;
                                                                };
                                                                let mut config =
                                                                    view.wps.config.clone();
                                                                config["cdp_url"] = json!(
                                                                    address.read(cx).value().trim()
                                                                );
                                                                view.save_wps_connection(
                                                                    config, window, cx,
                                                                );
                                                            },
                                                        )),
                                                ),
                                        )
                                    }),
                            ),
                    )),
                )
            })
    }

    fn save_wps_connection(&mut self, config: Value, window: &Window, cx: &mut Context<Self>) {
        if self.wps.saving {
            return;
        }
        self.wps.saving = true;
        self.call(
            "wps.save",
            json!({"config": config}),
            window,
            cx,
            move |view, result, window, cx| {
                view.wps.saving = false;
                match result {
                    Ok(_) => {
                        view.wps.config = config;
                        view.check_wps_connection(window, cx);
                    }
                    Err(error) => view.error = error,
                }
            },
        );
        cx.notify();
    }

    pub(crate) fn wps_status(&self) -> String {
        let count = self.wps.selected.len();
        if !self.wps.recovery.is_null() {
            "上次写入批次待核对".into()
        } else if count == 0 {
            "勾选左侧配置以预览或写入".into()
        } else {
            format!(
                "将写入 {count} 份配置 · 共 {} 个区域",
                self.wps_region_count()
            )
        }
    }

    pub(crate) fn wps_dock(&self, actions: Div, p: Palette, cx: &Context<Self>) -> Div {
        let count = self.wps.selected.len();
        let recovery = !self.wps.recovery.is_null();
        let disabled = self.wps.saving || self.wps_dirty(cx) || self.backend.is_disconnected();
        actions
            .child(
                button(
                    "wps-preview",
                    format!("预览选中（{count}）"),
                    p,
                    false,
                    disabled || count == 0,
                )
                .h(px(34.))
                .text_size(px(14.))
                .px(px(15.))
                .on_click(cx.listener(move |view, _, window, cx| {
                    if !disabled && count > 0 {
                        view.start_action("preview", window, cx);
                    }
                })),
            )
            .child(
                button(
                    "start-task",
                    if recovery {
                        "核对上次写入".into()
                    } else {
                        format!("写入选中（{count}）  Ctrl+↩")
                    },
                    p,
                    true,
                    disabled || (!recovery && count == 0),
                )
                .h(px(34.))
                .text_size(px(14.))
                .px(px(15.))
                .on_click(cx.listener(move |view, _, window, cx| {
                    if !disabled {
                        view.submit_wps(window, cx);
                    }
                })),
            )
    }

    pub(crate) fn submit_wps(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        if self.wps.recovery.is_null() {
            self.start_action("run", window, cx);
        } else {
            self.wps.review = true;
            cx.notify();
        }
    }

    pub(crate) fn close_wps_panel(&mut self) -> bool {
        let was_open =
            self.wps.connection || self.wps.more || self.wps.show_preview || self.wps.review;
        self.wps.connection = false;
        self.wps.more = false;
        self.wps.show_preview = false;
        self.wps.review = false;
        was_open
    }

    pub(crate) fn wps_overlay(&self, p: Palette, cx: &Context<Self>) -> Option<AnyElement> {
        let mut body = column().gap_2();
        let title = if self.wps.review {
            body = body.child(self.render_recovery(self.busy(), p, cx));
            "核对上次写入"
        } else if self.wps.show_preview {
            body = body.child(text(&self.wps.details["message"]).to_owned());
            for region in rows(&self.wps.details["regions"]) {
                body = body
                    .child(div().font_weight(FontWeight::SEMIBOLD).child(format!(
                        "{} · {}!{} → {}!{}",
                        text(&region["name"]),
                        text(&region["source_sheet"]),
                        text(&region["source_range"]),
                        text(&region["target_sheet"]),
                        text(&region["target_range"])
                    )))
                    .children(rows(&region["values"]).iter().take(20).map(|row| {
                        line().children(rows(row).iter().take(12).map(|cell| {
                            div()
                                .w(px(70.))
                                .min_h(px(22.))
                                .px_1()
                                .border_1()
                                .border_color(rgb(p.border_subtle))
                                .truncate()
                                .child(if cell.is_null() {
                                    String::new()
                                } else {
                                    cell.as_str()
                                        .map(str::to_owned)
                                        .unwrap_or_else(|| cell.to_string())
                                })
                        }))
                    }));
            }
            "预览写入数据"
        } else {
            return None;
        };
        Some(
            overlay(p)
                .child(
                    column()
                        .w(px(760.))
                        .max_h(px(530.))
                        .p_4()
                        .bg(rgb(p.surface))
                        .rounded(px(11.))
                        .shadow_lg()
                        .child(
                            line()
                                .justify_between()
                                .child(div().font_weight(FontWeight::SEMIBOLD).child(title))
                                .child(quiet("close-wps-panel", "关闭", p, false).on_click(
                                    cx.listener(|view, _, _, cx| {
                                        view.close_wps_panel();
                                        cx.notify();
                                    }),
                                )),
                        )
                        .child(
                            column()
                                .id("wps-modal-body")
                                .min_h_0()
                                .overflow_y_scroll()
                                .child(body),
                        ),
                )
                .into_any_element(),
        )
    }

    fn render_wps_draft(
        &self,
        draft: &Draft,
        disabled: bool,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let excel = draft.raw["source_type"] != "kdocs";
        let dirty = self.wps_dirty(cx);
        let mut form = column().gap(px(10.)).child(
            line()
                .gap(px(10.))
                .child(
                    div().min_w_0().flex_1().child(
                        Input::new(&draft.fields["name"])
                            .disabled(disabled)
                            .aria_label("配置名称"),
                    ),
                )
                .child(
                    line()
                        .p(px(2.))
                        .rounded(px(8.))
                        .border_1()
                        .border_color(rgb(p.border))
                        .bg(rgb(p.subtle))
                        .children([(true, "本地表格"), (false, "金山文档")].map(
                            |(local, label)| {
                                quiet(label, label, p, disabled)
                                    .h(px(26.))
                                    .when(local == excel, |tab| {
                                        tab.bg(rgb(p.surface)).font_weight(FontWeight::SEMIBOLD)
                                    })
                                    .on_click(cx.listener(move |view, _, _, cx| {
                                        if let Some(draft) =
                                            view.wps.draft.as_mut().filter(|_| !disabled)
                                        {
                                            draft.raw["source_type"] =
                                                json!(if local { "excel" } else { "kdocs" });
                                            view.wps.sheets.clear();
                                            cx.notify();
                                        }
                                    }))
                            },
                        )),
                ),
        );
        for (key, label) in ROW_FIELDS {
            if key == "name" || (key == "local_file" && !excel) || (key == "source_url" && excel) {
                continue;
            }
            let mut row = line().w_full().min_w_0().gap_2().child(
                div().flex_1().min_w_0().child(
                    Input::new(&draft.fields[key])
                        .disabled(disabled)
                        .aria_label(label),
                ),
            );
            if key == "local_file" {
                row = row.child(
                    quiet("wps-pick-local", "选择", p, disabled)
                        .aria_label("选择 Excel")
                        .on_click(cx.listener(move |_, _, window, cx| {
                            if disabled {
                                return;
                            }
                            let picker = platform::pick_file(
                                window,
                                "选择来源 Excel",
                                None,
                                &["xlsx", "xlsm", "xls"],
                            );
                            cx.spawn_in(window, async move |view, cx| {
                                if let Some(path) = picker.await {
                                    let _ = view.update_in(cx, |view, window, cx| {
                                        if let Some(draft) = &view.wps.draft {
                                            draft.fields["local_file"].update(cx, |input, cx| {
                                                input.set_value(
                                                    path.to_string_lossy().into_owned(),
                                                    window,
                                                    cx,
                                                )
                                            });
                                            view.inspect_wps(false, window, cx);
                                        }
                                    });
                                }
                            })
                            .detach();
                        })),
                );
            }
            if key != "name" {
                row = row.child(
                    button(
                        SharedString::from(format!("wps-sheets-{key}")),
                        "↻",
                        p,
                        false,
                        disabled,
                    )
                    .px(px(6.))
                    .aria_label(if key == "local_file" {
                        "刷新工作表"
                    } else {
                        "读取在线工作表"
                    })
                    .on_click(cx.listener(move |view, _, window, cx| {
                        if !disabled {
                            view.inspect_wps(key == "kdocs_url", window, cx);
                        }
                    })),
                );
            }
            let visible_label = match key {
                "local_file" => "本地文件",
                "source_url" => "来源链接",
                _ => "目标链接",
            };
            form = form.child(Self::label_row_width(visible_label, false, p, 66., row));
        }
        form = form.when(!self.wps.sheets.is_empty(), |form| {
            form.child(self.wps.sheets.clone())
        });
        let mut table = column().min_w(px(460.)).child(
            line()
                .gap_1()
                .bg(rgb(p.surface))
                .border_b_1()
                .border_color(rgb(p.border))
                .px(px(4.))
                .h(px(28.))
                .children(
                    REGION_FIELDS
                        .into_iter()
                        .enumerate()
                        .map(|(i, (_, title))| {
                            div()
                                .when(i == 0 || i == 3, |cell| {
                                    cell.w(relative(0.21)).flex_shrink_0()
                                })
                                .when(i != 0 && i != 3, |cell| cell.flex_1())
                                .min_w_0()
                                .px_1()
                                .text_size(px(11.))
                                .font_weight(FontWeight::SEMIBOLD)
                                .text_color(rgb(p.muted))
                                .child(title)
                        }),
                )
                .child(div().w(px(54.))),
        );
        for (index, region) in draft.regions.iter().enumerate() {
            let group = SharedString::from(format!("wps-region-{index}"));
            table = table.child(
                line()
                    .group(group.clone())
                    .gap_1()
                    .px_1()
                    .py_1()
                    .border_b_1()
                    .border_color(rgb(p.border_subtle))
                    .children(region.iter().enumerate().map(|(i, field)| {
                        let label = REGION_FIELDS[i].1;
                        div().flex_1().min_w_0().child(
                            Input::new(field)
                                .disabled(disabled)
                                .aria_label(format!("第 {} 行 {label}", index + 1)),
                        )
                    }))
                    .child(
                        line()
                            .w(px(54.))
                            .gap_1()
                            .child(
                                quiet(("wps-region-copy", index), "⧉", p, disabled)
                                    .aria_label(format!("复制第 {} 行", index + 1))
                                    .h(px(22.))
                                    .px_1()
                                    .opacity(0.)
                                    .group_hover(group.clone(), |button| button.opacity(1.))
                                    .focus_visible(|button| button.opacity(1.))
                                    .on_click(cx.listener(move |view, _, window, cx| {
                                        if let Some(draft) =
                                            view.wps.draft.as_mut().filter(|draft| {
                                                !disabled && index < draft.regions.len()
                                            })
                                        {
                                            let values: [String; 6] = draft.regions[index]
                                                .clone()
                                                .map(|field| field.read(cx).value().to_string());
                                            draft.regions.insert(
                                                index + 1,
                                                values.map(|value| input(&value, window, cx)),
                                            );
                                            cx.notify();
                                        }
                                    })),
                            )
                            .child(
                                quiet(("wps-region-remove", index), "×", p, disabled)
                                    .aria_label(format!("删除第 {} 行", index + 1))
                                    .h(px(22.))
                                    .px_1()
                                    .opacity(0.)
                                    .group_hover(group, |button| button.opacity(1.))
                                    .focus_visible(|button| button.opacity(1.))
                                    .on_click(cx.listener(move |view, _, _, cx| {
                                        if let Some(draft) =
                                            view.wps.draft.as_mut().filter(|draft| {
                                                !disabled && index < draft.regions.len()
                                            })
                                        {
                                            draft.regions.remove(index);
                                            cx.notify();
                                        }
                                    })),
                            ),
                    ),
            );
        }
        form.child(
            line()
                .justify_between()
                .pt_2()
                .child(
                    div()
                        .text_size(px(12.))
                        .font_weight(FontWeight::SEMIBOLD)
                        .text_color(rgb(p.muted))
                        .child(format!("写入区域（{}）", draft.regions.len())),
                )
                .child(
                    quiet("wps-region-add", "+ 添加区域", p, disabled).on_click(cx.listener(
                        move |view, _, window, cx| {
                            if let Some(draft) = view.wps.draft.as_mut().filter(|_| !disabled) {
                                let prior = draft
                                    .regions
                                    .last()
                                    .map(|row| {
                                        [0, 3].map(|key| row[key].read(cx).value().to_string())
                                    })
                                    .unwrap_or_default();
                                let values = std::array::from_fn(|i| {
                                    let text = match i {
                                        0 => &prior[0],
                                        3 => &prior[1],
                                        _ => "",
                                    };
                                    input(text, window, cx)
                                });
                                draft.regions.push(values);
                                cx.notify();
                            }
                        },
                    )),
                ),
        )
        .child(
            div()
                .id("wps-regions")
                .role(Role::Table)
                .aria_label("写入区域")
                .min_w_0()
                .max_h(px(360.))
                .overflow_x_scroll()
                .overflow_y_scroll()
                .child(table),
        )
        .when(dirty || self.wps.saving, |form| {
            form.child(
                line()
                    .gap_2()
                    .px_3()
                    .py(px(7.))
                    .rounded(px(11.))
                    .border_1()
                    .border_color(rgb(p.strong))
                    .bg(rgb(p.surface))
                    .shadow_lg()
                    .child(div().size(px(6.5)).rounded_full().bg(rgb(0xf59e0b)))
                    .child(
                        div()
                            .flex_1()
                            .text_color(rgb(p.muted))
                            .child(if self.wps.saving {
                                "保存中…"
                            } else {
                                "有未保存修改"
                            }),
                    )
                    .child(
                        quiet("wps-discard", "还原", p, disabled)
                            .h(px(28.))
                            .on_click(cx.listener(move |view, _, window, cx| {
                                if !disabled {
                                    if let Some(index) =
                                        view.wps.draft.as_ref().map(|draft| draft.index)
                                    {
                                        view.edit_wps(index, window, cx);
                                    }
                                }
                            })),
                    )
                    .child(
                        button("wps-save", "保存配置  Ctrl+S", p, true, disabled)
                            .h(px(28.))
                            .aria_label("保存配置")
                            .on_click(cx.listener(move |view, _, window, cx| {
                                if !disabled {
                                    view.validate_wps(window, cx);
                                }
                            })),
                    ),
            )
        })
        .when_some(self.wps.save_feedback.as_ref(), |form, feedback| match feedback {
            Err(error) => form.child(div().text_color(rgb(p.danger)).child(error.clone())),
            Ok(()) if !dirty => form.child(div().text_color(rgb(p.muted)).child("配置已保存")),
            Ok(()) => form,
        })
    }

    fn render_recovery(&self, disabled: bool, p: Palette, cx: &Context<Self>) -> Div {
        let revision = self.wps.recovery["revision"].clone();
        let mut panel = column()
            .gap_2()
            .p_2()
            .border_1()
            .border_color(rgb(p.border))
            .child("核对上次写入结果");
        for (index, target) in rows(&self.wps.recovery["targets"]).iter().enumerate() {
            let state = text(&target["state"]);
            let indexes: BTreeSet<usize> = rows(&target["indexes"])
                .iter()
                .filter_map(|v| v.as_u64().map(|v| v as usize))
                .collect();
            let unknown = state == "unknown";
            let ranges = rows(&target["ranges"])
                .iter()
                .map(text)
                .collect::<Vec<_>>()
                .join("、");
            let can_retry =
                !disabled && !indexes.is_empty() && matches!(state, "pending" | "unknown");
            let revision = revision.clone();
            panel = panel.child(
                column()
                    .gap_1()
                    .child(format!(
                        "{} · {}",
                        text(&target["label"]),
                        match state {
                            "pending" => "未写入",
                            "verified" => "回读一致",
                            _ => "结果不明",
                        }
                    ))
                    .child(ranges.clone())
                    .when(can_retry, |row| {
                        row.child(
                            button(("wps-recover", index), "核对后继续写入", p, false, false)
                                .on_click(cx.listener(move |view, _, window, cx| {
                                    let gate = if unknown {
                                        format!("该目标可能已写入部分或全部数据。请先在线核对以下区域，再确认重新覆盖。\n{ranges}")
                                    } else {
                                        String::new()
                                    };
                                    let values = view.wps_task_values(
                                        &indexes,
                                        json!({"revision": revision, "reviewed": unknown}),
                                    );
                                    view.wps.review = false;
                                    view.prepare_action(
                                        TOOL.into(),
                                        "run".into(),
                                        values,
                                        gate,
                                        window,
                                        cx,
                                    );
                                })),
                        )
                    }),
            );
        }
        panel.child(
            button("wps-review-done", "结束本批次", p, false, disabled).on_click(cx.listener(
                move |_, _, window, cx| {
                    if disabled {
                        return;
                    }
                    let revision = revision.clone();
                    let prompt = window.prompt(
                        PromptLevel::Warning,
                        "结束本批次？",
                        Some("请逐份核对在线表格。结束后将移除本批次的防重复写入记录。"),
                        &["已核对，结束批次", "取消"],
                        cx,
                    );
                    cx.spawn_in(window, async move |view, cx| {
                        if prompt.await == Ok(0) {
                            let _ = view.update_in(cx, |view, window, cx| {
                                view.call(
                                    "wps.review",
                                    json!({"revision": revision, "reviewed": true}),
                                    window,
                                    cx,
                                    |view, result, window, cx| match result {
                                        Ok(_) => {
                                            view.wps.selected.clear();
                                            view.wps.review = false;
                                            view.load_wps_recovery(window, cx);
                                        }
                                        Err(error) => view.error = error,
                                    },
                                );
                            });
                        }
                    })
                    .detach();
                },
            )),
        )
    }
}

fn sheet_names(sheets: &Value) -> String {
    rows(sheets)
        .iter()
        .map(|sheet| {
            sheet
                .as_str()
                .unwrap_or_else(|| sheet["name"].as_str().unwrap_or(""))
        })
        .filter(|name| !name.is_empty())
        .collect::<Vec<_>>()
        .join(" · ")
}
