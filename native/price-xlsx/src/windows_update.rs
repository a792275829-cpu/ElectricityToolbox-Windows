//! Detached Windows installer transaction. No process discovery or forced app exit.
#[cfg(windows)]
mod implementation {
    use crate::windows_update_progress::{Progress, WindowWait, WINDOW_READY_TIMEOUT_MS};
    use serde::{Deserialize, Serialize};
    use serde_json::{json, Value};
    use sha2::{Digest, Sha256};
    use std::{ffi::c_void, fs, io::{Read, Write}, path::{Path, PathBuf}, process::{Command, Stdio},
              thread, time::{Duration, Instant}};
    use std::os::windows::{ffi::OsStrExt, fs::OpenOptionsExt, process::CommandExt};

    #[derive(Clone, Deserialize, Serialize)]
    #[serde(deny_unknown_fields)]
    struct Process {
        pid: u32,
        path: PathBuf,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        role: Option<ProcessRole>,
    }
    #[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
    #[serde(rename_all = "snake_case")]
    enum ProcessRole { Host, Service }
    #[derive(Clone, Deserialize, Serialize)]
    #[serde(deny_unknown_fields)]
    struct Plan {
        schema: u32, installer: PathBuf, sha256: String, size: u64, version: String,
        target_dir: PathBuf, app_home: PathBuf, processes: Vec<Process>, token: String,
        #[serde(default = "wait_timeout")] wait_timeout_ms: u64,
        #[serde(default)] staging_dir: Option<PathBuf>,
    }
    impl Plan {
        fn is_delta(&self) -> bool { matches!(self.schema, 2 | 4) }
        fn is_gpui(&self) -> bool { matches!(self.schema, 3 | 4) }
    }
    fn wait_timeout() -> u64 { 60_000 }
    type RawHandle = *mut c_void;
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn OpenProcess(access: u32, inherit: i32, pid: u32) -> RawHandle;
        fn QueryFullProcessImageNameW(handle: RawHandle, flags: u32, path: *mut u16, size: *mut u32) -> i32;
        fn WaitForSingleObject(handle: RawHandle, milliseconds: u32) -> u32;
        fn CloseHandle(handle: RawHandle) -> i32;
        fn GetStdHandle(kind: u32) -> RawHandle;
        fn SetHandleInformation(handle: RawHandle, mask: u32, flags: u32) -> i32;
        fn MoveFileExW(source: *const u16, target: *const u16, flags: u32) -> i32;
    }
    #[link(name = "advapi32")]
    unsafe extern "system" {
        fn RegOpenKeyExW(key: RawHandle, subkey: *const u16, options: u32, access: u32, result: *mut RawHandle) -> i32;
        fn RegCloseKey(key: RawHandle) -> i32;
        fn RegQueryValueExW(key: RawHandle, name: *const u16, reserved: *mut u32, kind: *mut u32, data: *mut u8, size: *mut u32) -> i32;
        fn RegSetValueExW(key: RawHandle, name: *const u16, reserved: u32, kind: u32, data: *const u8, size: u32) -> i32;
        fn RegFlushKey(key: RawHandle) -> i32;
    }
    struct Handle(RawHandle);
    impl Drop for Handle { fn drop(&mut self) { unsafe { CloseHandle(self.0); } } }
    fn normalized(path: &Path) -> Result<String, String> {
        let path = path.canonicalize().map_err(|e| format!("更新路径无效：{e}"))?;
        Ok(path.to_string_lossy().trim_start_matches(r"\\?\").to_lowercase())
    }
    impl Handle {
        fn open(process: &Process) -> Result<Self, String> {
            let raw = unsafe { OpenProcess(0x100000 | 0x1000, 0, process.pid) };
            if raw.is_null() { return Err(format!("无法确认待退出进程 {}：{}", process.pid, std::io::Error::last_os_error())); }
            let handle = Self(raw);
            let mut path = vec![0u16; 32768];
            let mut size = path.len() as u32;
            if unsafe { QueryFullProcessImageNameW(raw, 0, path.as_mut_ptr(), &mut size) } == 0 {
                return Err("无法核对待退出进程的程序路径".into());
            }
            let actual = PathBuf::from(String::from_utf16_lossy(&path[..size as usize]));
            if normalized(&actual)? != normalized(&process.path)? { return Err("待退出进程的程序路径不匹配，已阻止更新".into()); }
            Ok(handle)
        }
        fn exited(&self) -> Result<bool, String> {
            match unsafe { WaitForSingleObject(self.0, 0) } {
                0 => Ok(true), 258 => Ok(false), _ => Err("无法确认旧程序是否退出".into()),
            }
        }
    }
    fn atomic_json(path: &Path, value: &Value) -> Result<(), String> {
        fs::create_dir_all(path.parent().ok_or("更新状态目录无效")?).map_err(|e| e.to_string())?;
        let temporary = path.with_extension("tmp");
        let mut file = fs::File::create(&temporary).map_err(|e| e.to_string())?;
        file.write_all(&serde_json::to_vec(value).unwrap()).and_then(|_| file.sync_all()).map_err(|e| e.to_string())?;
        drop(file);
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match durable_move(&temporary, path, true) {
                Ok(()) => return Ok(()),
                Err(error) if Instant::now() >= deadline => return Err(error.to_string()),
                Err(_) => thread::sleep(Duration::from_millis(20)),
            }
        }
    }

    fn durable_move(from: &Path, to: &Path, replace: bool) -> std::io::Result<()> {
        let wide = |p: &Path| p.as_os_str().encode_wide().chain(Some(0)).collect::<Vec<_>>();
        // MOVEFILE_WRITE_THROUGH plus optional MOVEFILE_REPLACE_EXISTING.
        if unsafe { MoveFileExW(wide(from).as_ptr(), wide(to).as_ptr(), 8 | u32::from(replace)) } == 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }
    fn report(cache: &Path, plan: &Plan, mut value: Value) -> Result<(), String> {
        value["cache"] = json!(cache);
        value["mode"] = json!(if plan.is_delta() {"delta"} else {"full"});
        atomic_json(&cache.join("status.json"), &value)?;
        atomic_json(&plan.app_home.join("state/windows-update.json"), &value)
    }
    fn decision(cache: &Path, plan: &Plan) -> Option<String> {
        let value: Value = serde_json::from_slice(&fs::read(cache.join("decision.json")).ok()?).ok()?;
        if value["token"] != plan.token { return None; }
        value["action"].as_str().map(str::to_owned)
    }
    fn validate(plan: &Plan, cache: &Path) -> Result<Vec<Handle>, String> {
        let valid_version = plan.version.split('.').count() >= 2 && plan.version.split('.').count() <= 4
            && plan.version.split('.').all(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()));
        if !matches!(plan.schema, 1..=4) || plan.is_delta() != plan.staging_dir.is_some()
            || !valid_version || plan.token.len() < 8 || plan.token.len() > 80
            || !plan.token.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
            || plan.sha256.len() != 64 || !plan.sha256.bytes().all(|b| b.is_ascii_hexdigit())
            || plan.size == 0 || plan.size > 2 * 1024u64.pow(3)
            || !(100..=60_000).contains(&plan.wait_timeout_ms)
            || !plan.target_dir.is_absolute() || !plan.app_home.is_absolute() {
            return Err("Windows 更新计划无效".into());
        }
        let target = plan.target_dir.canonicalize().map_err(|e| e.to_string())?;
        crate::windows_delta::plain(&plan.target_dir)?;
        let home = plan.app_home.canonicalize().map_err(|e| e.to_string())?;
        let installer = plan.installer.canonicalize().map_err(|e| e.to_string())?;
        if let Some(stage) = &plan.staging_dir {
            crate::windows_delta::plain(&plan.target_dir)?;
            let stage = crate::windows_delta::stage_path(&target, stage, &plan.token)?;
            if home.starts_with(&stage) || cache.starts_with(&stage) || plan.size > 32*1024*1024 {return Err("Windows 增量目录或清单大小无效".into());}
        }
        if target.parent().is_none() || target.file_name().is_none() || home.starts_with(&target)
            || installer.parent() != Some(cache) || cache.starts_with(&target)
            || home.starts_with(cache) || cache.starts_with(&home)
            || !target.join("payload/manifest.json").is_file() {
            return Err("安装目录、数据目录或安装包位置无效".into());
        }
        let host = target.join("electricity-toolbox.exe");
        if plan.is_gpui() {
            let service = home.join("app/core/bin/toolbox-service.exe");
            let python_service = target.join("payload/runtime/python/python.exe");
            let [host_process, service_process] = plan.processes.as_slice() else {
                return Err("GPUI 更新需要主程序和业务服务两个进程".into());
            };
            let service_image = normalized(&service_process.path)?;
            let known_service = [service, python_service].iter()
                .any(|image| normalized(image).is_ok_and(|path| path == service_image));
            if host_process.role != Some(ProcessRole::Host)
                || service_process.role != Some(ProcessRole::Service)
                || normalized(&host_process.path)? != normalized(&host)?
                || !known_service {
                return Err("GPUI 更新进程角色或程序位置无效".into());
            }
        } else if plan.processes.len() != 3 || plan.processes.iter().any(|p| p.role.is_some())
            || normalized(&plan.processes[0].path)? != normalized(&host)? {
            return Err("旧版更新进程清单无效".into());
        }
        let mut pids = std::collections::HashSet::new();
        let mut handles = Vec::new();
        for process in &plan.processes {
            if process.pid == std::process::id() || !pids.insert(process.pid) { return Err("待退出进程标识重复或无效".into()); }
            handles.push(Handle::open(process)?);
        }
        Ok(handles)
    }
    fn command(program: impl AsRef<std::ffi::OsStr>) -> Command {
        let mut command = Command::new(program);
        command.creation_flags(0x08000000).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
        command
    }
    const INSTALLER_KEYS: [(&str, &str); 2] = [
        (r"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\电力工具箱", "uninstall-registry.reg"),
        (r"HKCU\Software\electricity\电力工具箱", "install-registry.reg"),
    ];

    fn registry_snapshot(directory: &Path, key: &str, filename: &str) -> Result<bool, String> {
        let reg = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into())).join("System32/reg.exe");
        if !registry_key_exists(key)? { return Ok(false); }
        let snapshot = directory.join(filename);
        if !command(&reg).args(["export", key]).arg(&snapshot).arg("/y").status().map_err(|e| e.to_string())?.success() {
            return Err("无法备份卸载信息，已阻止更新".into());
        }
        fs::OpenOptions::new().write(true).open(&snapshot).and_then(|f| f.sync_all()).map_err(|e| e.to_string())?;
        Ok(true)
    }
    fn registry_open_status(status: i32) -> Result<bool, String> {
        match status { 0 => Ok(true), 2 => Ok(false), _ => Err(format!("无法读取卸载信息（Windows 错误码 {status}），已阻止更新")) }
    }
    fn registry_key_exists(key: &str) -> Result<bool, String> {
        let subkey: Vec<u16> = key.strip_prefix("HKCU\\").ok_or("卸载信息键无效")?.encode_utf16().chain(Some(0)).collect();
        let mut handle = std::ptr::null_mut();
        let status = unsafe { RegOpenKeyExW((-2147483647isize) as RawHandle, subkey.as_ptr(), 0, 0x20019, &mut handle) };
        if status == 0 { unsafe { RegCloseKey(handle); } }
        registry_open_status(status)
    }
    fn restore_registry_key(snapshot: &Option<PathBuf>, key: &str) -> Result<(), String> {
        let reg = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into())).join("System32/reg.exe");
        if registry_key_exists(key)?
            && !command(&reg).args(["delete", key, "/f"]).status().map_err(|e| e.to_string())?.success() {
            return Err("旧程序已恢复，但无法还原卸载信息".into());
        }
        if let Some(path) = snapshot {
            if !command(reg).arg("import").arg(path).status().map_err(|e| e.to_string())?.success() {
                return Err("旧程序已恢复，但卸载信息恢复失败".into());
            }
        }
        flush_user_registry()?;
        Ok(())
    }

    fn flush_user_registry() -> Result<(), String> {
        let status = unsafe { RegFlushKey((-2147483647isize) as RawHandle) };
        if status != 0 { return Err(format!("无法持久化更新注册表（{status}）")); }
        Ok(())
    }

    const RECOVERY_DIR: &str = "state/windows-update-recovery";
    const JOURNAL_FILE: &str = "transaction.json";

    #[derive(Deserialize, Serialize)]
    struct Transaction {
        plan: Plan,
        cache: PathBuf,
        registry_snapshots: [bool; INSTALLER_KEYS.len()],
        healthy: bool,
    }

    impl Transaction {
        fn lock(directory: &Path) -> Result<fs::File, String> {
            fs::create_dir_all(directory).map_err(|e| e.to_string())?;
            crate::windows_delta::plain(directory)?;
            fs::OpenOptions::new().read(true).write(true).create(true).truncate(false)
                .share_mode(0).open(directory.join("transaction.lock"))
                .map_err(|e| format!("当前有更新或恢复操作正在进行：{e}"))
        }

        fn prepare(plan: &Plan, cache: &Path, directory: &Path) -> Result<Self, String> {
            let executable = directory.join("toolbox-recovery.exe");
            fs::copy(std::env::current_exe().map_err(|e| e.to_string())?, &executable)
                .map_err(|e| e.to_string())?;
            fs::OpenOptions::new().write(true).open(&executable).and_then(|f| f.sync_all()).map_err(|e| e.to_string())?;
            let mut registry_snapshots = [false; INSTALLER_KEYS.len()];
            for ((key, filename), exists) in INSTALLER_KEYS.iter().zip(&mut registry_snapshots) {
                *exists = registry_snapshot(directory, key, filename)?;
            }
            let transaction = Self {
                plan: plan.clone(),
                cache: cache.to_owned(), registry_snapshots, healthy: false,
            };
            set_recovery_start(directory, Some(&executable))?;
            transaction.persist(directory)?;
            Ok(transaction)
        }

        fn persist(&self, directory: &Path) -> Result<(), String> {
            atomic_json(&directory.join(JOURNAL_FILE), &json!(self))
        }

        fn complete(&self, directory: &Path) -> Result<(), String> {
            let target = &self.plan.target_dir;
            let backup = self.backup();
            let failed = self.failed();
            if self.healthy {
                if !target.join("electricity-toolbox.exe").is_file() {
                    return Err("已确认的安装目录缺失，保留恢复记录".into());
                }
                if backup.exists() {
                    crate::windows_delta::plain(&backup)?;
                    fs::remove_dir_all(backup).map_err(|e| e.to_string())?;
                }
            } else if backup.exists() {
                crate::windows_delta::plain(&backup)?;
                if target.exists() {
                    crate::windows_delta::plain(target)?;
                    move_installation(target, &failed)?;
                }
                for ((key, filename), exists) in INSTALLER_KEYS.iter().zip(self.registry_snapshots) {
                    let snapshot = exists.then(|| directory.join(filename));
                    restore_registry_key(&snapshot, key)?;
                }
                move_installation(&backup, target)?;
            } else if !target.join("electricity-toolbox.exe").is_file() {
                return Err("安装目录和旧版备份均缺失".into());
            }
            if failed.exists() {
                crate::windows_delta::plain(&failed)?;
                fs::remove_dir_all(failed).map_err(|e| e.to_string())?;
            }
            if let Some(stage) = &self.plan.staging_dir {
                if stage.exists() {
                    let stage = crate::windows_delta::stage_path(target, stage, &self.plan.token)?;
                    crate::windows_delta::cleanup(&stage)?;
                }
            }
            Ok(())
        }

        fn forget(directory: &Path) -> Result<(), String> {
            fs::remove_file(directory.join(JOURNAL_FILE)).map_err(|e| e.to_string())?;
            set_recovery_start(directory, None)?;
            for (_, filename) in INSTALLER_KEYS {
                let _ = fs::remove_file(directory.join(filename));
            }
            Ok(())
        }

        fn backup(&self) -> PathBuf {
            self.plan.target_dir.with_file_name(format!(".electricity-toolbox-rollback-{}", self.plan.token))
        }

        fn failed(&self) -> PathBuf {
            self.plan.target_dir.with_file_name(format!(".electricity-toolbox-failed-{}", self.plan.token))
        }
    }

    fn move_installation(from: &Path, to: &Path) -> Result<(), String> {
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            match durable_move(from, to, false) {
                Ok(()) => return Ok(()),
                Err(error) if matches!(error.raw_os_error(), Some(5 | 32 | 33)) && Instant::now() < deadline => {
                    thread::sleep(Duration::from_millis(75));
                }
                Err(error) => return Err(error.to_string()),
            }
        }
    }

    fn set_recovery_start(directory: &Path, executable: Option<&Path>) -> Result<(), String> {
        let reg = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into())).join("System32/reg.exe");
        let key = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
        let identity = Sha256::digest(normalized(directory)?.as_bytes());
        let name = format!("ElectricityToolboxRecovery-{identity:x}");
        let status = if let Some(executable) = executable {
            let text = format!("\"{}\" --windows-update-recover", executable.display());
            if text.encode_utf16().count() >= 260 { return Err("更新恢复命令路径过长".into()); }
            command(&reg).args(["add", key, "/v", &name, "/d", &text, "/f"]).status()
        } else {
            if !command(&reg).args(["query", key, "/v", &name]).status().map_err(|e| e.to_string())?.success() {
                return Ok(());
            }
            command(&reg).args(["delete", key, "/v", &name, "/f"]).status()
        };
        if !status.map_err(|e| e.to_string())?.success() {
            return Err("无法更新 Windows 登录恢复入口".into());
        }
        flush_user_registry()
    }
    #[cfg(test)]
    mod tests {
        use super::*;
        fn relaunch_plan(dir: &Path) -> Plan {
            serde_json::from_value(json!({"schema":1,"installer":"unused","size":1,
                "sha256":"0000000000000000000000000000000000000000000000000000000000000000",
                "version":"9.1.2","target_dir":dir,"app_home":dir,"processes":[],"token":"test-token"})).unwrap()
        }
        fn relaunch_fixture(name: &str, program: &str) -> PathBuf {
            let dir = std::env::temp_dir().join(format!("toolbox-relaunch-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir_all(&dir).unwrap();
            fs::copy(PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join(program),
                     dir.join("electricity-toolbox.exe")).unwrap();
            dir
        }
        fn runtime_fixture(name: &str) -> PathBuf {
            let dir = std::env::temp_dir().join(format!("toolbox-runtime-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            for part in ["payload/runtime/python", "payload/runtime/node",
                         "payload/app/core/bin", "payload/app/desktop/python"] {
                fs::create_dir_all(dir.join(part)).unwrap();
            }
            for part in ["payload/runtime/python/python.exe", "payload/runtime/node/node.exe",
                         "payload/app/core/bin/toolbox-service.exe"] {
                fs::write(dir.join(part), b"MZstub").unwrap();
            }
            for part in ["payload/app/desktop/python/native_bridge.py",
                         "payload/app/desktop/python/service_bridge.py"] {
                fs::write(dir.join(part), b"# bridge").unwrap();
            }
            dir
        }
        #[test]
        fn full_payload_without_bundled_python_is_rejected() {
            let dir = runtime_fixture("missing");
            fs::remove_file(dir.join("payload/runtime/python/python.exe")).unwrap();
            let error = verify_runtime(&dir, &json!({"version":"9.1.2","layout":3})).unwrap_err();
            let _ = fs::remove_dir_all(&dir);
            assert!(error.contains("内置运行环境不完整"), "{error}");
            assert!(error.contains("payload/runtime/python/python.exe"), "{error}");
        }
        #[test]
        fn full_payload_with_a_replaced_python_launcher_is_rejected() {
            let dir = runtime_fixture("replaced");
            fs::write(dir.join("payload/runtime/python/python.exe"), b"not-an-exe").unwrap();
            let error = verify_runtime(&dir, &json!({"version":"9.1.2","layout":3})).unwrap_err();
            let _ = fs::remove_dir_all(&dir);
            assert!(error.contains("不是有效的 Windows 程序"), "{error}");
        }
        #[test]
        fn complete_runtime_is_accepted_and_source_layout_is_not_checked() {
            let dir = runtime_fixture("complete");
            verify_runtime(&dir, &json!({"version":"9.1.2","layout":3})).unwrap();
            let legacy_service = dir.join("payload/app/电力工具箱/bin/toolbox-service.exe");
            fs::create_dir_all(legacy_service.parent().unwrap()).unwrap();
            fs::rename(dir.join("payload/app/core/bin/toolbox-service.exe"), legacy_service).unwrap();
            verify_runtime(&dir, &json!({"version":"9.1.2","layout":2})).unwrap();
            verify_runtime(&dir, &json!({"version":"9.1.2"})).unwrap();
            let _ = fs::remove_dir_all(&dir);
        }
        #[test]
        fn relaunch_reports_a_program_that_exits_immediately_instead_of_claiming_success() {
            // `where` without arguments exits 1 at once: the update must not be
            // reported as restarted just because a process was created.
            let dir = relaunch_fixture("crash", "System32/where.exe");
            let error = relaunch(&relaunch_plan(&dir), None).unwrap_err();
            let _ = fs::remove_dir_all(&dir);
            assert!(error.contains("第 1 次启动后立即退出"), "{error}");
            assert!(error.contains("系统外壳"), "{error}");
        }
        #[test]
        fn relaunch_accepts_a_program_that_keeps_running_or_exits_cleanly() {
            let dir = relaunch_fixture("ok", "System32/cmd.exe");
            let result = relaunch(&relaunch_plan(&dir), None);
            let _ = fs::remove_dir_all(&dir);
            let (pid, via) = result.unwrap();
            assert_eq!(via, "spawn");
            assert!(pid > 0);
        }
        #[test]
        fn delta_updates_only_matching_quoted_install_location() {
            let reg=PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join("System32/reg.exe");
            let subkey=format!(r"Software\ElectricityToolboxDeltaTest{}",std::process::id());
            let key=format!(r"HKCU\{subkey}");
            struct Cleanup(PathBuf,String);impl Drop for Cleanup{fn drop(&mut self){let _=command(&self.0).args(["delete",&self.1,"/f"]).status();}}
            let _cleanup=Cleanup(reg.clone(),key.clone());
            let target=std::env::temp_dir();
            let quoted=format!("\"{}\"",target.display());
            assert!(command(&reg).args(["add",&key,"/v","InstallLocation","/d",&quoted,"/f"]).status().unwrap().success());
            let plan:Plan=serde_json::from_value(json!({"schema":2,"installer":"unused","sha256":"unused","size":1,"version":"9.1.2",
                "target_dir":target,"app_home":target,"processes":[],"token":"test-token","staging_dir":target})).unwrap();
            update_registered_version_key(&plan,&subkey).unwrap();
            let result=command(&reg).args(["query",&key,"/v","DisplayVersion"]).stdout(Stdio::piped()).output().unwrap();
            assert!(String::from_utf8_lossy(&result.stdout).contains("9.1.2"));
            assert!(command(&reg).args(["add",&key,"/v","InstallLocation","/d",r"C:\does-not-exist-toolbox-foreign","/f"]).status().unwrap().success());
            let mut plan=plan;plan.version="9.1.3".into();update_registered_version_key(&plan,&subkey).unwrap();
            let result=command(&reg).args(["query",&key,"/v","DisplayVersion"]).stdout(Stdio::piped()).output().unwrap();
            assert!(String::from_utf8_lossy(&result.stdout).contains("9.1.2"));
        }
        #[test]
        fn rollback_restores_exact_registry_key_including_absence() {
            assert!(registry_open_status(5).is_err(),"access denied must not mean missing metadata");
            assert!(!registry_open_status(2).unwrap());
            let reg = PathBuf::from(std::env::var_os("SystemRoot").unwrap()).join("System32/reg.exe");
            let key = format!(r"HKCU\Software\ElectricityToolboxUpdateTest{}", std::process::id());
            struct Cleanup(PathBuf, String, PathBuf);
            impl Drop for Cleanup { fn drop(&mut self) { let _ = command(&self.0).args(["delete",&self.1,"/f"]).status();let _ = fs::remove_file(&self.2); } }
            let snapshot = std::env::temp_dir().join(format!("toolbox-registry-{}.reg",std::process::id()));
            let _cleanup = Cleanup(reg.clone(),key.clone(),snapshot.clone());
            assert!(command(&reg).args(["add",&key,"/v","Original","/d","before","/f"]).status().unwrap().success());
            assert!(command(&reg).args(["export",&key]).arg(&snapshot).arg("/y").status().unwrap().success());
            assert!(command(&reg).args(["add",&key,"/v","Added","/d","new","/f"]).status().unwrap().success());
            restore_registry_key(&Some(snapshot),&key).unwrap();
            assert!(!command(&reg).args(["query",&key,"/v","Added"]).status().unwrap().success(),"rollback left an installer-created value");
            assert!(command(&reg).args(["query",&key,"/v","Original"]).status().unwrap().success());
            restore_registry_key(&None,&key).unwrap();
            assert!(!command(&reg).args(["query",&key]).status().unwrap().success(),"rollback created an originally absent key");
        }
        #[test]
        fn read_startup_error_matches_token_and_redacts_secrets() {
            let dir = std::env::temp_dir().join(format!("toolbox-startup-err-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir_all(dir.join("state")).unwrap();
            let plan = relaunch_plan(&dir);
            fs::write(
                dir.join("state/startup-error.json"),
                serde_json::to_vec(&json!({
                    "token": "test-token",
                    "error": "初始化失败 password=super-secret-value\n详情"
                }))
                .unwrap(),
            )
            .unwrap();
            let summary = read_startup_error(&plan).unwrap();
            assert!(summary.contains("初始化失败"), "{summary}");
            assert!(!summary.contains("super-secret-value"), "{summary}");
            assert!(!summary.contains('\n'), "{summary}");
            fs::write(
                dir.join("state/startup-error.json"),
                serde_json::to_vec(&json!({"token": "other-token", "error": "stale"})).unwrap(),
            )
            .unwrap();
            assert!(read_startup_error(&plan).is_none());
            let _ = fs::remove_dir_all(&dir);
        }
    }
    /// A missing bundled Python does not kill the Tauri host: it stays alive and
    /// only shows a startup-failure window. Verifying that the relaunched process
    /// did not exit therefore accepts a broken update. A layout-2 or layout-3 payload is the
    /// full Windows distribution and always ships a standalone runtime, so check
    /// its launchers before the rollback copy is discarded.
    fn verify_runtime(target: &Path, manifest: &Value) -> Result<(), String> {
        let service = match manifest["layout"].as_u64() {
            Some(2) => "payload/app/电力工具箱/bin/toolbox-service.exe",
            Some(3) => "payload/app/core/bin/toolbox-service.exe",
            _ => return Ok(()), // 源码启动与精简测试夹具没有内置运行时
        };
        let required = [
            "payload/runtime/python/python.exe",
            "payload/runtime/node/node.exe",
            service,
            // Previously shipped full-package helpers still require this path.
            "payload/app/desktop/python/native_bridge.py",
            "payload/app/desktop/python/service_bridge.py",
        ];
        let mut problems = Vec::new();
        for name in required {
            match fs::metadata(target.join(name)) {
                Ok(info) if info.is_file() && info.len() > 0 => {}
                Ok(_) => problems.push(format!("{name}（空文件或目录）")),
                Err(error) => problems.push(format!("{name}（{error}）")),
            }
        }
        let python = target.join("payload/runtime/python/python.exe");
        let mut header = [0u8; 2];
        match fs::File::open(&python).and_then(|mut file| file.read_exact(&mut header)) {
            Ok(()) if header == *b"MZ" => {}
            Ok(()) => problems.push("payload/runtime/python/python.exe（不是有效的 Windows 程序）".into()),
            Err(error) => problems.push(format!("payload/runtime/python/python.exe（无法读取：{error}）")),
        }
        if problems.is_empty() {
            Ok(())
        } else {
            Err(format!("更新后的内置运行环境不完整：{}；请重新安装完整发行版", problems.join("、")))
        }
    }
    const STARTUP_ERROR_FILE: &str = "state/startup-error.json";

    fn log_stage(started: Instant, message: &str) {
        eprintln!(
            "[windows-update +{:.1}s] {}",
            started.elapsed().as_secs_f32(),
            crate::redact(message)
        );
    }

    fn read_startup_error(plan: &Plan) -> Option<String> {
        let path = plan.app_home.join(STARTUP_ERROR_FILE);
        let meta = fs::metadata(&path).ok()?;
        if !meta.is_file() || meta.len() > 8 * 1024 {
            return None;
        }
        let value: Value = serde_json::from_slice(&fs::read(&path).ok()?).ok()?;
        if value["token"].as_str() != Some(plan.token.as_str()) {
            return None;
        }
        let text = value["error"].as_str()?.trim();
        if text.is_empty() {
            return None;
        }
        let clean = crate::redact(text).replace(['\r', '\n'], " ");
        let summary: String = clean.chars().take(240).collect();
        Some(summary)
    }

    fn clear_startup_error(plan: &Plan) {
        let _ = fs::remove_file(plan.app_home.join(STARTUP_ERROR_FILE));
    }

    fn install(plan: &Plan, cache: &Path, progress: &Progress, started: Instant) -> Result<(u32, &'static str, Option<String>), String> {
        progress.set(if plan.staging_dir.is_some() { "正在校验增量补丁和程序文件…" } else { "正在校验完整安装包…" });
        let verify_started = Instant::now();
        // Keep the verified file locked against writes/deletion until NSIS exits.
        let mut installer = fs::OpenOptions::new().read(true).share_mode(1).open(&plan.installer).map_err(|e| e.to_string())?;
        let mut digest = Sha256::new();
        let mut buffer = [0u8; 256 * 1024];
        if installer.metadata().map_err(|e| e.to_string())?.len() != plan.size { return Err("安装包大小校验失败".into()); }
        loop {
            let count = installer.read(&mut buffer).map_err(|e| e.to_string())?;
            if count == 0 { break; }
            digest.update(&buffer[..count]);
        }
        if format!("{:x}", digest.finalize()) != plan.sha256.to_lowercase() { return Err("安装包 SHA-256 校验失败".into()); }
        if let Some(stage) = &plan.staging_dir {
            crate::windows_delta::stage_path(&plan.target_dir,stage,&plan.token)?;
            crate::windows_delta::verify_prepared(&plan.installer,&plan.target_dir,stage,&plan.version)?;
        }
        log_stage(
            started,
            &format!("安装包校验完成（耗时 {:.1}s）", verify_started.elapsed().as_secs_f32()),
        );
        let directory = plan.app_home.join(RECOVERY_DIR);
        let _lock = Transaction::lock(&directory)?;
        if directory.join(JOURNAL_FILE).exists() { return Err("上次更新尚未完成恢复，请重新登录 Windows".into()); }
        let backup = plan.target_dir.with_file_name(format!(".electricity-toolbox-rollback-{}", plan.token));
        let failed = plan.target_dir.with_file_name(format!(".electricity-toolbox-failed-{}", plan.token));
        if backup.exists() || failed.exists() { return Err("更新恢复目录已存在".into()); }
        let mut transaction = Transaction::prepare(plan, cache, &directory)?;
        progress.set(if plan.staging_dir.is_some() { "正在切换到新版本…" } else { "正在安装新版本…" });
        let outcome = (|| -> Result<(u32, &'static str), String> {
            let apply_started = Instant::now();
            move_installation(&plan.target_dir, &backup).map_err(|e| format!("旧程序目录暂不能替换，未开始安装：{e}"))?;
            let target_text = plan.target_dir.to_str().ok_or("安装路径编码无效")?;
            if target_text.contains(['"', '\r', '\n']) { return Err("安装路径包含无效字符".into()); }
            // NSIS requires /D= to be last and unquoted, including when it has spaces.
            if let Some(stage) = &plan.staging_dir {
                move_installation(stage, &plan.target_dir).map_err(|e|format!("增量目录切换失败：{e}"))?;
                update_registered_version(plan)?;
            } else {
                crate::windows_delta::preserve_extras(&backup,&plan.target_dir)?;
                let mut installer = command(&plan.installer);
                installer.args(["/S", "/UPDATE"]).raw_arg(format!("/D={target_text}"));
                let mut child = crate::service_process::OwnedChild::spawn(
                    &mut installer, &std::sync::atomic::AtomicBool::new(false), false,
                ).map_err(|e| e.to_string())?;
                let status = child.child.wait().map_err(|e| e.to_string())?;
                if !status.success() { return Err(format!("Windows 安装程序退出码 {}", status.code().unwrap_or(-1))); }
            }
            log_stage(
                started,
                &format!("新版本文件替换完成（耗时 {:.1}s）", apply_started.elapsed().as_secs_f32()),
            );
            let manifest: Value = serde_json::from_slice(&fs::read(plan.target_dir.join("payload/manifest.json")).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
            if manifest["version"] != plan.version || !plan.target_dir.join("electricity-toolbox.exe").is_file() {
                return Err("安装后的版本或程序文件校验失败".into());
            }
            verify_runtime(&plan.target_dir, &manifest)?;
            progress.set("正在启动新版并同步工作区…");
            let mut healthy_child = None;
            let relaunched = if manifest["update_window_ready"] == true || matches!(manifest["layout"].as_u64(), Some(2 | 3)) {
                let event = progress.ready_name().ok_or("无法创建主窗口健康确认事件")?;
                let child = launch_healthy(plan, progress, event, started)?;
                let pid = child.id();
                healthy_child = Some(child);
                (pid, "spawn")
            } else {
                relaunch(plan, None)?
            };
            transaction.healthy = true;
            if let Err(error) = flush_user_registry().and_then(|_| transaction.persist(&directory)) {
                transaction.healthy = false;
                if let Some(mut child) = healthy_child { let _ = child.kill(); let _ = child.wait(); }
                return Err(error);
            }
            Ok(relaunched)
        })();
        let (pid, relaunched_by) = match outcome {
            Ok(value) => value,
            Err(error) => {
                log_stage(started, &format!("安装或健康检查失败，开始回滚：{error}"));
                transaction.complete(&directory).and_then(|_| Transaction::forget(&directory))
                    .map_err(|e| format!("{error}；恢复尚未完成，请重新登录 Windows：{e}"))?;
                log_stage(started, "旧程序与注册表回滚完成");
                return Err(format!("{error}；已恢复旧程序，配置和数据保留"));
            }
        };
        let cleanup = transaction.complete(&directory).and_then(|_| Transaction::forget(&directory))
            .err().map(|e| format!("旧版备份尚未清理：{e}"));
        Ok((pid, relaunched_by, cleanup))
    }

    fn launch_healthy(plan: &Plan, progress: &Progress, event: &str, started: Instant) -> Result<std::process::Child, String> {
        clear_startup_error(plan);
        let launch_started = Instant::now();
        let mut child = launch_command(plan.target_dir.join("electricity-toolbox.exe"), plan, Some(event))
            .spawn().map_err(|e| format!("新版启动失败：{e}"))?;
        let pid = child.id();
        log_stage(started, &format!("已启动新版主程序（PID {pid}），等待工作区同步和主窗口就绪"));
        let healthy = (|| {
            match progress.wait_for_window(pid) {
                WindowWait::Ready => {
                    log_stage(
                        started,
                        &format!("新版已确认主窗口就绪（启动耗时 {:.1}s）", launch_started.elapsed().as_secs_f32()),
                    );
                }
                WindowWait::Exited => {
                    let exit_code = {
                        let wait_deadline = Instant::now() + Duration::from_millis(200);
                        loop {
                            match child.try_wait() {
                                Ok(Some(status)) => break status.code(),
                                Ok(None) if Instant::now() < wait_deadline => thread::sleep(Duration::from_millis(10)),
                                _ => break None,
                            }
                        }
                    };
                    let detail = read_startup_error(plan);
                    clear_startup_error(plan);
                    let code_text = exit_code.map(|c| format!("（退出码 {c}）")).unwrap_or_default();
                    let message = match detail {
                        Some(summary) => format!("新版在确认就绪前退出{code_text}：{summary}"),
                        None => format!("新版未确认业务后台和主窗口就绪（进程提前退出{code_text}）"),
                    };
                    log_stage(
                        started,
                        &format!("等待就绪失败（耗时 {:.1}s）：{message}", launch_started.elapsed().as_secs_f32()),
                    );
                    return Err(message);
                }
                WindowWait::TimedOut => {
                    let detail = read_startup_error(plan);
                    clear_startup_error(plan);
                    let seconds = WINDOW_READY_TIMEOUT_MS / 1000;
                    let message = match detail {
                        Some(summary) => format!("新版等待主窗口就绪超时（{seconds} 秒），启动报错：{summary}"),
                        None => format!("新版未确认业务后台和主窗口就绪（等待超过 {seconds} 秒）"),
                    };
                    log_stage(started, &message);
                    return Err(message);
                }
                WindowWait::Unavailable => {
                    return Err("新版未确认业务后台和主窗口就绪".to_owned());
                }
            }
            let deadline = Instant::now() + Duration::from_secs(5);
            loop {
                if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                    let code_text = status.code().map(|c| format!("（退出码 {c}）")).unwrap_or_default();
                    let detail = read_startup_error(plan);
                    clear_startup_error(plan);
                    let message = match detail {
                        Some(summary) => format!("新版在启动健康观察期内退出{code_text}：{summary}"),
                        None => format!("新版在启动健康观察期内退出{code_text}"),
                    };
                    log_stage(started, &message);
                    return Err(message);
                }
                if Instant::now() >= deadline {
                    clear_startup_error(plan);
                    return Ok(());
                }
                thread::sleep(Duration::from_millis(50));
            }
        })();
        if let Err(error) = healthy {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
        Ok(child)
    }
    const RELAUNCH_ATTEMPTS: u32 = 3;
    const RELAUNCH_GRACE: Duration = Duration::from_millis(1500);
    fn launch_command(program: PathBuf, plan: &Plan, ready_event: Option<&str>) -> Command {
        let mut child = command(program);
        child.current_dir(&plan.target_dir).env("TOOLBOX_APP_HOME", &plan.app_home)
            .env_remove("TOOLBOX_WORKSPACE").env_remove("TOOLBOX_UPDATE_READY_EVENT");
        if let Some(name) = ready_event {
            child.env("TOOLBOX_UPDATE_READY_EVENT", name);
        }
        child
    }
    /// Start the installed version and prove it stayed up.
    ///
    /// Creating the process is not restarting the toolbox: a locked file or a
    /// payload that dies while loading leaves the user with no window at all,
    /// even though the update itself succeeded. Every attempt therefore waits
    /// out a startup grace period and only an early non-zero exit counts as a
    /// failed relaunch, so a transient antivirus lock is retried instead of
    /// rolling a verified installation back.
    fn relaunch(plan: &Plan, ready_event: Option<&str>) -> Result<(u32, &'static str), String> {
        let mut failures: Vec<String> = Vec::new();
        for attempt in 1..=RELAUNCH_ATTEMPTS {
            if attempt > 1 { thread::sleep(Duration::from_millis(400 * u64::from(attempt))); }
            match launch_command(plan.target_dir.join("electricity-toolbox.exe"), plan, ready_event).spawn() {
                Ok(mut child) => {
                    let pid = child.id();
                    let deadline = Instant::now() + RELAUNCH_GRACE;
                    loop {
                        match child.try_wait() {
                            // A clean exit means another instance already owns the
                            // single-instance lock; the toolbox is running.
                            Ok(Some(status)) if status.code() == Some(0) => return Ok((pid, "spawn")),
                            Ok(Some(status)) => {
                                failures.push(format!("第 {attempt} 次启动后立即退出（退出码 {}）", status.code().unwrap_or(-1)));
                                break;
                            }
                            Ok(None) if Instant::now() >= deadline => return Ok((pid, "spawn")),
                            Ok(None) => thread::sleep(Duration::from_millis(50)),
                            Err(error) => {
                                failures.push(format!("第 {attempt} 次无法确认启动状态：{error}"));
                                break;
                            }
                        }
                    }
                }
                Err(error) => failures.push(format!("第 {attempt} 次启动失败：{error}")),
            }
        }
        // Endpoint policies sometimes block a direct CreateProcess while still
        // allowing the shell to start the same file from the installation folder.
        // `start` reports success before the program runs, so the fallback only
        // counts when the process actually appears; otherwise the verified
        // installation is rolled back instead of leaving no window at all.
        let shell = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
            .join("System32/cmd.exe");
        let status = launch_command(shell, plan, ready_event).args(["/c", "start", ""])
            .arg(plan.target_dir.join("electricity-toolbox.exe")).status();
        let detail = failures.join("；");
        match status {
            Ok(status) if status.success() => {
                let deadline = Instant::now() + Duration::from_secs(3);
                while Instant::now() < deadline {
                    if app_running() { return Ok((0, "shell")); }
                    thread::sleep(Duration::from_millis(100));
                }
                Err(format!("{detail}；通过系统外壳启动后进程未出现"))
            }
            Ok(status) => Err(format!("{detail}；通过系统外壳启动失败（退出码 {}）", status.code().unwrap_or(-1))),
            Err(error) => Err(format!("{detail}；无法通过系统外壳启动：{error}")),
        }
    }
    fn app_running() -> bool {
        let tasklist = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
            .join("System32/tasklist.exe");
        command(tasklist).args(["/FI", "IMAGENAME eq electricity-toolbox.exe", "/NH"])
            .output().map(|output| String::from_utf8_lossy(&output.stdout)
                .to_ascii_lowercase().contains("electricity-toolbox.exe")).unwrap_or(false)
    }
    fn update_registered_version(plan:&Plan)->Result<(),String> {
        update_registered_version_key(plan,r"Software\Microsoft\Windows\CurrentVersion\Uninstall\电力工具箱")
    }
    fn update_registered_version_key(plan:&Plan,key:&str)->Result<(),String> {
        let wide=|s:&str|s.encode_utf16().chain(Some(0)).collect::<Vec<u16>>();
        let key=wide(key);
        let mut handle=std::ptr::null_mut();
        let status=unsafe{RegOpenKeyExW((-2147483647isize) as RawHandle,key.as_ptr(),0,0x20019|2,&mut handle)};
        if !registry_open_status(status)?{return Ok(());}
        struct Key(RawHandle);impl Drop for Key{fn drop(&mut self){unsafe{RegCloseKey(self.0);}}}
        let _key=Key(handle);let mut buffer=vec![0u16;32768];let mut size=(buffer.len()*2) as u32;let mut kind=0;
        let status=unsafe{RegQueryValueExW(handle,wide("InstallLocation").as_ptr(),std::ptr::null_mut(),&mut kind,buffer.as_mut_ptr() as *mut u8,&mut size)};
        if status==2{return Ok(());}
        if status!=0 || kind!=1 || size%2!=0 || size<2{return Err("卸载信息安装目录无效".into());}
        let text=String::from_utf16_lossy(&buffer[..size as usize/2]).trim_end_matches('\0').to_owned();
        // NSIS stores InstallLocation wrapped in quotes. A stale/foreign
        // installation key must not prevent a portable sibling update.
        let location=PathBuf::from(text.trim_matches('"'));
        if normalized(&location).ok()!=Some(normalized(&plan.target_dir)?){return Ok(());}
        let version=wide(&plan.version);
        let status=unsafe{RegSetValueExW(handle,wide("DisplayVersion").as_ptr(),0,1,version.as_ptr() as *const u8,(version.len()*2) as u32)};
        if status!=0{return Err(format!("无法更新 Windows 版本信息（{status}）"));}Ok(())
    }

    pub fn recover() -> Result<(), String> {
        let executable = std::env::current_exe().map_err(|e| e.to_string())?;
        let directory = executable.parent().ok_or("恢复目录无效")?;
        let _lock = Transaction::lock(directory)?;
        let journal = directory.join(JOURNAL_FILE);
        let bytes = match fs::read(&journal) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return set_recovery_start(directory, None),
            Err(error) => return Err(error.to_string()),
        };
        let transaction: Transaction = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
        let plan = &transaction.plan;
        if normalized(directory)? != normalized(&plan.app_home.join(RECOVERY_DIR))?
            || !plan.target_dir.is_absolute() || plan.target_dir.parent().is_none()
            || plan.app_home.starts_with(&plan.target_dir) || plan.token.is_empty()
            || !plan.token.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
            return Err("Windows 更新恢复记录无效".into());
        }
        transaction.complete(directory)?;
        let value = if transaction.healthy {
            json!({"state":"succeeded","version":plan.version})
        } else {
            json!({"state":"failed","version":plan.version,"error":"已从中断的更新恢复旧程序，配置和数据保留"})
        };
        if transaction.cache.is_dir() {
            report(&transaction.cache, plan, value)?;
        } else {
            atomic_json(&plan.app_home.join("state/windows-update.json"), &value)?;
        }
        Transaction::forget(directory)?;
        if !transaction.healthy {
            relaunch(plan, None)?;
        }
        Ok(())
    }

    pub fn run(path: &Path) -> Result<(), String> {
        // Python redirects this detached helper's stderr to helper.log. Windows
        // can inherit that handle even when Command replaces the child's stdio.
        // Keep the helper's streams usable, but prevent installer/relaunch leaks.
        for kind in [-10i32, -11, -12] {
            let handle = unsafe { GetStdHandle(kind as u32) };
            if !handle.is_null() && handle as isize != -1
                && unsafe { SetHandleInformation(handle, 1, 0) } == 0 {
                return Err(format!("无法隔离更新助手的日志句柄：{}", std::io::Error::last_os_error()));
            }
        }
        let started = Instant::now();
        let cache = path.parent().ok_or("更新计划路径无效")?.canonicalize().map_err(|e| e.to_string())?;
        let plan: Plan = serde_json::from_slice(&fs::read(path).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
        let handles = validate(&plan, &cache)?;
        if plan.app_home.join(RECOVERY_DIR).join(JOURNAL_FILE).exists() {
            return Err("上次更新尚未完成恢复，请重新登录 Windows".into());
        }
        log_stage(
            started,
            &format!(
                "计划校验通过：目标版本 {}（模式 {}）",
                plan.version,
                if plan.is_delta() { "delta" } else { "full" }
            ),
        );
        report(&cache, &plan, json!({"state":"ready","version":plan.version}))?;
        let mut exited = false;
        let outcome = (|| -> Result<(u32, &'static str, Option<String>), String> {
            let deadline = Instant::now() + Duration::from_secs(30);
            loop {
                match decision(&cache, &plan).as_deref() {
                    Some("commit") => break,
                    Some("abort") => return Err("已取消更新".into()),
                    _ if Instant::now() >= deadline => return Err("更新提交超时，未替换程序".into()),
                    _ => thread::sleep(Duration::from_millis(20)),
                }
            }
            log_stage(started, "已收到提交指令，等待旧进程退出");
            let progress = Progress::start(&plan.token);
            let deadline = Instant::now() + Duration::from_millis(plan.wait_timeout_ms);
            loop {
                if decision(&cache, &plan).as_deref() == Some("abort") { return Err("已取消更新".into()); }
                if handles.iter().map(Handle::exited).collect::<Result<Vec<_>,_>>()?.iter().all(|done| *done) { exited = true; break; }
                if Instant::now() >= deadline { return Err("旧程序尚未完全退出，未替换程序".into()); }
                thread::sleep(Duration::from_millis(20));
            }
            log_stage(started, "旧进程已全部退出，开始执行更新");
            report(&cache, &plan, json!({"state":"installing","version":plan.version}))?;
            install(&plan, &cache, &progress, started)
        })();
        match outcome {
            Ok((pid, relaunched_by, warning)) => {
                log_stage(started, &format!("更新成功（新进程 PID {pid}，方式 {relaunched_by}）"));
                report(&cache, &plan, json!({"state":"succeeded","version":plan.version,"relaunch_pid":pid,
                    "relaunch_via":relaunched_by,"cleanup_warning":warning}))
            }
            Err(error) => {
                let aborted = error == "已取消更新";
                if let Some(stage)=&plan.staging_dir {
                    if stage.exists() && crate::windows_delta::stage_path(&plan.target_dir,stage,&plan.token).is_ok(){let _=crate::windows_delta::cleanup(stage);}
                }
                report(&cache, &plan, json!({"state":if aborted {"aborted"} else {"failed"},"version":plan.version,"error":error}))?;
                if exited && !aborted && plan.target_dir.join("electricity-toolbox.exe").is_file() { let _ = relaunch(&plan, None); }
                if aborted { Ok(()) } else { Err(error) }
            }
        }
    }
}

pub fn run(path: &std::path::Path) -> Result<(), String> {
    #[cfg(windows)] { implementation::run(path) }
    #[cfg(not(windows))] { let _ = path; Err("Windows 安装助手仅适用于 Windows".into()) }
}

#[cfg(windows)]
pub fn recover() -> Result<(), String> {
    implementation::recover()
}
