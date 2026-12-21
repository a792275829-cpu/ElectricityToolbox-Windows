//! Workspace and data path resolution for the Windows GPUI client.
use std::env;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct InstalledPaths {
    pub root: PathBuf,
    pub runtime: PathBuf,
    pub isolated: bool,
}

#[derive(Debug, Clone)]
pub struct ToolPaths {
    pub code_root: PathBuf,
    pub data_root: PathBuf,
    pub app_home: PathBuf,
    pub python: PathBuf,
    pub installed: Option<InstalledPaths>,
}

impl ToolPaths {
    pub fn source(root: PathBuf) -> Result<Self, String> {
        if !root.is_absolute()
            || !root.join(".python-version").is_file()
            || !root.join("desktop/python/service_bridge.py").is_file()
            || !root.join("电力工具箱/toolbox/service.py").is_file()
        {
            return Err("源码工作区无效，请通过 start_gpui_test.ps1 启动。".into());
        }
        let python = env::var_os("TOOLBOX_PYTHON")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| root.join(".venv/Scripts/python.exe"));
        if !python.is_absolute() || !python.is_file() {
            return Err(format!(
                "源码 Python 不可用：{}。请运行 setup_windows.ps1。",
                python.display()
            ));
        }
        let app_home = root.join(".toolbox/gpui-test");
        let data_root = env::var_os("TOOLBOX_DATA_ROOT")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| app_home.join("data"));
        if !data_root.is_absolute() {
            return Err("源码测试数据目录必须使用绝对路径。".into());
        }
        Ok(Self {
            code_root: root,
            data_root,
            app_home,
            python,
            installed: None,
        })
    }

    pub fn installed(
        root: PathBuf,
        isolated: bool,
        isolated_home: Option<PathBuf>,
    ) -> Result<Self, String> {
        let payload = root.join("payload");
        let runtime = payload.join("runtime");
        let python = runtime.join("python/python.exe");
        for required in ["app", "runtime", "defaults", "bootstrap", "runtime/ms-playwright"] {
            if !payload.join(required).is_dir() {
                return Err(format!("安装载荷缺少 {required}，请重新运行完整安装包。"));
            }
        }
        for required in [
            "desktop/python/service_bridge.py",
            "电力工具箱/toolbox/service.py",
        ] {
            if !payload.join("app").join(required).is_file() {
                return Err(format!("安装载荷缺少 app/{required}，请重新运行完整安装包。"));
            }
        }
        for required in [
            "manifest.json",
            "bootstrap/prepare_workspace.py",
            "bootstrap/workspace_layout.py",
            "runtime/python/python.exe",
            "runtime/node/node.exe",
        ] {
            if !payload.join(required).is_file() {
                return Err(format!("安装载荷缺少 {required}，请重新运行完整安装包。"));
            }
        }
        let manifest = std::fs::read(payload.join("manifest.json"))
            .map_err(|e| format!("无法读取安装载荷清单：{e}"))?;
        let manifest: serde_json::Value = serde_json::from_slice(&manifest)
            .map_err(|e| format!("安装载荷清单无法解析：{e}"))?;
        if manifest["layout"].as_u64() != Some(2)
            || manifest["version"].as_str() != Some(env!("CARGO_PKG_VERSION"))
            || manifest["target"].as_str() != Some("x86_64-pc-windows-msvc")
        {
            return Err("安装载荷的布局、版本或平台与主程序不匹配，请重新运行完整安装包。".into());
        }
        let app_home = if isolated {
            isolated_home.unwrap_or_else(|| root.join("gpui-test-home"))
        } else {
            PathBuf::from(
                env::var_os("APPDATA")
                    .filter(|v| !v.is_empty())
                    .ok_or("无法定位 Windows 用户应用数据目录。")?,
            )
            .join("com.electricity.toolbox")
        };
        if !app_home.is_absolute() {
            return Err("应用数据目录必须使用绝对路径。".into());
        }
        let code_root = app_home.join("app");
        Ok(Self {
            code_root,
            data_root: app_home.join("data"),
            app_home,
            python,
            installed: Some(InstalledPaths {
                root,
                runtime,
                isolated,
            }),
        })
    }

    pub fn app_version(&self) -> String {
        if let Ok(raw) = std::fs::read(self.code_root.join("desktop/package.json")) {
            if let Ok(value) = serde_json::from_slice::<serde_json::Value>(&raw) {
                if let Some(version) = value["version"].as_str().filter(|s| !s.trim().is_empty()) {
                    return version.trim().trim_start_matches('v').to_owned();
                }
            }
        }
        env!("CARGO_PKG_VERSION").to_owned()
    }

    pub fn window_title(&self) -> &'static str {
        match &self.installed {
            Some(install) if install.isolated => "电力工作工具箱（安装测试）",
            Some(_) => "电力工作工具箱",
            None => "电力工作工具箱（GPUI 源码测试）",
        }
    }

    pub fn mutex_name(&self) -> &'static str {
        match &self.installed {
            Some(install) if install.isolated => r"Local\ElectricityToolboxGpuiInstallTest",
            Some(_) => r"Local\ElectricityToolboxGpuiSingleInstance",
            None => r"Local\ElectricityToolboxGpuiSourceTest",
        }
    }

    pub fn prepare(&self) -> Result<(), String> {
        let Some(install) = &self.installed else {
            return std::fs::create_dir_all(&self.data_root)
                .map_err(|e| format!("无法初始化源码测试数据目录：{e}"));
        };
        let payload = install.root.join("payload");
        let mut setup = std::process::Command::new(&self.python);
        crate::platform::hide_console(&mut setup);
        let output = setup
            .current_dir(&payload)
            .args(["-I", "-B", "-X", "utf8"])
            .arg(payload.join("bootstrap/prepare_workspace.py"))
            .arg(&payload)
            .arg(&self.app_home)
            .arg("--managed")
            .output()
            .map_err(|e| format!("无法启动工作区初始化：{e}"))?;
        if !output.status.success() {
            let stderr = crate::redaction::redact(&String::from_utf8_lossy(&output.stderr));
            return Err(format!("工作区初始化失败（{}）：{stderr}", output.status));
        }
        Ok(())
    }
}

#[allow(dead_code)]
pub fn user_home() -> PathBuf {
    env::var_os("USERPROFILE")
        .or_else(|| env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

#[allow(dead_code)]
pub fn downloads_dir() -> PathBuf {
    let d = user_home().join("Downloads");
    if d.is_dir() {
        d
    } else {
        user_home()
    }
}

#[allow(dead_code)]
pub fn ensure_parent(path: &Path) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    Ok(())
}
