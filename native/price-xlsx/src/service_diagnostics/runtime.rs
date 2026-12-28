//! Inspect the configured Windows runtime without launching it or opening a browser.
use super::super::{
    service_config::{expand, home, resolve},
    Config,
};
use std::{
    env, fs,
    os::windows::ffi::OsStrExt,
    path::{Path, PathBuf},
    ptr,
};
use windows_sys::Win32::Storage::FileSystem::{
    GetDiskFreeSpaceExW, GetFileVersionInfoSizeW, GetFileVersionInfoW, VerQueryValueW,
};

fn wide(p: &Path) -> Vec<u16> {
    p.as_os_str().encode_wide().chain([0]).collect()
}

pub(super) fn free_gib(path: &Path) -> Option<f64> {
    let mut free = 0;
    let ok = unsafe {
        GetDiskFreeSpaceExW(
            wide(path).as_ptr(),
            &mut free,
            ptr::null_mut(),
            ptr::null_mut(),
        )
    };
    (ok != 0).then_some(free as f64 / (1u64 << 30) as f64)
}

// GetFileVersionInfo owns the storage. VerQueryValue returns a pointer into it,
// with the length in bytes for Translation and UTF-16 units for StringFileInfo.
fn version_field<'a>(info: &'a [u8], key: &str, bytes: bool) -> Option<&'a [u16]> {
    let mut ptr = ptr::null_mut();
    let mut len = 0;
    let key: Vec<_> = key.encode_utf16().chain([0]).collect();
    if unsafe { VerQueryValueW(info.as_ptr().cast(), key.as_ptr(), &mut ptr, &mut len) } == 0 {
        return None;
    }
    let n = if bytes { len / 2 } else { len } as usize;
    let offset = (ptr as usize).checked_sub(info.as_ptr() as usize)?;
    let data = info.get(offset..)?.get(..n * 2)?;
    // Match the alignment of the version resource before viewing it as UTF-16.
    let (prefix, words, suffix) = unsafe { data.align_to::<u16>() };
    (prefix.is_empty() && suffix.is_empty()).then_some(words)
}
pub(super) fn python_version(path: &Path) -> Option<String> {
    if !path.is_file() {
        return None;
    }
    let path = wide(path);
    let size = unsafe { GetFileVersionInfoSizeW(path.as_ptr(), ptr::null_mut()) };
    if size == 0 || size > 4 * 1024 * 1024 {
        return None;
    }
    let mut info = vec![0u8; size as usize];
    if unsafe { GetFileVersionInfoW(path.as_ptr(), 0, size, info.as_mut_ptr().cast()) } == 0 {
        return None;
    }
    let translation = version_field(&info, r"\VarFileInfo\Translation", true)?;
    for pair in translation.chunks_exact(2) {
        let field = |name: &str| {
            let key = format!(r"\StringFileInfo\{:04x}{:04x}\{name}", pair[0], pair[1]);
            Some(
                String::from_utf16_lossy(version_field(&info, &key, false)?)
                    .trim_end_matches('\0')
                    .to_owned(),
            )
        };
        if field("ProductName").is_some_and(|s| s.to_ascii_lowercase().contains("python")) {
            return field("ProductVersion");
        }
    }
    None
}

