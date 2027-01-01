//! Windows platform integration: single-instance mutex, shell open, update signal, file dialogs.
use std::path::{Path, PathBuf};
use std::process::Command;

#[cfg(windows)]
use std::ffi::OsStr;
#[cfg(windows)]
use std::os::windows::ffi::OsStrExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

pub fn hide_console(command: &mut Command) {
    #[cfg(windows)]
    {
        command.creation_flags(CREATE_NO_WINDOW);
    }
    #[cfg(not(windows))]
    {
        let _ = command;
    }
}

#[cfg(windows)]
fn to_wide(s: &OsStr) -> Vec<u16> {
    s.encode_wide().chain(std::iter::once(0)).collect()
}

const STARTUP_LOG_MAX_BYTES: u64 = 512 * 1024;
const READY_EVENT_PREFIX: &str = r"Local\ElectricityToolbox.UpdateReady.";

fn fallback_app_home() -> Option<PathBuf> {
    std::env::var_os("TOOLBOX_APP_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os("APPDATA")
                .filter(|v| !v.is_empty())
                .map(|root| PathBuf::from(root).join("com.electricity.toolbox"))
        })
}

fn update_ready_token() -> Option<String> {
    let raw = std::env::var_os("TOOLBOX_UPDATE_READY_EVENT")?;
    let name = raw.to_str()?;
    let token = name.strip_prefix(READY_EVENT_PREFIX)?;
    (!token.is_empty()).then(|| token.to_owned())
}

pub fn is_update_relaunch() -> bool {
    update_ready_token().is_some()
}

fn append_startup_log(app_home: Option<&Path>, level: &str, stage: &str, message: &str) -> Option<(PathBuf, String)> {
    let home = app_home.map(Path::to_path_buf).or_else(fallback_app_home)?;
    let clean = crate::redaction::redact(message).replace(['\r', '\n'], " ");
    let _ = (|| -> std::io::Result<()> {
        use std::io::Write;
        let dir = home.join("logs");
        std::fs::create_dir_all(&dir)?;
        let log_path = dir.join("desktop-startup.log");
        if std::fs::metadata(&log_path)
            .map(|m| m.len() >= STARTUP_LOG_MAX_BYTES)
            .unwrap_or(false)
        {
            let rotated = dir.join("desktop-startup.log.1");
            let _ = std::fs::remove_file(&rotated);
            let _ = std::fs::rename(&log_path, &rotated);
        }
        let mut file = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)?;
        let now = jiff::ZonedDateTime::now().strftime("%Y-%m-%d %H:%M:%S%.3f");
        writeln!(file, "[{now}] [{level}] [{stage}] {clean}")?;
        Ok(())
    })();
    Some((home, clean))
}

pub fn record_startup_info(app_home: Option<&Path>, stage: &str, message: &str) {
    let _ = append_startup_log(app_home, "INFO", stage, message);
}

pub fn record_startup_error(app_home: Option<&Path>, stage: &str, error: &str) {
    let Some((home, clean)) = append_startup_log(app_home, "ERROR", stage, error) else {
        return;
    };

    if let Some(token) = update_ready_token() {
        let _ = (|| -> std::io::Result<()> {
            use std::io::Write;
            let dir = home.join("state");
            std::fs::create_dir_all(&dir)?;
            let target = dir.join("startup-error.json");
            let tmp = dir.join("startup-error.tmp");
            let summary: String = clean.chars().take(600).collect();
            let payload = serde_json::json!({
                "token": token,
                "stage": stage,
                "error": summary,
            });
            let mut file = std::fs::File::create(&tmp)?;
            file.write_all(serde_json::to_string(&payload).unwrap_or_default().as_bytes())?;
            file.sync_all()?;
            drop(file);
            let _ = std::fs::remove_file(&target);
            std::fs::rename(&tmp, &target)?;
            Ok(())
        })();
    }
}

pub fn clear_startup_error(app_home: &Path) {
    let _ = std::fs::remove_file(app_home.join("state/startup-error.json"));
}

pub fn show_startup_error(error: &str) {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR};
        let message = to_wide(OsStr::new(error));
        let title = to_wide(OsStr::new("电力工具箱启动失败"));
        unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                message.as_ptr(),
                title.as_ptr(),
                MB_ICONERROR,
            );
        }
    }
    #[cfg(not(windows))]
    {
        eprintln!("{error}");
    }
}

