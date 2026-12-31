//! Data-root preferences. Never copy credentials into RPC results.
use super::{new_id, Config};
use chrono::Local;
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
};

pub fn home() -> PathBuf {
    std::env::var_os("USERPROFILE")
        .map(PathBuf::from)
        .or_else(std::env::home_dir)
        .unwrap_or_default()
}
pub fn expand(s: &str) -> PathBuf {
    let p = Path::new(s);
    p.strip_prefix("~")
        .map(|v| home().join(v))
        .unwrap_or_else(|_| p.to_owned())
}
pub fn resolve(cfg: &Config, path: &Path) -> PathBuf {
    let full = cfg.workspace.join(path);
    absolute(&full)
}
pub fn absolute(path: &Path) -> PathBuf {
    let full = std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    // Resolve existing ancestors as well as paths that will be created later.
    for parent in full.ancestors() {
        if let Ok(real) = fs::canonicalize(parent) {
            let raw = real.to_string_lossy();
            let plain = if let Some(net) = raw.strip_prefix(r"\\?\UNC\") {
                format!(r"\\{net}")
            } else {
                raw.trim_start_matches(r"\\?\").to_owned()
            };
            let mut result = PathBuf::from(plain);
            for c in full.strip_prefix(parent).unwrap().components() {
                match c {
                    std::path::Component::ParentDir => {
                        result.pop();
                    }
                    std::path::Component::Normal(v) => result.push(v),
                    _ => {}
                }
            }
            return result;
        }
    }
    full
}
pub fn read(path: &Path) -> Result<Value, String> {
    if !path.is_file() {
        return Ok(json!({}));
    }
    let data: Value = fs::read(path)
        .ok()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .ok_or_else(|| format!("无法读取配置，请检查文件：{}", path.display()))?;
    if !data.is_object() {
        return Err(format!("配置应为 JSON 对象：{}", path.display()));
    }
    Ok(data)
}
pub fn save(path: &Path, data: &Value) -> Result<Value, String> {
    let parent = path.parent().ok_or("无效配置目录")?;
    fs::create_dir_all(parent).map_err(|_| "无法创建配置目录")?;
    let temp = parent.join(format!(".config-{}.tmp", new_id()));
    let mut file = fs::File::create_new(&temp).map_err(|_| "无法创建临时配置文件")?;
    let written = (|| -> std::io::Result<()> {
        file.write_all(&serde_json::to_vec_pretty(data)?)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp, path)
    })();
    if written.is_err() {
        let _ = fs::remove_file(temp);
        return Err("保存配置失败，请检查磁盘和文件权限。".into());
    }
    Ok(json!(true))
}
pub fn settings(cfg: &Config, name: &str) -> PathBuf {
    cfg.data_root().join("core").join(name)
}
pub fn dialogs(cfg: &Config) -> Value {
    read(&settings(cfg, "file_dialog_settings.json")).unwrap_or_else(|_| json!({}))
}
pub fn last_files(s: &Value, key: &str) -> Vec<PathBuf> {
    s["last_files"][key]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|v| {
            v.as_str()
                .filter(|s| !s.trim().is_empty())
                .map(PathBuf::from)
        })
        .collect()
}
fn saved(v: &Value) -> Option<PathBuf> {
    v.as_str()
        .filter(|s| !s.trim().is_empty())
        .map(expand)
        .filter(|p| p.is_dir())
}
pub fn dialog(cfg: &Config, method: &str, p: &Value) -> Result<Value, String> {
    let key = p["key"].as_str().ok_or("缺少文件选择标识")?;
    let mut s = dialogs(cfg);
    if method == "ui.dialog.directory" {
        let current = p["current"]
            .as_str()
            .filter(|v| !v.trim().is_empty())
            .map(expand);
        let path = saved(&s["last_directories"][key])
            .or_else(|| {
                current.and_then(|v| {
                    if v.is_dir() {
                        Some(v)
                    } else {
                        v.parent().filter(|p| p.is_dir()).map(Path::to_owned)
                    }
                })
            })
            .or_else(|| saved(&s["common_directory"]))
            .or_else(|| Some(home().join("Downloads")).filter(|d| d.is_dir()))
            .unwrap_or_else(home);
        return Ok(json!(path));
    }
    for name in ["last_files", "last_directories"] {
        if !s[name].is_object() {
            s[name] = json!({})
        }
    }
    let path = p["path"].as_str().filter(|v| !v.is_empty()).map(expand);
    let directory = if p["directory"] == true {
        path
    } else if p["directory_only"] == true || key.starts_with("private-batch-upload.") {
        path.and_then(|v| v.parent().map(Path::to_owned))
    } else {
        let files: Vec<_> = if let Some(paths) = p.get("paths") {
            paths
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|v| v.as_str().filter(|v| !v.is_empty()).map(expand))
                .collect()
        } else {
            if key == "daily-pdf-parser.pdf_path" {
                s["last_files"]["daily-pdf-parser.output_path"] = json!([])
            }
            path.into_iter().collect()
        };
        s["last_files"][key] = json!(files);
        files.first().and_then(|v| v.parent().map(Path::to_owned))
    };
    if let Some(dir) = directory.filter(|d| d.is_dir()) {
        s["last_directories"][key] = json!(dir);
        s["common_directory"] = json!(dir);
    }
    // File selections remain usable even on a read-only preferences volume.
    let _ = save(&settings(cfg, "file_dialog_settings.json"), &s);
    Ok(json!(true))
}
pub fn forecast(cfg: &Config) -> Result<(PathBuf, PathBuf), String> {
    let dir = cfg
        .data_root()
        .join("modules")
        .join("analysis")
        .join("guangdong_price");
    let data = read(&dir.join("config.json"))?;
    let path = |k: &str, default: &str| {
        resolve(
            cfg,
            &dir.join(expand(
                data[k]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or(default),
            )),
        )
    };
    Ok((
        path("masterWorkbook", r"输出\广东电价数据总表.xlsx"),
        path("predictionOutputDir", r"输出\D+1预测"),
    ))
}
pub fn directory(cfg: &Config, tool: &str) -> Result<PathBuf, String> {
    let data = cfg.data_root();
    let wind = tool == "wind-forecast";
    let module = match tool {
        "online-energy" => ["modules", "collectors", "online_energy"],
        "wind-forecast" => ["modules", "collectors", "wind_forecast"],
        "report" => {
            return Ok(data
                .join("modules")
                .join("reports")
                .join("daily_report")
                .join("输出"))
        }
        "market-report" => {
            return Ok(data
                .join("modules")
                .join("reports")
                .join("market_report")
                .join("输出"))
        }
        "power-adjust" => {
            return Ok(data
                .join("modules")
                .join("analysis")
                .join("power_adjust"))
        }
        _ => return Err("该工具没有独立输出目录".into()),
    };
    let module_dir = data.join(module[0]).join(module[1]).join(module[2]);
    let conf = read(&module_dir.join("config.json"))?;
    if let Some(s) = conf["outputDir"].as_str().filter(|s| !s.is_empty()) {
        let path = expand(s);
        if wind {
            return Ok(module_dir.join(path));
        }
        if data != cfg.workspace {
            if let Ok(relative) = resolve(cfg, &path).strip_prefix(&cfg.workspace) {
                return Ok(data.join(relative));
            }
        }
        return Ok(path);
    }
    Ok(home()
        .join("Downloads")
        .join(if wind { "风力预测截图" } else { "上网电量" }))
}
pub fn output(cfg: &Config, p: &Value) -> Result<Value, String> {
    let tool = p["tool_id"].as_str().unwrap_or("");
    let v = &p["values"];
    let text = |key: &str| v[key].as_str().unwrap_or("").trim();
    let keys = ["guihu", "tuolian", "haifeng"];
    let (file, s) = match tool {
        "guangdong-price" => (false, text("prediction_output_dir")),
        "summary-upload" => (false, text("input_dir")),
        "trade-analysis" => (false, text("output_dir")),
        "section-analysis" => (false, text("output_root")),
        "transaction-info" | "market-table" => (true, text("workbook")),
        "daily-pdf-parser" => (
            true,
            if text("output_path").is_empty() {
                text("pdf_path")
            } else {
                text("output_path")
            },
        ),
        "power-benefit" | "spot-price" => {
            let selected = |k: &&str| v[format!("{k}_selected")] == true;
            let any = keys.iter().any(selected);
            (
                true,
                keys.iter()
                    .filter(|k| !any || selected(k))
                    .map(|k| text(&format!("{k}_workbook")))
                    .find(|s| !s.is_empty())
                    .unwrap_or(""),
            )
        }
        _ => return Ok(json!(resolve(cfg, &directory(cfg, tool)?))),
    };
    if s.is_empty() {
        return Err(if file {
            "请先选择工作簿或输出位置"
        } else {
            "请先选择输出目录"
        }
        .into());
    }
    let path = resolve(cfg, &expand(s));
    Ok(json!(if file {
        path.parent().unwrap_or(&path)
    } else {
        &path
    }))
}
pub fn business(cfg: &Config, p: &Value) -> Result<Value, String> {
    let s = p["path"].as_str().unwrap_or("").trim();
    if s.is_empty() {
        return Err("路径不能为空".into());
    }
    let path = resolve(
        cfg,
        &cfg.workspace
            .join("modules")
            .join("analysis")
            .join("guangdong_price")
            .join(expand(s)),
    );
    Ok(json!(if p["workbook"] == true {
        path.parent().unwrap_or(&path)
    } else {
        &path
    }))
}
pub fn export_log(cfg: &Config, p: &Value) -> Result<Value, String> {
    let tool = p["tool_id"]
        .as_str()
        .filter(|id| {
            super::service_catalog::templates()
                .iter()
                .any(|t| t["id"] == *id)
        })
        .ok_or("未知工具")?;
    let body = super::redact(p["text"].as_str().ok_or("缺少日志内容")?);
    let dir = settings(cfg, "logs").join(tool);
    fs::create_dir_all(&dir).map_err(|_| "无法创建日志目录")?;
    let stamp = Local::now().format("%Y%m%d-%H%M%S").to_string();
    for n in 0..10000 {
        let path = dir.join(if n == 0 {
            format!("{stamp}.log")
        } else {
            format!("{stamp}-{n}.log")
        });
        match fs::File::create_new(&path) {
            Ok(mut f) => {
                if f.write_all(body.as_bytes())
                    .and_then(|_| f.sync_all())
                    .is_err()
                {
                    drop(f);
                    let _ = fs::remove_file(&path);
                    return Err("写入日志失败".into());
                }
                return Ok(json!(path));
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(_) => return Err("保存日志失败，请检查目录权限。".into()),
        }
    }
    Err("同名日志过多，请稍后重试。".into())
}

pub fn new_log(cfg: &Config) -> Result<Value, String> {
    use sha2::{Digest, Sha256};
    let dir = cfg.data_root().join("logs").join("runs");
    fs::create_dir_all(&dir).map_err(|_| "无法创建日志目录")?;
    // Keep the Python run-log basename contract: YYYYMMDD_HHMMSS_XXXXXXXX.log.
    let suffix = format!("{:x}", Sha256::digest(new_id().as_bytes()));
    let current = dir.join(format!(
        "{}_{}.log",
        Local::now().format("%Y%m%d_%H%M%S"),
        &suffix[..8]
    ));
    fs::File::create_new(&current).map_err(|_| "无法创建任务日志")?;
    Ok(json!(current))
}
