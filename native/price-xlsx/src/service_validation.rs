//! Public preparation and actual task admission share the same validation path.
//! Business-only inspections (Node review, report extraction, WPS targets) stay
//! with their owners. They cannot choose the executable or cancellation policy.
use super::{
    redact,
    service_catalog::{form, templates},
    service_config::{dialogs, expand, forecast, resolve},
    service_files::{date, extension, pdf_output},
    Client, Config,
};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
};
use unicode_normalization::UnicodeNormalization;

fn string(v: &Value) -> String {
    match v {
        Value::String(s) => s.to_owned(),
        Value::Null => String::new(),
        _ => v.to_string(),
    }
}
fn action(params: &Value) -> &str {
    params
        .get("action")
        .map_or("run", |a| a.as_str().unwrap_or(""))
}
pub fn credentials(p: &Value) -> bool {
    let a = action(p);
    let v = &p["values"];
    match p["tool_id"].as_str().unwrap_or("") {
        "daily-pdf-parser" => a == "login" || v["mode"] != "parse",
        "summary-upload" => {
            a == "login" || (a != "preview" && v.get("mode").is_some_and(|m| m != "summary"))
        }
        "report" => a == "login" || v["fetch_data"] != false,
        "market-report" => a == "login" || v["reuse_preview"] != true,
        "guangdong-price" => a != "predict",
        "power-adjust" => true,
        "online-energy"
        | "wind-forecast"
        | "market-table"
        | "transaction-info"
        | "power-benefit"
        | "spot-price"
        | "group-upload"
        | "private-batch-upload" => true,
        _ => false,
    }
}
fn protected(id: &str, a: &str, v: &Value) -> bool {
    a == "run"
        && match id {
            "private-batch-upload" | "wps-writer" | "group-upload" => true,
            "summary-upload" => v["mode"] != "summary",
            "daily-pdf-parser" => v["mode"] != "parse",
            _ => false,
        }
}
fn cooperative(id: &str, a: &str) -> bool {
    matches!(a, "run" | "update" | "predict" | "preview" | "fetch")
        && matches!(
            id,
            "daily-pdf-parser"
                | "group-upload"
                | "guangdong-price"
                | "market-table"
                | "power-adjust"
                | "power-benefit"
                | "private-batch-upload"
                | "spot-price"
                | "summary-upload"
                | "transaction-info"
                | "wps-writer"
        )
}
fn fields(tool: &Value, raw: Option<&Value>) -> Result<Value, String> {
    let mut input = raw.cloned().unwrap_or_else(|| json!({}));
    let obj = input.as_object_mut().ok_or("参数必须是对象")?;
    let mut specs = tool["fields"].as_array().unwrap().clone();
    if tool["id"] == "market-table" {
        if let Some(day) = obj.remove("run_date") {
            if obj.contains_key("start_date") || obj.contains_key("end_date") {
                return Err("单日参数不能与日期范围同时使用".into());
            }
            obj.insert("start_date".into(), day.clone());
            obj.insert("end_date".into(), day);
        }
    }
    if tool["id"] == "private-batch-upload" {
        obj.remove("verify");
        if let Some(token) = obj.get("batch_review") {
            if !token.as_str().is_some_and(|s| {
                s.is_empty()
                    || s.len() == 64
                        && s.bytes()
                            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
            }) {
                return Err("上传确认标识无效，请重新确认".into());
            }
        }
        specs.push(json!({"key":"batch_review","kind":"text","label":"上传确认标识","default":""}));
    }
    if tool["id"] == "summary-upload" {
        for (k, label) in [
            ("review_fingerprint", "复盘文件核对记录"),
            ("output_file", "汇总输出路径"),
            ("output_review", "汇总目标核对记录"),
        ] {
            specs.push(json!({"key":k,"kind":"text","label":label,"default":""}));
        }
    }
    let fetch_dates = if tool["id"] == "power-adjust" {
        obj.remove("fetch_dates")
    } else {
        None
    };
    if obj
        .keys()
        .any(|k| !specs.iter().any(|f| f["key"] == k.as_str()))
    {
        return Err("包含未知参数".into());
    }
    let mut result = json!({});
    for f in specs {
        let k = f["key"].as_str().unwrap();
        let mut v = obj.remove(k).unwrap_or_else(|| f["default"].clone());
        let label = f["label"].as_str().unwrap();
        match f["kind"].as_str().unwrap() {
            "boolean" => {
                if !v.is_boolean() {
                    return Err(format!("{label}必须为布尔值"));
                }
            }
            "files" => {
                if !v.as_array().is_some_and(|a| a.iter().all(Value::is_string)) {
                    return Err(format!("{label}必须为文件列表"));
                }
            }
            _ if !v.is_string() && !v.is_number() => return Err(format!("{label}格式错误")),
            "select" if !f["choices"].as_array().unwrap().iter().any(|c| c[0] == v) => {
                return Err(format!("{label}选项无效"))
            }
            "date" if v != "" => v = json!(date(&string(&v))?.to_string()),
            _ => {}
        }
        result[k] = v;
    }
    if let (Some(start), Some(end)) = (result["start_date"].as_str(), result["end_date"].as_str()) {
        if !end.is_empty() && start > end {
            return Err("结束日期不能早于开始日期".into());
        }
        if let Some(dates) = fetch_dates {
            let days = dates
                .as_array()
                .filter(|days| !days.is_empty())
                .ok_or("补抓日期必须是非空日期列表")?;
            let mut normalized = std::collections::BTreeSet::new();
            for day in days {
                let day = date(day.as_str().ok_or("补抓日期必须是非空日期列表")?)?.to_string();
                if day.as_str() < start || day.as_str() > end {
                    return Err("补抓日期必须在开始和结束日期之间".into());
                }
                normalized.insert(day);
            }
            result["fetch_dates"] = json!(normalized);
        }
    }
    Ok(result)
}