pub fn is_window_visible(window: &gpui_kit::Window) -> bool {
    #[cfg(windows)]
    {
        use raw_window_handle::{HasWindowHandle, RawWindowHandle};
        use windows_sys::Win32::UI::WindowsAndMessaging::{IsIconic, IsWindowVisible};
        let Ok(handle) = HasWindowHandle::window_handle(window) else {
            return false;
        };
        let RawWindowHandle::Win32(handle) = handle.as_raw() else {
            return false;
        };
        let hwnd = handle.hwnd.get() as _;
        unsafe { IsWindowVisible(hwnd) != 0 && IsIconic(hwnd) == 0 }
    }
    #[cfg(not(windows))]
    {
        let _ = window;
        true
    }
}

pub fn signal_update_ready(name: &std::ffi::OsStr) {
    #[cfg(windows)]
    {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::Threading::{OpenEventW, SetEvent, EVENT_MODIFY_STATE};
        let name = to_wide(name);
        unsafe {
            let event = OpenEventW(EVENT_MODIFY_STATE, 0, name.as_ptr());
            if !event.is_null() {
                SetEvent(event);
                CloseHandle(event);
            }
        }
    }
    #[cfg(not(windows))]
    {
        let _ = name;
    }
}

/// Named single-instance mutex guard.
pub struct SingleInstanceGuard {
    #[cfg(windows)]
    handle: windows_sys::Win32::Foundation::HANDLE,
}

impl SingleInstanceGuard {
    pub fn acquire(name: &str) -> Result<Self, bool> {
        #[cfg(windows)]
        {
            use windows_sys::Win32::Foundation::{GetLastError, ERROR_ALREADY_EXISTS};
            use windows_sys::Win32::System::Threading::CreateMutexW;

            let wide = to_wide(OsStr::new(name));
            let handle = unsafe { CreateMutexW(std::ptr::null(), 1, wide.as_ptr()) };
            if handle.is_null() {
                return Err(false);
            }
            if unsafe { GetLastError() } == ERROR_ALREADY_EXISTS {
                unsafe {
                    windows_sys::Win32::Foundation::CloseHandle(handle);
                }
                return Err(true);
            }
            Ok(Self { handle })
        }
        #[cfg(not(windows))]
        {
            let _ = name;
            Ok(Self {})
        }
    }

    pub fn activate_existing_window(title: &str) {
        #[cfg(windows)]
        {
            use windows_sys::Win32::UI::WindowsAndMessaging::{
                FindWindowW, IsIconic, SetForegroundWindow, ShowWindow, SW_RESTORE, SW_SHOW,
            };
            let wide = to_wide(OsStr::new(title));
            unsafe {
                let hwnd = FindWindowW(std::ptr::null(), wide.as_ptr());
                if !hwnd.is_null() {
                    if IsIconic(hwnd) != 0 {
                        ShowWindow(hwnd, SW_RESTORE);
                    } else {
                        ShowWindow(hwnd, SW_SHOW);
                    }
                    SetForegroundWindow(hwnd);
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = title;
        }
    }
}

impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        #[cfg(windows)]
        unsafe {
            if !self.handle.is_null() {
                windows_sys::Win32::Foundation::CloseHandle(self.handle);
            }
        }
    }
}

const RELEASE_URL_PREFIXES: [&str; 2] = [
    "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases",
    "https://github.com/a792275829-cpu/electricity_toolbox-Windows/releases",
];

const BLOCKED_LOCAL_EXTENSIONS: [&str; 21] = [
    "exe", "bat", "cmd", "com", "msi", "ps1", "vbs", "vbe", "js", "jse", "scr", "hta", "lnk",
    "url", "pif", "wsf", "wsh", "reg", "msc", "cpl", "chm",
];

pub fn validate_release_url(url: &str) -> Result<(), String> {
    let trimmed = url.trim();
    if trimmed.is_empty()
        || trimmed.contains('\0')
        || trimmed.chars().any(|c| c.is_control() || c.is_whitespace())
        || trimmed.contains('\\')
        || trimmed.contains('?')
        || trimmed.contains('#')
    {
        return Err("发布页面地址无效".into());
    }
    let Some(rest) = RELEASE_URL_PREFIXES
        .iter()
        .find_map(|prefix| trimmed.strip_prefix(prefix))
    else {
        return Err("发布页面地址无效".into());
    };
    if !rest.is_empty() && !rest.starts_with('/') {
        return Err("发布页面地址无效".into());
    }
    let lower = rest.to_ascii_lowercase();
    if lower.contains("%2e") || lower.contains("%2f") || lower.contains("%5c") {
        return Err("发布页面地址无效".into());
    }
    if rest
        .split('/')
        .any(|segment| segment == "." || segment == "..")
    {
        return Err("发布页面地址无效".into());
    }
    Ok(())
}

