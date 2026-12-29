//! Unified log data model, timestamp/duration formatting, friendly translation engine,
//! and shared GPUI log panel renderer used by both the bottom drawer and task record modal.
use crate::{
    text,
    theme::{column, line, quiet, Palette, MONO_FONT_FAMILY},
    Pilot,
};
use gpui_kit::{
    component::input::{Input, InputState},
    prelude::*,
    *,
};
use regex::Regex;
use serde_json::{json, Value};
use std::path::Path;
use std::sync::OnceLock;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LogEntry {
    pub time: String, // "HH:MM:SS" (empty if loaded from disk without per-line timestamps)
    pub raw: String,  // redacted single-line raw text
}

impl LogEntry {
    pub fn new(time: impl Into<String>, raw: impl Into<String>) -> Self {
        Self {
            time: time.into(),
            raw: raw.into(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LogLevel {
    Info,
    Success,
    Warning,
    Error,
    Detail,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub enum LogViewMode {
    #[default]
    Friendly,
    Raw,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DisplayLogLine {
    pub time: String,
    pub text: String,
    pub level: LogLevel,
    pub raw: String,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FriendlyLogs {
    pub lines: Vec<DisplayLogLine>,
    pub hidden_count: usize,
}

/// Normalize ISO-like timestamps (with `T`, fractional seconds, or timezone suffix)
/// to `YYYY-MM-DD HH:MM:SS` (accurate to seconds).
pub fn format_timestamp(iso: &str) -> String {
    let trimmed = iso.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let bytes = trimmed.as_bytes();
    if bytes.len() >= 19
        && bytes[..19].is_ascii()
        && bytes[4] == b'-'
        && bytes[7] == b'-'
        && (bytes[10] == b'T' || bytes[10] == b' ')
        && bytes[13] == b':'
        && bytes[16] == b':'
    {
        return format!("{} {}", &trimmed[..10], &trimmed[11..19]);
    }
    trimmed.to_owned()
}

/// Extract `HH:MM:SS` from an ISO timestamp or time string.
pub fn format_time_hms(iso: &str) -> String {
    let trimmed = iso.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let normalized = format_timestamp(trimmed);
    if normalized.len() == 19
        && normalized.is_ascii()
        && normalized.as_bytes()[10] == b' '
    {
        return normalized[11..19].to_owned();
    }
    let bytes = trimmed.as_bytes();
    if bytes.len() >= 8 && bytes[..8].is_ascii() && bytes[2] == b':' && bytes[5] == b':' {
        return trimmed[..8].to_owned();
    }
    String::new()
}

/// Compute human-readable task duration between `started_at` and `finished_at`.
pub fn format_duration(started_at: &str, finished_at: &str) -> Option<String> {
    let start_norm = format_timestamp(started_at);
    let end_norm = format_timestamp(finished_at);
    if start_norm.len() != 19
        || end_norm.len() != 19
        || !start_norm.is_ascii()
        || !end_norm.is_ascii()
    {
        return None;
    }
    let start_iso = format!("{}T{}", &start_norm[..10], &start_norm[11..19]);
    let end_iso = format!("{}T{}", &end_norm[..10], &end_norm[11..19]);
    let start = start_iso.parse::<jiff::civil::DateTime>().ok()?;
    let end = end_iso.parse::<jiff::civil::DateTime>().ok()?;
    let span = start.until((jiff::Unit::Second, end)).ok()?;
    let total_secs = span.get_seconds();
    if total_secs < 0 {
        return None;
    }
    if total_secs == 0 {
        return Some("不足 1 秒".to_owned());
    }
    let hours = total_secs / 3600;
    let minutes = (total_secs % 3600) / 60;
    let seconds = total_secs % 60;
    if hours > 0 {
        if seconds > 0 {
            Some(format!("{hours} 小时 {minutes} 分 {seconds} 秒"))
        } else if minutes > 0 {
            Some(format!("{hours} 小时 {minutes} 分"))
        } else {
            Some(format!("{hours} 小时"))
        }
    } else if minutes > 0 {
        if seconds > 0 {
            Some(format!("{minutes} 分 {seconds} 秒"))
        } else {
            Some(format!("{minutes} 分"))
        }
    } else {
        Some(format!("{seconds} 秒"))
    }
}

pub fn classify_level(line: &str) -> LogLevel {
    const ERROR_MARKERS: &[&str] = &[
        "错误",
        "失败",
        "异常",
        "Error:",
        "Exception:",
        "命令退出码",
        "Traceback",
    ];
    const WARNING_MARKERS: &[&str] = &[
        "告警",
        "警告",
        "未找到",
        "未取数",
        "待人工填写",
        "需人工核对",
        "已等待",
        "缺少",
        "精度提示",
    ];
    const SUCCESS_MARKERS: &[&str] = &[
        "已完成",
        "完成",
        "已保存",
        "已生成",
        "上传成功",
        "自动登录成功",
        "核对通过",
    ];

    if ERROR_MARKERS.iter().any(|m| line.contains(m)) {
        LogLevel::Error
    } else if WARNING_MARKERS.iter().any(|m| line.contains(m)) {
        LogLevel::Warning
    } else if SUCCESS_MARKERS.iter().any(|m| line.contains(m)) {
        LogLevel::Success
    } else {
        LogLevel::Info
    }
}

fn is_library_warning(line: &str) -> bool {
    ["UserWarning:", "DeprecationWarning:", "FutureWarning:"]
        .iter()
        .any(|marker| line.contains(marker))
}

fn is_traceback_header(trimmed: &str) -> bool {
    trimmed == "Traceback (most recent call last):"
        || trimmed.starts_with("During handling of the above exception")
        || trimmed.starts_with("The above exception was the direct cause")
}

fn is_traceback_frame(line: &str) -> bool {
    let trimmed = line.trim_start();
    trimmed.starts_with("File \"") && trimmed.contains(", line ")
}

fn shorten_windows_paths(text: &str) -> String {
    static WIN_PATH: OnceLock<Regex> = OnceLock::new();
    let re = WIN_PATH.get_or_init(|| {
        Regex::new(r#"(?i)[A-Z]:\\(?:[^\\:*?"<>|\r\n]+\\){2,}[^\\:*?"<>|\r\n]+"#).unwrap()
    });
    re.replace_all(text, |caps: &regex::Captures| {
        let full = &caps[0];
        let trimmed = full.trim_end_matches(|c: char| matches!(c, ',' | ';' | ')' | ']' | '"' | '\''));
        let suffix = &full[trimmed.len()..];
        let parts: Vec<&str> = trimmed.split('\\').filter(|s| !s.is_empty()).collect();
        if parts.len() >= 3 {
            let parent = parts[parts.len() - 2];
            let leaf = parts[parts.len() - 1];
            format!("…\\{parent}\\{leaf}{suffix}")
        } else {
            full.to_owned()
        }
    })
    .into_owned()
}

fn translate_json_line(trimmed: &str) -> Option<String> {
    if !(trimmed.starts_with('{') && trimmed.ends_with('}')) {
        return None;
    }
    let Value::Object(map) = serde_json::from_str::<Value>(trimmed).ok()? else {
        return None;
    };
    let stage = map
        .get("stage")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let message = map
        .get("message")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let mut details = Vec::new();
    for key in ["master", "output", "output_path", "file", "path", "workbook"] {
        if let Some(val) = map.get(key).and_then(Value::as_str).map(str::trim) {
            if !val.is_empty() {
                let display = Path::new(val)
                    .file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_else(|| val.to_owned());
                if !details.contains(&display) {
                    details.push(display);
                }
            }
        }
    }

    match (stage, message) {
        (Some(s), Some(m)) if s != m => {
            if details.is_empty() {
                Some(format!("{s}：{m}"))
            } else {
                Some(format!("{s}：{m}（{}）", details.join("、")))
            }
        }
        (Some(s), _) => {
            if details.is_empty() {
                Some(s.to_owned())
            } else {
                Some(format!("{s}：{}", details.join("、")))
            }
        }
        (None, Some(m)) => {
            if details.is_empty() {
                Some(m.to_owned())
            } else {
                Some(format!("{m}（{}）", details.join("、")))
            }
        }
        (None, None) => None,
    }
}

fn translate_friendly_text(raw: &str) -> String {
    let trimmed = raw.trim();

    if trimmed.starts_with("已获得登录态锁：") || trimmed.starts_with("已获得登录态锁:") {
        return "已锁定当前工具的登录状态（防止多任务冲突）".to_owned();
    }
    if let Some(idx) = trimmed.find("登录态锁已释放") {
        let prefix = &trimmed[..idx + "登录态锁已释放".len()];
        return prefix.to_owned();
    }

    if let Some(translated) = translate_json_line(trimmed) {
        return shorten_windows_paths(&translated);
    }

    let mut text = trimmed
        .replace(
            "rendered-page-crop",
            "页面图像裁剪（已从 PDF 页面渲染识别图表）",
        )
        .replace("embedded-image", "PDF 内嵌原图");

    text = shorten_windows_paths(&text);
    text
}

/// Transform raw log entries into user-friendly display lines, folding technical noise
/// (Python warnings, traceback frames) and translating internal/English tags.
pub fn build_friendly_lines(entries: &[LogEntry]) -> FriendlyLogs {
    let mut lines = Vec::new();
    let mut hidden_count = 0usize;
    let mut skip_warning_source = false;
    let mut in_traceback = false;

    for entry in entries {
        let raw = entry.raw.trim_end_matches(&['\r', '\n'][..]);
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }

        if skip_warning_source {
            skip_warning_source = false;
            if raw.starts_with(' ') || raw.starts_with('\t') {
                hidden_count += 1;
                continue;
            }
        }

        if is_library_warning(raw) {
            hidden_count += 1;
            skip_warning_source = true;
            continue;
        }

        if is_traceback_header(trimmed) {
            in_traceback = true;
            hidden_count += 1;
            continue;
        }

        if in_traceback {
            if raw.starts_with(' ') || raw.starts_with('\t') || is_traceback_frame(raw) {
                hidden_count += 1;
                continue;
            }
            in_traceback = false;
            let mut msg = shorten_windows_paths(trimmed);
            if !msg.contains("原始日志") {
                msg.push_str("（可在「原始日志」查看完整技术堆栈）");
            }
            lines.push(DisplayLogLine {
                time: entry.time.clone(),
                text: msg,
                level: LogLevel::Error,
                raw: raw.to_owned(),
            });
            continue;
        }

        if is_traceback_frame(raw) {
            hidden_count += 1;
            continue;
        }

        let friendly = translate_friendly_text(raw);
        let level = classify_level(&friendly);
        lines.push(DisplayLogLine {
            time: entry.time.clone(),
            text: friendly,
            level,
            raw: raw.to_owned(),
        });
    }

    FriendlyLogs {
        lines,
        hidden_count,
    }
}

pub fn build_raw_lines(entries: &[LogEntry]) -> Vec<DisplayLogLine> {
    entries
        .iter()
        .map(|entry| {
            let raw = entry.raw.trim_end_matches(&['\r', '\n'][..]).to_owned();
            let level = if is_library_warning(&raw)
                || is_traceback_header(raw.trim())
                || is_traceback_frame(&raw)
            {
                LogLevel::Detail
            } else {
                classify_level(&raw)
            };
            DisplayLogLine {
                time: entry.time.clone(),
                text: raw.clone(),
                level,
                raw,
            }
        })
        .collect()
}

/// Return the latest meaningful friendly line for the bottom live status bar.
pub fn latest_friendly_preview(entries: &[LogEntry]) -> Option<String> {
    let friendly = build_friendly_lines(entries);
    friendly
        .lines
        .last()
        .map(|item| item.text.split_whitespace().collect::<Vec<_>>().join(" "))
        .filter(|s| !s.is_empty())
}

/// Extract error lines from raw entries for "复制错误".
pub fn extract_error_lines(entries: Option<&Vec<LogEntry>>) -> Vec<String> {
    entries
        .into_iter()
        .flatten()
        .filter(|entry| {
            ["错误", "失败", "异常", "Error", "Exception", "Traceback", "命令退出码"]
                .iter()
                .any(|needle| entry.raw.contains(needle))
        })
        .map(|entry| {
            let raw = entry.raw.trim_end_matches(&['\r', '\n'][..]);
            if entry.time.is_empty() {
                raw.to_owned()
            } else {
                format!("[{}] {}", entry.time, raw)
            }
        })
        .collect()
}

/// Format complete raw logs with standardized metadata header for "复制全部" and "导出".
/// Always outputs full raw logs regardless of the current view mode.
pub fn format_raw_export(
    tool_name: &str,
    version: &str,
    started_at: &str,
    finished_at: &str,
    entries: Option<&Vec<LogEntry>>,
) -> String {
    let mut header = format!("模块：{tool_name}  版本：{version}");
    let started = format_timestamp(started_at);
    if !started.is_empty() {
        header.push_str(&format!("  开始时间：{started}"));
    }
    if let Some(duration) = format_duration(started_at, finished_at) {
        header.push_str(&format!("  耗时：{duration}"));
    }
    let mut out = String::from(header);
    if let Some(entries) = entries {
        for entry in entries {
            out.push('\n');
            let raw = entry.raw.trim_end_matches(&['\r', '\n'][..]);
            if entry.time.is_empty() {
                out.push_str(raw);
            } else {
                out.push('[');
                out.push_str(&entry.time);
                out.push_str("] ");
                out.push_str(raw);
            }
        }
    }
    out
}

pub struct LogPanelSpec<'a> {
    pub id_prefix: &'static str,
    pub task: &'a Value,
    pub tool_id: String,
    pub tool_name: String,
    pub entries: Option<&'a Vec<LogEntry>>,
    pub loading: bool,
    pub mode: LogViewMode,
    pub search: &'a Entity<InputState>,
    pub scroll: &'a ScrollHandle,
    pub notice: &'a str,
    pub height: Pixels,
    pub closable: bool,
    pub is_record: bool,
}

fn level_colors(level: LogLevel, p: Palette) -> (u32, u32) {
    match level {
        LogLevel::Error => (p.danger, p.danger),
        LogLevel::Warning => (p.warning, p.warning),
        LogLevel::Success => (p.success, p.text),
        LogLevel::Detail => (p.muted, p.muted),
        LogLevel::Info => (p.accent, p.text),
    }
}

impl Pilot {
    pub(crate) fn render_log_panel(
        &self,
        spec: LogPanelSpec<'_>,
        p: Palette,
        cx: &Context<Self>,
    ) -> Div {
        let query = spec.search.read(cx).value();
        let query_lower = query.to_lowercase();
        let started_raw = text(&spec.task["started_at"]);
        let started_fallback = if started_raw.is_empty() {
            text(&spec.task["created_at"])
        } else {
            started_raw
        };
        let finished_raw = text(&spec.task["finished_at"]);
        let started_display = format_timestamp(started_fallback);
        let duration_display = format_duration(started_fallback, finished_raw);

        let entries_slice: &[LogEntry] = spec.entries.map(Vec::as_slice).unwrap_or(&[]);
        let (all_display, hidden_count) = match spec.mode {
            LogViewMode::Friendly => {
                let friendly = build_friendly_lines(entries_slice);
                (friendly.lines, friendly.hidden_count)
            }
            LogViewMode::Raw => (build_raw_lines(entries_slice), 0),
        };

        let matched: Vec<DisplayLogLine> = all_display
            .into_iter()
            .filter(|item| {
                query_lower.is_empty()
                    || item.text.to_lowercase().contains(&query_lower)
                    || item.time.contains(query.as_ref())
            })
            .collect();

        let export_text = format_raw_export(
            &spec.tool_name,
            text(&self.boot["version"]),
            started_fallback,
            finished_raw,
            spec.entries,
        );
        let copy_all_text = export_text.clone();
        let error_lines = extract_error_lines(spec.entries);
        let prefix = spec.id_prefix;
        let is_record = spec.is_record;
        let export_tool_id = if spec.tool_id.is_empty() {
            self.current.clone()
        } else {
            spec.tool_id.clone()
        };

        let mode_switch = line()
            .p(px(2.))
            .rounded(px(6.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.surface))
            .children(
                [
                    (LogViewMode::Friendly, "易懂视图"),
                    (LogViewMode::Raw, "原始日志"),
                ]
                .map(|(mode, label)| {
                    let selected = spec.mode == mode;
                    quiet(
                        SharedString::from(format!("{prefix}-mode-{label}")),
                        label,
                        p,
                        false,
                    )
                    .h(px(20.))
                    .px(px(7.))
                    .rounded(px(4.))
                    .text_size(px(11.))
                    .when(selected, |btn| {
                        btn.bg(rgb(p.selection))
                            .text_color(rgb(p.accent))
                            .font_weight(FontWeight::SEMIBOLD)
                    })
                    .on_click(cx.listener(move |view, _, _, cx| {
                        if is_record {
                            view.record_log_mode = mode;
                        } else {
                            view.log_mode = mode;
                        }
                        cx.notify();
                    }))
                }),
            );

        let mut meta_parts = Vec::new();
        if !spec.tool_name.is_empty() {
            meta_parts.push(spec.tool_name.clone());
        }
        if !started_display.is_empty() {
            meta_parts.push(format!("开始：{started_display}"));
        } else if !finished_raw.is_empty() {
            let fin = format_timestamp(finished_raw);
            if !fin.is_empty() {
                meta_parts.push(format!("完成：{fin}"));
            }
        }
        if let Some(dur) = duration_display {
            meta_parts.push(format!("耗时：{dur}"));
        }

        let toolbar = line()
            .gap_2()
            .flex_wrap()
            .child(
                div()
                    .font_weight(FontWeight::SEMIBOLD)
                    .text_size(px(12.))
                    .child("运行日志"),
            )
            .child(mode_switch)
            .child(
                line()
                    .h(px(24.))
                    .w(px(156.))
                    .rounded(px(6.))
                    .bg(rgb(p.surface))
                    .border_1()
                    .border_color(rgb(p.border))
                    .child(
                        Input::new(spec.search)
                            .appearance(false)
                            .aria_label("查找日志"),
                    ),
            )
            .when(!query.is_empty(), |bar| {
                bar.child(
                    div()
                        .text_size(px(11.))
                        .text_color(rgb(p.muted))
                        .child(format!("匹配 {} 行", matched.len())),
                )
            })
            .when(!spec.notice.is_empty(), |bar| {
                bar.child(
                    div()
                        .text_size(px(11.))
                        .text_color(rgb(p.accent))
                        .child(spec.notice.to_owned()),
                )
            })
            .child(div().flex_1())
            .child(
                quiet(
                    SharedString::from(format!("{prefix}-copy-error")),
                    "复制错误",
                    p,
                    false,
                )
                .h(px(24.))
                .text_size(px(11.5))
                .on_click(cx.listener(move |view, _, _, cx| {
                    let msg = if error_lines.is_empty() {
                        "未发现错误行".to_owned()
                    } else {
                        cx.write_to_clipboard(ClipboardItem::new_string(error_lines.join("\n")));
                        format!("已复制 {} 行", error_lines.len())
                    };
                    if is_record {
                        view.record_log_notice = msg;
                    } else {
                        view.log_notice = msg;
                    }
                    cx.notify();
                })),
            )
            .child(
                quiet(
                    SharedString::from(format!("{prefix}-copy-log")),
                    "复制全部",
                    p,
                    false,
                )
                .h(px(24.))
                .text_size(px(11.5))
                .on_click(cx.listener(move |view, _, _, cx| {
                    cx.write_to_clipboard(ClipboardItem::new_string(copy_all_text.clone()));
                    if is_record {
                        view.record_log_notice = "原始日志已复制".into();
                    } else {
                        view.log_notice = "原始日志已复制".into();
                    }
                    cx.notify();
                })),
            )
            .child(
                quiet(
                    SharedString::from(format!("{prefix}-save-log")),
                    "导出",
                    p,
                    false,
                )
                .h(px(24.))
                .text_size(px(11.5))
                .on_click(cx.listener(move |view, _, window, cx| {
                    view.call(
                        "ui.logs.save",
                        json!({"tool_id": export_tool_id, "text": export_text}),
                        window,
                        cx,
                        |view, result, window, cx| match result {
                            Ok(path) => {
                                let _ = window.prompt(
                                    PromptLevel::Info,
                                    "保存日志",
                                    Some(&format!("已保存：{}", text(&path))),
                                    &["确定"],
                                    cx,
                                );
                            }
                            Err(error) => view.error = error,
                        },
                    );
                })),
            )
            .when(spec.closable, |bar| {
                bar.child(
                    quiet(
                        SharedString::from(format!("{prefix}-close-log")),
                        "×",
                        p,
                        false,
                    )
                    .aria_label("收起日志")
                    .px_1()
                    .h(px(24.))
                    .on_click(cx.listener(|view, _, window, cx| view.toggle_log(window, cx))),
                )
            });

        let meta_bar = line()
            .gap_2()
            .flex_wrap()
            .text_size(px(11.))
            .text_color(rgb(p.muted))
            .child(meta_parts.join(" · "))
            .when(spec.mode == LogViewMode::Friendly && hidden_count > 0, |bar| {
                bar.child(
                    div()
                        .px(px(6.))
                        .py(px(1.))
                        .rounded(px(4.))
                        .bg(rgb(p.surface))
                        .border_1()
                        .border_color(rgb(p.border))
                        .text_size(px(10.5))
                        .text_color(rgb(p.muted))
                        .child(format!("已折叠 {hidden_count} 条技术细节")),
                )
            });

        let body = column()
            .id(SharedString::from(format!("{prefix}-execution-log")))
            .track_scroll(spec.scroll)
            .h(spec.height)
            .px(px(10.))
            .py_2()
            .gap(px(3.))
            .overflow_y_scroll()
            .text_size(px(11.5))
            .line_height(px(17.))
            .rounded(px(6.))
            .border_1()
            .border_color(rgb(p.border))
            .bg(rgb(p.surface))
            .when(spec.loading && entries_slice.is_empty(), |log| {
                log.child(
                    div()
                        .text_color(rgb(p.muted))
                        .child("正在加载历史日志…"),
                )
            })
            .when(!spec.loading && entries_slice.is_empty(), |log| {
                log.child(
                    div()
                        .text_color(rgb(p.muted))
                        .child("暂无运行日志"),
                )
            })
            .when(
                !spec.loading && !entries_slice.is_empty() && matched.is_empty(),
                |log| {
                    log.child(div().text_color(rgb(p.muted)).child(if query.is_empty() {
                        "当前视图下无显示内容，可切换至「原始日志」查看"
                    } else {
                        "未找到匹配内容"
                    }))
                },
            )
            .when(!matched.is_empty(), |log| {
                let is_raw = spec.mode == LogViewMode::Raw;
                log.children(matched.into_iter().map(|item| {
                    let (dot_color, text_color) = level_colors(item.level, p);
                    div()
                        .flex()
                        .items_start()
                        .flex_shrink_0()
                        .gap(px(7.))
                        .when(!item.time.is_empty(), |row| {
                            row.child(
                                div()
                                    .w(px(58.))
                                    .flex_shrink_0()
                                    .font_family(MONO_FONT_FAMILY)
                                    .text_size(px(11.))
                                    .text_color(rgb(p.muted))
                                    .child(item.time),
                            )
                        })
                        .child(
                            div()
                                .mt(px(5.5))
                                .size(px(5.5))
                                .flex_shrink_0()
                                .rounded_full()
                                .bg(rgb(dot_color)),
                        )
                        .child(
                            div()
                                .flex_1()
                                .min_w_0()
                                .text_color(rgb(text_color))
                                .when(is_raw, |t| t.font_family(MONO_FONT_FAMILY))
                                .child(item.text),
                        )
                }))
            });

        column()
            .gap(px(5.))
            .child(toolbar)
            .when(!meta_parts.is_empty() || hidden_count > 0, |panel| {
                panel.child(meta_bar)
            })
            .child(body)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[core::prelude::v1::test]
    fn formats_iso_timestamps_to_seconds() {
        assert_eq!(
            format_timestamp("2026-12-23T21:53:13.123456"),
            "2026-12-23 21:53:13"
        );
        assert_eq!(
            format_timestamp("2026-12-23T21:53:13.1234567+08:00"),
            "2026-12-23 21:53:13"
        );
        assert_eq!(format_timestamp("2026-12-23T21:53:13Z"), "2026-12-23 21:53:13");
        assert_eq!(format_timestamp(""), "");
        assert_eq!(format_time_hms("2026-12-23T21:53:13.123456"), "21:53:13");
        assert_eq!(format_time_hms("21:53:13"), "21:53:13");
        assert_eq!(format_time_hms(""), "");
    }

    #[core::prelude::v1::test]
    fn formats_durations_cleanly() {
        assert_eq!(
            format_duration("2026-12-23T21:53:13", "2026-12-23T21:53:13").as_deref(),
            Some("不足 1 秒")
        );
        assert_eq!(
            format_duration("2026-12-23T21:53:13.123456", "2026-12-23T21:53:31.987654")
                .as_deref(),
            Some("18 秒")
        );
        assert_eq!(
            format_duration("2026-12-23T21:53:00", "2026-12-23T21:55:15").as_deref(),
            Some("2 分 15 秒")
        );
        assert_eq!(
            format_duration("2026-12-23T21:53:00", "2026-12-23T22:55:05").as_deref(),
            Some("1 小时 2 分 5 秒")
        );
        assert_eq!(format_duration("2026-12-23T21:53:00", ""), None);
        assert_eq!(
            format_duration("2026-12-23T21:55:00", "2026-12-23T21:53:00"),
            None
        );
    }

    #[core::prelude::v1::test]
    fn friendly_view_folds_openpyxl_warnings_and_translates_noise() {
        let entries = vec![
            LogEntry::new(
                "21:53:13",
                r"C:\app\.venv\Lib\site-packages\openpyxl\reader\drawings.py:67: UserWarning: Unable to read chart",
            ),
            LogEntry::new("21:53:13", r#"  warn(f"Unable to read chart")"#),
            LogEntry::new(
                "21:53:14",
                r"已获得登录态锁：C:\Users\Demo\AppData\Local\ElectricityToolbox\auth_state.json.lock",
            ),
            LogEntry::new("21:53:15", "图表来源：rendered-page-crop"),
            LogEntry::new("21:53:16", "图表来源：embedded-image"),
            LogEntry::new(
                "21:53:17",
                r#"{"stage": "数据总表已更新", "master": "C:\\Users\\Demo\\Desktop\\数据\\价格总表.xlsx"}"#,
            ),
            LogEntry::new(
                "21:53:18",
                r"结果已保存: C:\Users\Demo\Desktop\复盘\12-23\南方日报.docx",
            ),
            LogEntry::new("21:53:19", "登录态锁已释放：C:\\Users\\Demo\\auth_state.json.lock"),
        ];

        let friendly = build_friendly_lines(&entries);
        assert_eq!(friendly.hidden_count, 2);
        assert_eq!(friendly.lines.len(), 6);
        assert_eq!(
            friendly.lines[0].text,
            "已锁定当前工具的登录状态（防止多任务冲突）"
        );
        assert_eq!(
            friendly.lines[1].text,
            "图表来源：页面图像裁剪（已从 PDF 页面渲染识别图表）"
        );
        assert_eq!(friendly.lines[2].text, "图表来源：PDF 内嵌原图");
        assert_eq!(friendly.lines[3].text, "数据总表已更新：价格总表.xlsx");
        assert_eq!(friendly.lines[4].text, r"结果已保存: …\12-23\南方日报.docx");
        assert_eq!(friendly.lines[4].level, LogLevel::Success);
        assert_eq!(friendly.lines[5].text, "登录态锁已释放");
    }

    #[core::prelude::v1::test]
    fn friendly_view_folds_python_traceback_and_keeps_error_summary() {
        let entries = vec![
            LogEntry::new("21:54:00", "Traceback (most recent call last):"),
            LogEntry::new("21:54:00", r#"  File "task_worker.py", line 27, in main"#),
            LogEntry::new("21:54:00", "    result = execute(...)"),
            LogEntry::new("21:54:00", "ValueError: 缺少必要工作表"),
        ];
        let friendly = build_friendly_lines(&entries);
        assert_eq!(friendly.hidden_count, 3);
        assert_eq!(friendly.lines.len(), 1);
        assert_eq!(friendly.lines[0].level, LogLevel::Error);
        assert!(friendly.lines[0].text.contains("ValueError: 缺少必要工作表"));
        assert!(friendly.lines[0].text.contains("原始日志"));
    }

    #[core::prelude::v1::test]
    fn raw_export_always_contains_complete_raw_logs_and_clean_header() {
        let entries = vec![
            LogEntry::new(
                "21:53:13",
                r"openpyxl\reader\drawings.py:67: UserWarning: Unable to read chart",
            ),
            LogEntry::new("21:53:31", "任务已完成"),
        ];
        let exported = format_raw_export(
            "南方分公司电力市场日报",
            "0.1.53",
            "2026-12-23T21:53:13.123456",
            "2026-12-23T21:53:31.654321",
            Some(&entries),
        );
        assert!(exported.contains("模块：南方分公司电力市场日报  版本：0.1.53"));
        assert!(exported.contains("开始时间：2026-12-23 21:53:13"));
        assert!(exported.contains("耗时：18 秒"));
        assert!(exported.contains("[21:53:13] openpyxl\\reader\\drawings.py:67: UserWarning: Unable to read chart"));
        assert!(exported.contains("[21:53:31] 任务已完成"));
    }

    #[core::prelude::v1::test]
    fn latest_friendly_preview_skips_detail_noise() {
        let entries = vec![
            LogEntry::new("21:53:10", "正在读取清分数据…"),
            LogEntry::new(
                "21:53:11",
                r"openpyxl\reader\drawings.py:67: UserWarning: Unable to read chart",
            ),
            LogEntry::new("21:53:11", "  warn('Unable to read chart')"),
        ];
        assert_eq!(
            latest_friendly_preview(&entries).as_deref(),
            Some("正在读取清分数据…")
        );
    }

    #[core::prelude::v1::test]
    fn non_ascii_timestamps_never_panic_on_byte_boundaries() {
        assert_eq!(format_timestamp("2026-12-23T12:34:中"), "2026-12-23T12:34:中");
        assert_eq!(format_time_hms("12:34:中"), "");
        assert_eq!(format_duration("中文测试长度!", "中文测试长度!"), None);
    }
}