enum Need {
    File,
    Dir,
    Output,
}
fn required(cfg: &Config, v: &Value, key: &str, need: Need) -> Result<PathBuf, String> {
    let s = string(&v[key]);
    if s.trim().is_empty() {
        return Err(format!("请选择或填写：{key}"));
    }
    let path = resolve(cfg, &expand(s.trim()));
    if !match need {
        Need::File => path.is_file(),
        Need::Dir => path.is_dir(),
        Need::Output => true,
    } {
        return Err(format!("文件或目录不存在：{}", path.display()));
    }
    Ok(path)
}
fn file_list(cfg: &Config, v: &Value) -> Result<Vec<PathBuf>, String> {
    let values = v["files"]
        .as_array()
        .filter(|a| !a.is_empty())
        .ok_or("请至少选择一个文件")?;
    values
        .iter()
        .map(|s| required(cfg, &json!({"file":s}), "file", Need::File))
        .collect()
}
fn batch(cfg: &Config, id: &str, v: &Value) -> Result<(), String> {
    let files = file_list(cfg, v)?;
    let suffix = if id == "section-analysis" {
        required(cfg, v, "topology_path", Need::File)?;
        required(cfg, v, "output_root", Need::Output)?;
        let threshold = string(&v["threshold"])
            .trim()
            .parse::<f64>()
            .map_err(|_| "价差阈值必须是数字")?;
        if !threshold.is_finite() || threshold < 0. {
            return Err("价差阈值必须是不小于 0 的有限数值".into());
        }
        "_500kV分析.html"
    } else {
        required(cfg, v, "output_dir", Need::Output)?;
        "_分析报告.html"
    };
    let mut targets = HashMap::new();
    for source in &files {
        let name = format!(
            "{}{suffix}",
            source.file_stem().unwrap_or_default().to_string_lossy()
        );
        let key = name.nfc().collect::<String>().to_lowercase();
        if let Some(previous) = targets.insert(key, source) {
            if previous != source {
                return Err(format!("分析报告输出文件名冲突：{} 与 {} 都将写入 {name}。请更改输入文件名或分批选择不同输出目录。",previous.display(),source.display()));
            }
        }
    }
    Ok(())
}
fn stations(cfg: &Config, v: &Value, spot: bool) -> Result<(), String> {
    let stations = [
        ("guihu", "归湖", vec!["归湖", "华归"]),
        ("tuolian", "鮀莲", vec!["鮀莲"]),
        ("haifeng", "海风", vec!["海风", "海上风电"]),
    ];
    let mut selected = Vec::new();
    for (key, label, _) in &stations {
        if v[format!("{key}_selected")] == true {
            selected.push((
                *label,
                required(cfg, v, &format!("{key}_workbook"), Need::File)?,
            ));
        }
    }
    if spot {
        let unique: HashSet<_> = selected
            .iter()
            .map(|(_, path)| path.to_string_lossy().to_lowercase())
            .collect();
        if unique.len() != selected.len() {
            return Err("已选场站不能选择同一个工作簿".into());
        }
    } else if selected.is_empty() {
        return Err("请至少选择一个工作簿".into());
    }
    for (label, path) in &selected {
        let stem = path.file_stem().unwrap_or_default().to_string_lossy();
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let conflicts: Vec<_> = stations
            .iter()
            .filter_map(|(_, other, aliases)| {
                let found = if spot {
                    aliases.iter().any(|alias| stem.contains(alias))
                } else {
                    stem.contains(other)
                };
                (other != label && found).then_some(*other)
            })
            .collect();
        if spot && !conflicts.is_empty() {
            return Err(format!(
                "「{label}」工作簿文件名包含其他场站标识（{}）：{name}",
                conflicts.join("、")
            ));
        }
        if !spot && (!extension(path, "xlsx") || !stem.contains(label) || !conflicts.is_empty()) {
            return Err(format!(
                "「{label}」请选择文件名仅标明该场站的 .xlsx 工作簿：{name}"
            ));
        }
    }
    if spot {
        date(&string(&v["start_date"]))?;
    } else if v["haifeng_selected"] == true && v["start_date"] == "" {
        return Err("海风覆盖更新必须填写开始日期".into());
    }
    date(&string(&v["end_date"]))?;
    if selected.is_empty() {
        return Err("请至少选择一个更新场站。".into());
    }
    Ok(())
}
fn predict(v: &mut Value) -> Result<(), String> {
    for k in ["training_months", "forecast_days"] {
        let days = k == "forecast_days";
        if days && v[k] == "" {
            v[k] = json!(1);
            continue;
        }
        let hint = "训练窗口填 0 自动选择，或填写至少 1 个月";
        let error = if days {
            "预测天数须为整数。"
        } else {
            hint
        };
        let s = string(&v[k]);
        let n = s
            .trim()
            .parse::<bigdecimal::BigDecimal>()
            .map_err(|_| error)?;
        if !n.is_integer() || !s.trim().parse::<f64>().is_ok_and(f64::is_finite) {
            return Err(error.into());
        }
        if days && (n < 1 || n > 15) {
            return Err("预测天数必须在 1 至 15 之间".into());
        }
        if n < 0 {
            return Err(hint.into());
        }
        use bigdecimal::ToPrimitive;
        v[k] = json!(n.to_u64().ok_or(error)?);
    }
    Ok(())
}