pub fn validate_open_target(target: &str) -> Result<(), String> {
    let trimmed = target.trim();
    if trimmed.is_empty() || trimmed.contains('\0') || trimmed.chars().any(|c| c.is_control()) {
        return Err("打开目标无效".into());
    }
    let is_http = trimmed
        .get(..8)
        .is_some_and(|p| p.eq_ignore_ascii_case("https://"))
        || trimmed
            .get(..7)
            .is_some_and(|p| p.eq_ignore_ascii_case("http://"));
    if is_http {
        if trimmed.chars().any(|c| c.is_whitespace()) {
            return Err("打开链接格式无效".into());
        }
        return Ok(());
    }
    if trimmed.starts_with(r"\\") || trimmed.starts_with("//") {
        return Err("出于安全限制，不允许直接打开网络共享路径".into());
    }
    // Reject arbitrary URI schemes (e.g. file://, ms-msdt:, javascript:)
    if let Some(colon) = trimmed.find(':') {
        let is_windows_drive = colon == 1 && trimmed.as_bytes()[0].is_ascii_alphabetic();
        if !is_windows_drive {
            return Err("不支持打开该类型的链接协议".into());
        }
    }
    let stripped_path = trimmed.trim_end_matches(['.', ' ']);
    if let Some(ext) = Path::new(stripped_path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
    {
        if BLOCKED_LOCAL_EXTENSIONS.contains(&ext.as_str()) {
            return Err("出于安全限制，不允许直接执行程序或脚本文件".into());
        }
    }
    Ok(())
}

pub fn open_release_url(url: &str) -> Result<(), String> {
    validate_release_url(url)?;
    open_path_or_url(url)
}

/// Schedule a local file, directory, or URL to open with the system default handler.
pub fn open_path_or_url(target: &str) -> Result<(), String> {
    validate_open_target(target)?;
    #[cfg(windows)]
    {
        let target = to_wide(OsStr::new(target.trim()));
        std::thread::Builder::new()
            .name("toolbox-open-target".into())
            .spawn(move || open_shell_target(&target))
            .map_err(|error| format!("无法启动打开操作：{error}"))?;
    }
    Ok(())
}

#[cfg(windows)]
fn open_shell_target(target: &[u16]) {
    use windows_sys::Win32::System::Com::{
        CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED, COINIT_DISABLE_OLE1DDE,
    };
    use windows_sys::Win32::UI::Shell::{
        ShellExecuteExW, SEE_MASK_FLAG_NO_UI, SEE_MASK_NOASYNC, SHELLEXECUTEINFOW,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{MessageBoxW, MB_ICONERROR, SW_SHOWNORMAL};

    let verb = to_wide(OsStr::new("open"));
    let mut request = SHELLEXECUTEINFOW {
        cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOASYNC | SEE_MASK_FLAG_NO_UI,
        lpVerb: verb.as_ptr(),
        lpFile: target.as_ptr(),
        nShow: SW_SHOWNORMAL,
        ..Default::default()
    };
    let flags = (COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE) as u32;
    let opened = unsafe {
        if CoInitializeEx(std::ptr::null(), flags) < 0 {
            false
        } else {
            let opened = ShellExecuteExW(&mut request) != 0;
            CoUninitialize();
            opened
        }
    };
    if !opened {
        let title = to_wide(OsStr::new("电力工具箱"));
        let message = to_wide(OsStr::new("无法打开目标。请检查文件位置和 Windows 默认应用。"));
        unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                message.as_ptr(),
                title.as_ptr(),
                MB_ICONERROR,
            );
        }
    }
}

