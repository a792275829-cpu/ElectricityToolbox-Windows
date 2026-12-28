//! Build a disposable sibling tree. No archive paths are ever unpacked directly.
use super::*;
use crate::update_client::{
    cancelled,
    release::{number, Patch},
};
use lzma_rust2::XzReader;
use std::{
    fs::File,
    io::{self, Error, Seek, Write},
    os::windows::fs::OpenOptionsExt,
    sync::atomic::AtomicBool,
};
type Inventory = BTreeMap<String, Entry>;
const LIMIT: u64 = 32 << 20;
const HELPER: &str = "payload/app/电力工具箱/bin/toolbox-service.exe";

pub(crate) struct Stage {
    pub path: PathBuf,
    pub token: String,
    pub helper_hash: String,
    pub plan_hash: String,
    owned: bool,
}
impl Stage {
    pub fn hand_off(&mut self) {
        self.owned = false
    }
}
impl Drop for Stage {
    fn drop(&mut self) {
        if self.owned {
            let _ = cleanup(&self.path);
        }
    }
}

fn inventory(root: &Path, cancel: &AtomicBool) -> Result<Inventory, String> {
    let tree = collect(root)?;
    let items = entries_checked(root, &tree, true, &|| cancelled(cancel))?;
    validate(&items)?;
    Ok(items)
}
fn clone_tree(root: &Path, stage: &Path, cancel: &AtomicBool) -> Result<(), String> {
    for (source, _) in collect(root)?.into_iter().skip(1) {
        cancelled(cancel)?;
        let dest = stage.join(source.strip_prefix(root).map_err(|_| "暂存路径越界")?);
        if plain(&source)?.is_dir() {
            fs::create_dir(dest).map_err(|e| e.to_string())?;
        } else if fs::hard_link(&source, &dest).is_err() {
            let mut src = File::open(source).map_err(|e| e.to_string())?;
            let mut dst = File::create_new(dest).map_err(|e| e.to_string())?;
            transfer(&mut src, &mut dst, cancel).map_err(|e| e.to_string())?;
        }
    }
    Ok(())
}
fn transfer(src: &mut impl Read, dst: &mut impl Write, cancel: &AtomicBool) -> io::Result<u64> {
    let mut buf = vec![0; 256 << 10];
    let mut count = 0;
    loop {
        cancelled(cancel).map_err(Error::other)?;
        let n = src.read(&mut buf)?;
        if n == 0 {
            return Ok(count);
        }
        dst.write_all(&buf[..n])?;
        count += n as u64;
    }
}
fn allowed_extra(name: &str, item: &Entry, current: &Inventory, expected: &Inventory) -> bool {
    let Some((parent, leaf)) = name.rsplit_once('/') else {
        return false;
    };
    if !name.starts_with("payload/") {
        return false;
    }
    if item == &Entry::Dir {
        if expected.get(parent) != Some(&Entry::Dir) {
            return false;
        }
        if leaf == "__pycache__" {
            return true;
        }
        let parts: Vec<_> = name.split('/').collect();
        let prefix = format!("{name}/");
        return matches!(parts.as_slice(),["payload","runtime","ms-playwright",browser,chrome,"locales"]
            if browser.starts_with("chromium") && chrome.starts_with("chrome-"))
            && !current
                .range(prefix.clone()..)
                .next()
                .is_some_and(|(key, _)| key.starts_with(&prefix));
    }
    let Some(dir) = parent.strip_suffix("/__pycache__") else {
        return false;
    };
    static BYTECODE: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"^(.+)\.cpython-[0-9]+(?:\.opt-[12])?\.pyc$").unwrap()
    });
    BYTECODE.captures(leaf).is_some_and(|m| {
        matches!(
            expected.get(&format!("{dir}/{}.py", &m[1])),
            Some(Entry::File { .. })
        )
    })
}
fn reshape(
    stage: &Path,
    current: &Inventory,
    manifest: &Prepared,
    cancel: &AtomicBool,
) -> io::Result<()> {
    let expected = &manifest.before;
    if expected.iter().any(|(n, e)| current.get(n) != Some(e))
        || current
            .iter()
            .any(|(n, e)| !expected.contains_key(n) && !allowed_extra(n, e, current, expected))
    {
        return Err(Error::other("旧版程序文件已变化"));
    }
    // Reverse lexical order removes children before parents, including file/dir swaps.
    for (name, item) in current.iter().rev() {
        cancelled(cancel).map_err(Error::other)?;
        if manifest.after.get(name) == Some(item) {
            continue;
        }
        let path = stage.join(name);
        if item == &Entry::Dir {
            fs::remove_dir(path)?
        } else {
            fs::remove_file(path)?
        }
    }
    for (name, item) in &manifest.after {
        if item == &Entry::Dir && current.get(name) != Some(item) {
            fs::create_dir(stage.join(name))?
        }
    }
    Ok(())
}
fn apply(
    stage: &Path,
    path: &Path,
    edge: &Patch,
    current: &Inventory,
    cancel: &AtomicBool,
) -> io::Result<Inventory> {
    let bad = || Error::other("Windows 补丁文件集合、内容或版本不匹配");
    // Hold a deny-write handle from the second digest check through decompression.
    let mut file = File::options().read(true).share_mode(1).open(path)?;
    let mut hash = Sha256::new();
    if transfer(&mut file, &mut hash, cancel)? != edge.file.size
        || format!("{:x}", hash.finalize()) != edge.file.hash()
    {
        return Err(bad());
    }
    file.rewind()?;
    let decoder = XzReader::new_mem_limit(io::BufReader::new(file), false, 128 * 1024);
    let mut archive = tar::Archive::new(decoder);
    let mut entries = archive.entries()?.raw(true);
    let mut first = entries.next().ok_or_else(bad)??;
    if first.path_bytes().as_ref() != b"manifest.json"
        || !first.header().entry_type().is_file()
        || first.size() > LIMIT
    {
        return Err(bad());
    }
    let mut raw = Vec::new();
    transfer(&mut first, &mut raw, cancel)?;
    let manifest: Prepared = serde_json::from_slice(&raw)?;
    if manifest.format != 1
        || manifest.platform != "windows-x64"
        || manifest.base != edge.base
        || manifest.target != edge.target
        || version(stage).map_err(Error::other)? != edge.base
    {
        return Err(bad());
    }
    validate(&manifest.before).map_err(Error::other)?;
    validate(&manifest.after).map_err(Error::other)?;
    reshape(stage, current, &manifest, cancel)?;
    let mut wanted: BTreeMap<_, _> = manifest
        .after
        .iter()
        .filter_map(|(name, item)| match item {
            Entry::File { size, .. } if manifest.before.get(name) != Some(item) => {
                Some((format!("files/{name}"), (*size, name)))
            }
            _ => None,
        })
        .collect();
    // Python tarfile emits PAX local records for Unicode paths and fractional mtimes.
    // Bound them independently and ignore all filesystem attributes.
    let mut pax = None;
    for entry in entries {
        cancelled(cancel).map_err(Error::other)?;
        let mut entry = entry?;
        let kind = entry.header().entry_type();
        if kind.is_pax_local_extensions() {
            if pax.is_some() || entry.size() > 128 << 10 || wanted.is_empty() {
                return Err(bad());
            }
            let mut data = Vec::new();
            entry.read_to_end(&mut data)?;
            let mut path = None;
            for pair in tar::PaxExtensions::new(&data) {
                let pair = pair?;
                match pair.key_bytes() {
                    b"path" if path.is_none() => {
                        path = Some(pair.value().map_err(|_| bad())?.to_owned())
                    }
                    b"mtime" | b"uid" | b"gid" | b"uname" | b"gname" | b"atime" | b"ctime" => (),
                    _ => return Err(bad()),
                }
            }
            pax = Some(path);
            continue;
        }
        if !kind.is_file() {
            return Err(bad());
        }
        let key = match pax.take().flatten() {
            Some(name) => name,
            None => String::from_utf8(entry.path_bytes().into_owned()).map_err(|_| bad())?,
        };
        let (size, name) = wanted.remove(&key).ok_or_else(bad)?;
        if size != entry.size() {
            return Err(bad());
        }
        // Never truncate an existing hard link. The output path comes from the validated inventory.
        let mut out = File::create_new(stage.join(name))?;
        if transfer(&mut entry, &mut out, cancel)? != size {
            return Err(bad());
        }
    }
    if !wanted.is_empty() || pax.is_some() {
        return Err(bad());
    }
    drop(first);
    let mut tail = Vec::new();
    archive.into_inner().take(10241).read_to_end(&mut tail)?;
    if tail.len() > 10240 || tail.iter().any(|b| *b != 0) {
        return Err(bad());
    }
    if inventory(stage, cancel).map_err(Error::other)? != manifest.after
        || version(stage).map_err(Error::other)? != edge.target
    {
        return Err(bad());
    }
    Ok(manifest.after)
}

