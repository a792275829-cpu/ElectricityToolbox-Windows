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
                FindWindowW, SetForegroundWindow, ShowWindow, SW_RESTORE,
            };
            let wide = to_wide(OsStr::new(title));
            unsafe {
                let hwnd = FindWindowW(std::ptr::null(), wide.as_ptr());
                if !hwnd.is_null() {
                    ShowWindow(hwnd, SW_RESTORE);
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

/// Schedule a local file, directory, or URL to open with the system default handler.
pub fn open_path_or_url(target: &str) -> Result<(), String> {
    if target.trim().is_empty() || target.contains('\0') {
        return Err("打开目标无效".into());
    }
    #[cfg(windows)]
    {
        let target = to_wide(OsStr::new(target));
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