fn file_dialog(
    window: &gpui_kit::Window,
    title: &str,
    initial_dir: Option<&Path>,
    extensions: &[&str],
) -> rfd::AsyncFileDialog {
    let mut dialog = rfd::AsyncFileDialog::new()
        .set_parent(window)
        .set_title(title);
    if let Some(dir) = initial_dir.filter(|dir| dir.is_dir()) {
        dialog = dialog.set_directory(dir);
    }
    if !extensions.is_empty() {
        dialog = dialog.add_filter("支持的文件", extensions);
    }
    dialog
}

pub fn pick_file(
    window: &gpui_kit::Window,
    title: &str,
    initial_dir: Option<&Path>,
    extensions: &[&str],
) -> impl std::future::Future<Output = Option<PathBuf>> {
    let dialog = file_dialog(window, title, initial_dir, extensions);
    async move { dialog.pick_file().await.map(|file| file.path().to_owned()) }
}

pub fn pick_files(
    window: &gpui_kit::Window,
    title: &str,
    initial_dir: Option<&Path>,
    extensions: &[&str],
) -> impl std::future::Future<Output = Option<Vec<PathBuf>>> {
    let dialog = file_dialog(window, title, initial_dir, extensions);
    async move {
        dialog.pick_files().await.map(|files| {
            files
                .into_iter()
                .map(|file| file.path().to_owned())
                .collect()
        })
    }
}

pub fn save_file(
    window: &gpui_kit::Window,
    title: &str,
    initial_dir: Option<&Path>,
    file_name: Option<&str>,
    extensions: &[&str],
) -> impl std::future::Future<Output = Option<PathBuf>> {
    let mut dialog = file_dialog(window, title, initial_dir, extensions);
    if let Some(name) = file_name.filter(|s| !s.is_empty()) {
        dialog = dialog.set_file_name(name);
    }
    async move { dialog.save_file().await.map(|file| file.path().to_owned()) }
}

pub fn pick_directory(
    window: &gpui_kit::Window,
    title: &str,
    initial_dir: Option<&Path>,
) -> impl std::future::Future<Output = Option<PathBuf>> {
    let dialog = file_dialog(window, title, initial_dir, &[]);
    async move { dialog.pick_folder().await.map(|folder| folder.path().to_owned()) }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn release_url_validation_blocks_traversal_and_untrusted_hosts() {
        assert!(validate_release_url(
            "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/tag/v0.1.55"
        )
        .is_ok());
        assert!(validate_release_url(
            "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases"
        )
        .is_ok());
        assert!(validate_release_url(
            "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/../../evil/repo"
        )
        .is_err());
        assert!(validate_release_url(
            "https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases-evil"
        )
        .is_err());
        assert!(validate_release_url("https://evil.example.com/releases").is_err());
        assert!(validate_release_url("ms-msdt:id").is_err());
    }

    #[test]
    fn open_target_validation_blocks_executables_unc_and_non_http_schemes() {
        assert!(validate_open_target(r"C:\Users\demo\report.xlsx").is_ok());
        assert!(validate_open_target("https://example.com/docs").is_ok());
        assert!(validate_open_target(r"C:\Users\demo\payload.exe").is_err());
        assert!(validate_open_target(r"C:\Users\demo\run.ps1").is_err());
        assert!(validate_open_target(r"\\attacker\share\doc.xlsx").is_err());
        assert!(validate_open_target("file:///C:/Windows/System32/cmd.exe").is_err());
        assert!(validate_open_target("ms-msdt:/id").is_err());
    }

    #[test]
    fn startup_error_log_redacts_secrets_and_clear_removes_state_file() {
        let dir = std::env::temp_dir().join(format!(
            "toolbox-gpui-startup-log-{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(dir.join("state")).unwrap();
        std::fs::write(dir.join("state/startup-error.json"), "{}").unwrap();
        record_startup_info(
            Some(&dir),
            "gpui-startup",
            "开窗前初始化完成 total=120ms",
        );
        record_startup_error(
            Some(&dir),
            "gpui-startup",
            "准备失败 password=secret-token\n第二行",
        );
        let content = std::fs::read_to_string(dir.join("logs/desktop-startup.log")).unwrap();
        assert!(content.contains("[INFO] [gpui-startup]"), "{content}");
        assert!(content.contains("[ERROR] [gpui-startup]"), "{content}");
        assert!(content.contains("准备失败"), "{content}");
        assert!(!content.contains("secret-token"), "{content}");
        clear_startup_error(&dir);
        assert!(!dir.join("state/startup-error.json").exists());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
