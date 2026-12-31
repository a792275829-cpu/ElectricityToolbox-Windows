//! Desktop diagnostic reports, including issue ordering and the legacy ok flag.
mod runtime;
use super::{
    service_config::{expand, resolve},
    Config,
};
use chrono::Local;
use serde_json::{json, Value};
use std::{fs, io::Write, path::Path};

const FILES: &str = "文件与权限";
const ENV: &str = "运行环境";
const SETUP: &str = "运行平台初始化脚本 scripts/setup_windows.ps1（在工具箱目录下用 PowerShell 执行）。";
const TOOLS: [(&str, &str); 18] = [
    ("上网电量", "modules/collectors/online_energy/export_online_energy.py"),
    ("风力预测截图", "modules/collectors/wind_forecast/wind_forecast_screenshot.py"),
    (
        "交易分析",
        "modules/analysis/trade_analysis/generate_electricity_report.py",
    ),
    ("500kV断面分析", "modules/analysis/section_analysis/run_500kv_analysis.py"),
    ("500kV拓扑名单", "modules/analysis/section_analysis/node_topology.md"),
    (
        "广东运行日报解析上传",
        "modules/reports/daily_pdf_parser/run_daily_pdf_parser.py",
    ),
    (
        "南方分公司电力市场日报",
        "modules/reports/market_report/run_market_report.py",
    ),
    (
        "电量汇总",
        "modules/upload/energy_summary/summarize_511_excel.py",
    ),
    (
        "报告工具",
        "modules/reports/daily_report/scripts/generate_red_marked_report.py",
    ),
    (
        "私有上传",
        "modules/upload/private_batch_upload/scripts/upload-private-data.mjs",
    ),
    ("集团上传", "modules/upload/group_upload/upload_daily_report.py"),
    ("市场表更新", "modules/collectors/market_table/update_market_table.py"),
    ("现货价格分析表更新", "modules/collectors/spot_price/update_spot_prices.py"),
    (
        "交易系统信息更新",
        "modules/collectors/transaction_info/update_transaction_info.py",
    ),
    (
        "功率调整收益统计表更新",
        "modules/collectors/power_benefit/update_power_benefit.py",
    ),
    ("WPS写入", "modules/upload/wps_writer/wps_operations.py"),
    ("广东数据抓取", "modules/analysis/guangdong_price/update_gdfire_data.py"),
    ("广东电价预测", "modules/analysis/guangdong_price/train_d1_forecast.py"),
];