pub(crate) fn prepare(
    root: &Path,
    work: &Path,
    patches: &[Patch],
    base: &str,
    target: &str,
    cancel: &AtomicBool,
    mut progress: impl FnMut(f64),
) -> Result<Stage, String> {
    cancelled(cancel)?;
    plain(root)?;
    if patches.is_empty() || patches.len() > 16 || version(root)? != base {
        return Err("增量基准版本不匹配".into());
    }
    let token = uuid::Uuid::new_v4().to_string();
    let path = root.with_file_name(format!(".electricity-toolbox-stage-{token}"));
    fs::create_dir(&path).map_err(|e| e.to_string())?;
    let mut stage = Stage {
        path,
        token,
        helper_hash: String::new(),
        plan_hash: String::new(),
        owned: true,
    };
    progress(0.);
    let before = inventory(root, cancel)?;
    clone_tree(root, &stage.path, cancel)?;
    progress(0.2);
    let mut current = base;
    let mut after = before.clone();
    for (i, edge) in patches.iter().enumerate() {
        if edge.base != current || number(&edge.target)? <= number(current)? {
            return Err("增量路径不连续".into());
        }
        after = apply(
            &stage.path,
            &work.join(&edge.file.name),
            edge,
            &after,
            cancel,
        )
        .map_err(|e| e.to_string())?;
        current = &edge.target;
        progress(0.2 + 0.8 * (i + 1) as f64 / patches.len() as f64);
    }
    if current != target {
        return Err("增量目标版本不匹配".into());
    }
    let Some(Entry::File { sha256, .. }) = after.get(HELPER) else {
        return Err("补丁缺少更新助手".into());
    };
    stage.helper_hash = sha256.clone();
    let plan = Prepared {
        format: 1,
        platform: "windows-x64".into(),
        base: base.into(),
        target: target.into(),
        before,
        after,
    };
    let raw = serde_json::to_vec(&plan).map_err(|e| e.to_string())?;
    if raw.len() as u64 > LIMIT {
        return Err("增量清单过大".into());
    }
    stage.plan_hash = format!("{:x}", Sha256::digest(&raw));
    fs::write(work.join("delta-plan.json"), raw).map_err(|e| e.to_string())?;
    cancelled(cancel)?;
    Ok(stage)
}