// Only request a business adapter when a workflow needs additional local inspection.
enum Plan {
    Native(String),
    Business,
}
fn plan(cfg: &Config, id: &str, a: &str, v: &mut Value) -> Result<Plan, String> {
    let mut prompt = String::new();
    if a == "login" && id != "wps-writer" {
        return Ok(if matches!(id, "summary-upload" | "private-batch-upload") {
            Plan::Business
        } else {
            Plan::Native(prompt)
        });
    }
    match id {
        "online-energy" => {
            date(&string(&v["start_date"]))?;
            date(&string(&v["end_date"]))?;
        }
        "power-adjust" => {
            date(&string(&v["start_date"]))?;
            date(&string(&v["end_date"]))?;
            if v["guihu_selected"] != true
                && v["tuolian_selected"] != true
                && v["haifeng_selected"] != true
            {
                return Err("请至少选择一个抓取场站".into());
            }
        }
        "wind-forecast" => {
            date(&string(&v["run_date"]))?;
        }
        "trade-analysis" | "section-analysis" => batch(cfg, id, v)?,
        "market-table" | "transaction-info" => {
            if id == "market-table" {
                date(&string(&v["start_date"]))?;
            }
            required(cfg, v, "workbook", Need::File)?;
            date(&string(&v["end_date"]))?;
        }
        "spot-price" | "power-benefit" => stations(cfg, v, id == "spot-price")?,
        "daily-pdf-parser" => {
            let source = required(cfg, v, "pdf_path", Need::File)?;
            if !extension(&source, "pdf") {
                return Err("请选择有效的 PDF 文件".into());
            }
            let output = if v["output_path"] == "" {
                pdf_output(&source)
            } else {
                required(cfg, v, "output_path", Need::Output)?
            };
            if output == source {
                return Err("输出不能覆盖输入".into());
            }
            let output = output.with_extension("xlsx");
            if v["mode"] == "upload" {
                if !output.is_file() {
                    return Err("仅上传需要已生成的报价容量 Excel".into());
                }
            } else if output.exists() {
                prompt = "输出 Excel 已存在，确认覆盖？".into()
            }
            v["output_path"] = json!(output);
        }
        "market-report" => {
            let day_path = required(cfg, v, "day_report", Need::File)?;
            for k in ["previous_report", "d2_report"] {
                required(cfg, v, k, Need::File)?;
            }
            if v["report_date"] == "" {
                let Some(day) = super::service_books::report_date(&day_path)? else {
                    return Ok(Plan::Business);
                };
                v["report_date"] = day;
            }
            let raw = string(&v["manual_market"]);
            if !raw.trim().is_empty() {
                let data: Value =
                    serde_json::from_str(&raw).map_err(|_| "市场补录数据格式无效。")?;
                super::market::execute(
                    &json!({"action":"normalize","data":data,"report_date":v["report_date"]}),
                )?;
            }
        }
        "report" => {
            date(&string(&v["report_date"]))?;
            if v["generate_word"] == true {
                for k in ["online_workbook", "day_ahead_workbook", "daily_workbook"] {
                    required(cfg, v, k, Need::File)?;
                }
                if v["template_report"] != "" {
                    required(cfg, v, "template_report", Need::File)?;
                }
            } else if v["fetch_data"] != true {
                return Err("请至少选择一个任务".into());
            }
        }
        "guangdong-price" => {
            date(&string(&v["run_date"]))?;
            let master = if v["master_workbook"] == "" {
                forecast(cfg)?.0
            } else {
                required(cfg, v, "master_workbook", Need::Output)?
            };
            if !extension(&master, "xlsx") {
                return Err("数据总表必须是 .xlsx 文件".into());
            }
            v["master_workbook"] = json!(master);
            if a == "predict" {
                predict(v)?;
                if v["prediction_output_dir"] != "" {
                    required(cfg, v, "prediction_output_dir", Need::Output)?;
                } else {
                    forecast(cfg)?;
                }
            }
        }
        "summary-upload" => {
            let source = required(cfg, v, "input_dir", Need::Dir)?;
            let output = if v["output_file"] == "" {
                source.join(format!(
                    "{}_汇总.xlsx",
                    source.file_name().unwrap_or_default().to_string_lossy()
                ))
            } else {
                resolve(cfg, &expand(&string(&v["output_file"])))
            };
            if !extension(&output, "xlsx") {
                return Err("汇总输出必须是 .xlsx 文件".into());
            }
            if v["mode"] == "both"
                && output.starts_with(&source)
                && output.parent() != Some(source.as_path())
            {
                return Err("汇总文件请保存在复盘目录根目录或目录之外".into());
            }
            v["output_file"] = json!(output);
            if a == "run" {
                if v["mode"] != "summary" {
                    if v["review_fingerprint"] == "" {
                        return Err("请先预览上传文件并核对目标。".into());
                    }
                    return Ok(Plan::Business);
                }
                prompt = "混放的日前、实时文件会先移入六个单元文件夹。确认继续归类？".into();
            }
        }
        "private-batch-upload" => {
            if v["files"].as_array().unwrap().is_empty() {
                return Err("请至少选择一个上传文件。".into());
            }
            return Ok(Plan::Business);
        }
        "group-upload" => {
            file_list(cfg, v)?;
            prompt = "确认上传当前选择的数据文件？".into();
        }
        "wps-writer" => {
            if v["config"] != "" {
                let data: Value =
                    serde_json::from_str(&string(&v["config"])).map_err(|_| "WPS 配置格式无效")?;
                if !data.is_object() {
                    return Err("WPS 配置必须是对象".into());
                }
            }
            if matches!(a, "preview" | "run") {
                let mut indexes = HashSet::new();
                for part in string(&v["selected_indexes"]).split(',') {
                    if !part
                        .trim()
                        .parse::<usize>()
                        .is_ok_and(|i| i > 0 && indexes.insert(i))
                    {
                        return Err("配置序号必须是不重复的正整数".into());
                    }
                }
                if v["operation"] != ""
                    && !serde_json::from_str::<Value>(&string(&v["operation"]))
                        .is_ok_and(|d| d.is_object())
                {
                    return Err("WPS 操作参数必须是对象".into());
                }
            }
            if a == "run" {
                if v["config"] != "" {
                    return Ok(Plan::Business);
                }
                prompt = "确认写入以下 WPS 目标？".into()
            }
        }
        _ => return Err("未知工具或操作".into()),
    }
    Ok(Plan::Native(prompt))
}