#[derive(Default)]
struct Report {
    passed: usize,
    errors: Vec<Value>,
    warnings: Vec<Value>,
    lines: Vec<String>,
    // Missing browser/backend are warnings in the UI but fail diagnostics.ok.
    unavailable: bool,
}
fn display(p: &Path) -> String {
    p.to_string_lossy().replace('/', "\\")
}
fn writable(dir: &Path) -> bool {
    let Ok(mut file) = tempfile::Builder::new()
        .prefix(".toolbox-write-probe-")
        .tempfile_in(dir)
    else {
        return false;
    };
    file.write_all(b"probe").and_then(|_| file.flush()).is_ok() && file.close().is_ok()
}
impl Report {
    fn check(&mut self, category: &str, name: &str, detail: &str, hint: &str, warning: bool) {
        let icon = if hint.is_empty() {
            self.passed += 1;
            "✓"
        } else if warning {
            "!"
        } else {
            "✗"
        };
        self.lines
            .push(format!("{icon} [{category}] {name}：{detail}"));
        if !hint.is_empty() {
            self.lines.push(format!("  建议：{hint}"));
            let (issues, status) = if warning {
                (&mut self.warnings, "warning")
            } else {
                (&mut self.errors, "error")
            };
            issues.push(json!({"name":name,"detail":hint,"status":status}));
        }
    }
    fn pass(&mut self, category: &str, name: &str, detail: &str) {
        self.check(category, name, detail, "", false)
    }
    fn access(&mut self, category: &str, name: &str, p: &Path) {
        let path = display(p);
        if !p.exists() {
            self.check(
                category,
                name,
                &format!("找不到：{path}"),
                "确认工具箱目录完整；不要单独移动或删除脚本文件。",
                false,
            )
        } else if if p.is_dir() {
            fs::read_dir(p).is_err()
        } else {
            fs::File::open(p).is_err()
        } {
            self.check(
                category,
                name,
                &format!("没有读取权限：{path}"),
                "请授予工具箱读取该目录的权限（文件夹属性 → 安全 → 编辑，给当前用户读取权限）。",
                false,
            )
        } else {
            self.pass(category, name, &path)
        }
    }
    fn write_access(&mut self, name: &str, path: &Path, hint: &str) {
        let dir = if path.is_file() {
            path.parent().unwrap_or(path)
        } else {
            path
        };
        if writable(dir)
            && (!path.is_file() || path.metadata().is_ok_and(|m| !m.permissions().readonly()))
        {
            self.pass(FILES, name, &display(dir))
        } else {
            self.check(
                FILES,
                name,
                &format!("没有写入权限：{}", display(dir)),
                hint,
                false,
            )
        }
    }
    fn path(&mut self, p: &Path) {
        self.access(FILES, "文件存在且可读取", p);
        if p.exists() {
            self.write_access(
                "保存目录可写",
                p,
                "关闭可能占用文件的 WPS/Excel，并检查目录访问权限。",
            );
            if p.is_file()
                && p.file_name()
                    .is_some_and(|s| s.to_string_lossy().starts_with("~$"))
            {
                self.check(
                    FILES,
                    "临时锁文件",
                    "这是 Office/WPS 生成的临时文件，不应作为输入文件。",
                    "请选择不以 ~$ 开头的原始工作簿。",
                    true,
                )
            }
        }
    }
    fn environment(&mut self, cfg: &Config) {
        let python = runtime::interpreter(cfg);
        let version = runtime::python_version(&python);
        let supported = version
            .as_deref()
            .and_then(|s| {
                let mut parts = s.split('.');
                Some(
                    (
                        parts.next()?.parse::<u32>().ok()?,
                        parts.next()?.parse::<u32>().ok()?,
                    ) >= (3, 11),
                )
            })
            .unwrap_or(false);
        let detail = format!(
            "{} · {}",
            version.as_deref().unwrap_or("找不到 Python 或无法读取版本"),
            display(&python)
        );
        self.check(
            ENV,
            "Python",
            &detail,
            if supported {
                ""
            } else {
                "请运行 scripts/setup_windows.ps1 初始化环境，或重新安装工具箱。"
            },
            false,
        );
        let root = &cfg.workspace;
        self.access(FILES, "工具箱工作目录", root);
        if root.exists() {
            self.write_access(
                "工作目录写入权限",
                root,
                "检查目录权限，或将完整工具箱移动到当前用户可写的目录。",
            );
            match runtime::free_gib(root) {
                Some(free) => self.check(
                    ENV,
                    "可用磁盘空间",
                    &format!("{free:.1} GB"),
                    if free < 1.0 {
                        "建议至少保留 1 GB 空间用于浏览器缓存和报表输出。"
                    } else {
                        ""
                    },
                    true,
                ),
                None => self.check(
                    ENV,
                    "可用磁盘空间",
                    "无法读取磁盘空间",
                    "如生成文件失败，请检查磁盘剩余空间。",
                    true,
                ),
            }
        }
        for (name, rel) in TOOLS {
            self.access("工具文件", name, &root.join(rel))
        }
        let node = "Node.js（仅私有上传需要）";
        match runtime::node(cfg){
            Some(p)=>self.pass(ENV,node,&display(&p)),
            None=>self.check(ENV,node,"未找到；其他工具不受影响","私有数据上传不可用时，运行 scripts/setup_windows.ps1 自动准备便携 Node.js，或配置 TOOLBOX_NODE 环境变量。",true),
        }
        let dep = "私有上传依赖（node_modules）";
        let modules = root.join("modules/upload/private_batch_upload/node_modules");
        if modules.is_dir() {
            self.pass(ENV, dep, &display(&modules))
        } else {
            self.check(
                ENV,
                dep,
                "未安装；私有数据批量上传会直接失败",
                "在 modules/upload/private_batch_upload 目录执行 npm ci。",
                true,
            )
        }
        match runtime::backend(cfg) {
            Some(path) => self.pass(ENV, "Rust 业务后端", &display(&path)),
            None => {
                self.unavailable = true;
                self.check(ENV,"Rust 业务后端","未安装；WPS 文档配置、市场日报「填写日前及实时市场」不可用，其余工具自动回退 Python 实现",&format!("构建原生后端：{SETUP}"),true)
            }
        }
        self.browser(cfg)
    }
    fn browser(&mut self, cfg: &Config) {
        let name = "浏览器自动化";
        let portable = std::env::var("TOOLBOX_PORTABLE").as_deref() == Ok("1");
        let cache = runtime::browser_cache(cfg);
        let bundled = cache.as_deref().and_then(runtime::bundled);
        let system = runtime::system();
        if let (Some(b), Some(s)) = (&bundled, &system) {
            self.pass(
                ENV,
                name,
                &format!("后台引擎：{}；登录窗口：{}", display(b), display(s)),
            )
        } else if let Some(b) = &bundled {
            self.check(
                ENV,
                name,
                &format!(
                    "后台引擎已就绪：{}；但未找到 Microsoft Edge 或 Google Chrome，无法打开可见登录窗口",
                    display(b)
                ),
                "安装 Microsoft Edge 或 Google Chrome 以使用 WPS/清能可见登录窗口。",
                true,
            )
        } else {
            self.unavailable = true;
            let dir = cache
                .as_deref()
                .map(display)
                .unwrap_or_else(|| "None".into());
            if portable {
                self.check(
                    ENV,
                    name,
                    &format!(
                        "便携版内置无头浏览器缺失（查找目录：{dir}）；后台抓取、WPS 读写和市场日报 PDF 不可用"
                    ),
                    "重新安装工具箱（安装包自带无头浏览器），或运行初始化脚本补齐运行时。",
                    true,
                )
            } else {
                self.check(
                    ENV,
                    name,
                    &format!(
                        "未找到内置无头浏览器（查找目录：{dir}）；后台抓取、WPS 读写和市场日报 PDF 不可用"
                    ),
                    SETUP,
                    true,
                )
            }
        }
    }
    fn result(mut self, legacy: bool) -> Value {
        let now = Local::now();
        let (errors, warnings) = (self.errors.len(), self.warnings.len());
        let summary = format!(
            "诊断时间：{}\n结果：{} 项正常，{warnings} 项提醒，{errors} 项异常\n\n{}",
            now.format("%Y-%m-%d %H:%M:%S"),
            self.passed,
            self.lines.join("\n")
        );
        if legacy {
            return json!({"ok":errors==0 && !self.unavailable,"summary":summary});
        }
        self.errors.append(&mut self.warnings);
        json!({"summary":summary,"errors":errors,"warnings":warnings,"time":now.format("%H:%M").to_string(),"issues":self.errors})
    }
}
pub fn run(cfg: &Config, method: &str, p: &Value) -> Result<Value, String> {
    let mut report = Report::default();
    let legacy = method == "diagnostics";
    if let Some(raw) = p["path"].as_str().filter(|s| !legacy && !s.is_empty()) {
        report.path(&resolve(cfg, &expand(raw)));
    } else {
        report.environment(cfg)
    }
    Ok(report.result(legacy))
}