fn var(name: &str) -> Option<PathBuf> {
    env::var_os(name)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
}
fn children(root: &Path) -> Vec<PathBuf> {
    let mut paths: Vec<_> = fs::read_dir(root)
        .into_iter()
        .flatten()
        .flatten()
        .map(|e| e.path())
        .collect();
    paths.sort_by_cached_key(|p| p.to_string_lossy().to_lowercase());
    paths
}
fn search(name: &Path) -> Option<PathBuf> {
    let paths = env::var_os("PATH")?;
    env::split_paths(&paths)
        .filter(|dir| !dir.as_os_str().is_empty())
        .map(|dir| dir.join(name))
        .find(|p| p.is_file())
}
pub(super) fn interpreter(cfg: &Config) -> PathBuf {
    if cfg.python.components().count() == 1 {
        if let Some(p) = search(&cfg.python.with_extension("exe")) {
            return p;
        }
    }
    cfg.workspace.join(&cfg.python)
}
pub(super) fn node(cfg: &Config) -> Option<PathBuf> {
    if let Some(p) = var("TOOLBOX_NODE").filter(|p| cfg.workspace.join(p).is_file()) {
        return Some(p);
    }
    let bundled = cfg.code_root.join("runtime/node/node.exe");
    if bundled.is_file() {
        return Some(bundled);
    }
    if let Some(p) = search(Path::new("node.exe")) {
        return Some(p);
    }
    let mut candidates = Vec::new();
    for key in ["ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"] {
        if let Some(base) = var(key) {
            candidates.push(base.join("nodejs/node.exe"))
        }
    }
    for key in ["NVM_SYMLINK", "NVM_HOME"] {
        if let Some(base) = var(key) {
            candidates.push(base.join("node.exe"))
        }
    }
    if let Some(base) = var("NVM_HOME") {
        candidates.extend(
            children(&base)
                .into_iter()
                .rev()
                .filter(|p| {
                    p.file_name()
                        .is_some_and(|n| n.to_string_lossy().to_ascii_lowercase().starts_with('v'))
                })
                .map(|p| p.join("node.exe")),
        );
    }
    if let Some(base) = var("LOCALAPPDATA") {
        candidates.push(base.join("Programs/nodejs/node.exe"));
        candidates.push(base.join("Volta/bin/node.exe"));
    }
    if let Some(base) = var("APPDATA") {
        candidates.extend(
            children(&base.join("fnm/node-versions"))
                .into_iter()
                .rev()
                .map(|p| p.join("installation/node.exe")),
        );
    }
    candidates.push(
        var("ChocolateyInstall")
            .unwrap_or_else(|| PathBuf::from(r"C:\ProgramData\chocolatey"))
            .join("bin/node.exe"),
    );
    candidates.push(home().join("scoop/apps/nodejs/current/node.exe"));
    candidates.into_iter().find(|p| p.is_file())
}
pub(super) fn backend(cfg: &Config) -> Option<PathBuf> {
    if let Some(s) = env::var("TOOLBOX_NATIVE_BINARY")
        .ok()
        .filter(|s| !s.is_empty())
    {
        let p = resolve(cfg, &expand(&s));
        return p.is_file().then_some(p);
    }
    ["native/price-xlsx/target/release", "500kV断面分析/bin"]
        .into_iter()
        .map(|dir| cfg.code_root.join(dir).join("toolbox-price-xlsx.exe"))
        .find(|p| p.is_file())
}
pub(super) fn browser_cache(cfg: &Config) -> Option<PathBuf> {
    let bundled = cfg.code_root.join("runtime/ms-playwright");
    if bundled.is_dir() {
        return Some(bundled);
    }
    if let Some(s) = env::var("PLAYWRIGHT_BROWSERS_PATH")
        .ok()
        .filter(|s| !s.is_empty() && s != "0")
    {
        return Some(cfg.workspace.join(expand(&s)));
    }
    var("LOCALAPPDATA").map(|p| p.join("ms-playwright"))
}
pub(super) fn bundled(cache: &Path) -> Option<PathBuf> {
    let folders = children(cache);
    for (prefix, exe) in [
        ("chromium-", "chrome.exe"),
        ("chromium_headless_shell-", "headless_shell.exe"),
    ] {
        for path in &folders {
            if !path
                .file_name()?
                .to_string_lossy()
                .to_ascii_lowercase()
                .starts_with(prefix)
            {
                continue;
            }
            for dir in ["chrome-win", "chrome-win64"] {
                let p = path.join(dir).join(exe);
                if p.is_file() {
                    return Some(p);
                }
            }
        }
    }
    None
}
pub(super) fn system() -> Option<PathBuf> {
    ["PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"]
        .into_iter()
        .filter_map(var)
        .flat_map(|p| {
            [
                p.join("Google/Chrome/Application/chrome.exe"),
                p.join("Microsoft/Edge/Application/msedge.exe"),
            ]
        })
        .find(|p| p.is_file())
}