fn prepare(cfg: &Config, client: &mut Client, p: &Value, start: bool) -> Result<Value, String> {
    let id = p["tool_id"].as_str().unwrap_or("");
    let a = action(p);
    let template = templates()
        .iter()
        .find(|t| {
            t["id"] == id
                && t["actions"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|v| v["id"] == a)
        })
        .ok_or("未知工具或操作")?;
    let tool = form(
        cfg,
        template,
        &dialogs(cfg),
        chrono::Local::now().date_naive(),
    )?;
    let mut values = fields(&tool, p.get("values"))?;
    let result = match plan(cfg, id, a, &mut values)? {
        Plan::Native(prompt) => json!({"values":values,"confirmation":prompt}),
        Plan::Business => {
            let mut req = p.clone();
            req["values"] = values;
            client.python(
                cfg,
                if start {
                    "__prepare_start"
                } else {
                    "prepare_task"
                },
                &req,
            )?
        }
    };
    if !start {
        return Ok(result);
    }
    if !result["values"].is_object() || !result["confirmation"].is_string() {
        return Err("业务预检响应无效".into());
    }
    Ok(
        json!({"name":tool["name"],"cancellable":!protected(id,a,&result["values"]),"cooperative":cooperative(id,a),
        "values":result["values"],"confirmation":result["confirmation"]}),
    )
}
pub fn request(cfg: &Config, client: &mut Client, p: &Value, start: bool) -> Result<Value, String> {
    match prepare(cfg, client, p, start) {
        Err(e) if !start && p["field_feedback"] == true => {
            Ok(json!({"field_error":{"field":"","message":redact(&e)}}))
        }
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn power_adjust_accepts_only_selected_dates_in_range() {
        let tool = json!({"id":"power-adjust","fields":[
            {"key":"start_date","kind":"date","label":"开始日期","default":"2026-10-01"},
            {"key":"end_date","kind":"date","label":"结束日期","default":"2026-10-05"}
        ]});
        let raw = json!({"fetch_dates":["2026-10-05","2026-10-01","2026-10-05"]});
        assert_eq!(
            fields(&tool, Some(&raw)).unwrap()["fetch_dates"],
            json!(["2026-10-01", "2026-10-05"])
        );
        for invalid in [json!([]), json!(["2026-10-06"]), json!(["invalid"])] {
            assert!(fields(&tool, Some(&json!({"fetch_dates":invalid}))).is_err());
        }
        assert!(fields(&tool, None).unwrap().get("fetch_dates").is_none());
    }

    #[test]
    fn external_writes_never_become_cancellable() {
        for id in [
            "wps-writer",
            "private-batch-upload",
            "group-upload",
            "summary-upload",
            "daily-pdf-parser",
        ] {
            assert!(protected(id, "run", &json!({"mode":"both"})));
            assert!(!protected(id, "login", &json!({})));
            assert!(cooperative(id, "run"));
        }
        assert!(!protected(
            "daily-pdf-parser",
            "run",
            &json!({"mode":"parse"})
        ));
        assert!(!protected(
            "summary-upload",
            "run",
            &json!({"mode":"summary"})
        ));
        assert!(!protected(
            "summary-upload",
            "preview",
            &json!({"mode":"both"})
        ));
    }
}
