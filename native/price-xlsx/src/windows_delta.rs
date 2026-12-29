//! Independent validation of prepared Windows updates before directory replacement.
#![cfg(windows)]
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet},
    fs,
    io::Read,
    os::windows::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, AtomicUsize, Ordering},
    thread,
};

mod stage;
pub(crate) use stage::{prepare, Stage};
#[derive(Deserialize, serde::Serialize, PartialEq, Debug, Clone)]
#[serde(tag="type", rename_all="lowercase", deny_unknown_fields)]
enum Entry { Dir, File { size: u64, sha256: String } }
#[derive(Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct Prepared { format: u32, platform: String, base: String, target: String,
    before: BTreeMap<String,Entry>, after: BTreeMap<String,Entry> }
#[link(name="normaliz")]
unsafe extern "system" { fn NormalizeString(form:i32, source:*const u16, length:i32, output:*mut u16, capacity:i32)->i32; }
pub(crate) fn collision_key(name:&str)->Result<String,String> {
    let source:Vec<u16>=name.encode_utf16().collect();
    let length=unsafe{NormalizeString(1,source.as_ptr(),source.len() as i32,std::ptr::null_mut(),0)};
    if length<=0{return Err("Windows 文件名规范化失败".into());}
    let mut output=vec![0u16;length as usize];
    let length=unsafe{NormalizeString(1,source.as_ptr(),source.len() as i32,output.as_mut_ptr(),length)};
    if length<=0{return Err("Windows 文件名规范化失败".into());}
    Ok(String::from_utf16(&output[..length as usize]).map_err(|e|e.to_string())?.to_uppercase())
}
pub(crate) fn valid_name(name:&str)->bool {
    !name.is_empty() && name.encode_utf16().count()<=32760 && name.split('/').all(|part|{
        let device=part.split('.').next().unwrap_or("").trim_end_matches(' ').to_uppercase();
        let reserved=matches!(device.as_str(),"CON"|"PRN"|"AUX"|"NUL") ||
            ((device.starts_with("COM") || device.starts_with("LPT")) && device.chars().count()==4 && matches!(device.chars().nth(3),Some('1'..='9'|'¹'|'²'|'³')));
        !part.is_empty() && part!="." && part!=".." && !part.ends_with([' ','.']) && !reserved &&
            !part.chars().any(|c|c<' ' || "\\<>:\"|?*".contains(c))
    })
}
pub fn plain(path:&Path)->Result<fs::Metadata,String> {
    let info=fs::symlink_metadata(path).map_err(|e|e.to_string())?;
    if info.file_attributes()&0x400!=0 || !(info.is_file() || info.is_dir()) {return Err("Windows 更新目录包含链接或特殊文件".into());}
    Ok(info)
}
fn managed(name:&str)->bool {matches!(name,"electricity-toolbox.exe"|"webview2loader.dll"|"uninstall.exe"|"payload") || name.starts_with("payload/")}
fn validate(entries:&BTreeMap<String,Entry>)->Result<(),String> {
    if entries.is_empty() || entries.len()>100_000{return Err("Windows 文件清单大小无效".into());}
    let mut keys=HashSet::new();let mut total=0u64;
    for (name,item) in entries {
        if !valid_name(name) || !managed(name) || !keys.insert(collision_key(name)?) {return Err("Windows 文件清单路径无效或重复".into());}
        if let Entry::File{size,sha256}=item {
            if *size>2*1024u64.pow(3) || sha256.len()!=64 || !sha256.bytes().all(|c|c.is_ascii_digit() || (b'a'..=b'f').contains(&c)){return Err("Windows 文件摘要无效".into());}
            total=total.checked_add(*size).ok_or("Windows 文件大小溢出")?;
        }
        let mut parent=Path::new(name).parent();
        while let Some(path)=parent {
            if path.as_os_str().is_empty(){break;}
            let text=path.to_string_lossy().replace('\\',"/");
            if !matches!(entries.get(&text),Some(Entry::Dir)){return Err("Windows 父目录清单无效".into());}
            parent=path.parent();
        }
    }
    if total>12*1024u64.pow(3) || !matches!(entries.get("payload"),Some(Entry::Dir)) ||
        !matches!(entries.get("payload/manifest.json"),Some(Entry::File{..})) ||
        !matches!(entries.get("electricity-toolbox.exe"),Some(Entry::File{..})) {return Err("Windows 文件清单缺少程序或体积超限".into());}
    Ok(())
}
#[cfg(test)]
fn hash(path:&Path)->Result<String,String> {
    hash_checked(path, &|| Ok(()))
}
fn hash_checked(path:&Path,check:&(dyn Fn()->Result<(),String>+Sync))->Result<String,String> {
    let mut file=fs::File::open(path).map_err(|e|e.to_string())?;
    let mut digest=Sha256::new();let mut buffer=[0u8;256*1024];
    loop{check()?;let n=file.read(&mut buffer).map_err(|e|e.to_string())?;if n==0{break;}digest.update(&buffer[..n]);}
    Ok(format!("{:x}",digest.finalize()))
}
fn collect(root:&Path)->Result<Vec<(PathBuf,fs::Metadata)>,String> {
    fn visit(path:&Path,out:&mut Vec<(PathBuf,fs::Metadata)>,count:&mut usize)->Result<(),String>{
        *count+=1;if *count>100_000{return Err("Windows 程序目录文件过多".into());}
        let info=plain(path)?;
        let is_dir=info.is_dir();
        out.push((path.to_path_buf(),info));
        if is_dir{for child in fs::read_dir(path).map_err(|e|e.to_string())?{
            let child=child.map_err(|e|e.to_string())?;
            if !valid_name(&child.file_name().to_string_lossy()){return Err("Windows 程序目录包含不安全文件名".into());}
            visit(&child.path(),out,count)?;
        }}Ok(())
    }
    let mut out=Vec::new();visit(root,&mut out,&mut 0)?;Ok(out)
}
fn entries(root:&Path,tree:&[(PathBuf,fs::Metadata)],managed_only:bool)->Result<BTreeMap<String,Entry>,String> {
    entries_checked(root,tree,managed_only,&|| Ok(()))
}
fn entries_checked(root:&Path,tree:&[(PathBuf,fs::Metadata)],managed_only:bool,check:&(dyn Fn()->Result<(),String>+Sync))->Result<BTreeMap<String,Entry>,String> {
    let mut result=BTreeMap::new();
    let mut files:Vec<(String,&Path)>=Vec::new();
    let mut total_count=0usize;
    for (path,collected) in tree {
        check()?;
        let name=match path.strip_prefix(root){Ok(relative)=>relative.to_string_lossy().replace('\\',"/"),Err(_)=>continue};
        if name.is_empty(){continue;}
        let top=name.split('/').next().unwrap_or("");
        let belongs=if managed_only{matches!(top,"electricity-toolbox.exe"|"uninstall.exe"|"payload")}
            else{!managed(&top.to_lowercase())};
        if !belongs{continue;}
        if !valid_name(&name)||total_count>=100_000{return Err("Windows 程序目录无效".into());}
        total_count+=1;
        if collected.is_dir() {
            // 与原 walk 一致：重新 symlink_metadata 复检，保留收集后被替换成链接/特殊文件时的拒绝能力。
            let info=plain(path)?;
            if info.is_dir() {
                result.insert(name,Entry::Dir);
            } else {
                files.push((name,path.as_path()));
            }
        } else {
            files.push((name,path.as_path()));
        }
    }
    if files.len()<=1 {
        for (name,path) in files {
            check()?;
            let info=plain(path)?;
            if info.is_dir() {
                result.insert(name,Entry::Dir);
            } else {
                if info.len()>2*1024u64.pow(3){return Err("Windows 程序文件过大".into());}
                result.insert(name,Entry::File{size:info.len(),sha256:hash_checked(path,check)?});
            }
        }
        return Ok(result);
    }
    let workers=thread::available_parallelism().map(usize::from).unwrap_or(4).clamp(2,8).min(files.len());
    let next_index=AtomicUsize::new(0);
    let aborted=AtomicBool::new(false);
    let chunks:Vec<Result<Vec<(String,Entry)>,String>>=thread::scope(|scope|{
        let mut handles=Vec::with_capacity(workers);
        for _ in 0..workers {
            let files_ref=&files;
            let next_ref=&next_index;
            let aborted_ref=&aborted;
            handles.push(scope.spawn(move || -> Result<Vec<(String,Entry)>,String> {
                let mut local=Vec::new();
                loop {
                    if aborted_ref.load(Ordering::Relaxed) {
                        return Ok(local);
                    }
                    let idx=next_ref.fetch_add(1,Ordering::Relaxed);
                    let Some((name,path))=files_ref.get(idx) else { break; };
                    if let Err(err)=check() {
                        aborted_ref.store(true,Ordering::Relaxed);
                        return Err(err);
                    }
                    let info=match plain(path) {
                        Ok(info)=>info,
                        Err(err)=>{aborted_ref.store(true,Ordering::Relaxed);return Err(err);}
                    };
                    let item=if info.is_dir() {
                        Entry::Dir
                    } else {
                        if info.len()>2*1024u64.pow(3) {
                            aborted_ref.store(true,Ordering::Relaxed);
                            return Err("Windows 程序文件过大".into());
                        }
                        let worker_check=|| -> Result<(),String> {
                            if aborted_ref.load(Ordering::Relaxed) {
                                return Err("并行校验已中止".into());
                            }
                            check()
                        };
                        let sha256=match hash_checked(path,&worker_check) {
                            Ok(digest)=>digest,
                            Err(err)=>{aborted_ref.store(true,Ordering::Relaxed);return Err(err);}
                        };
                        Entry::File{size:info.len(),sha256}
                    };
                    local.push((name.clone(),item));
                }
                Ok(local)
            }));
        }
        handles.into_iter().map(|h|h.join().map_err(|_|"Windows 文件并行校验线程异常".to_owned())?).collect()
    });
    let mut first_err:Option<String>=None;
    for chunk in chunks {
        match chunk {
            Ok(pairs)=>{
                for (name,item) in pairs {
                    result.insert(name,item);
                }
            }
            Err(err)=>{
                if first_err.is_none() || err!="并行校验已中止" {
                    if first_err.as_deref()==Some("并行校验已中止") || first_err.is_none() {
                        first_err=Some(err);
                    }
                }
            }
        }
    }
    if let Some(err)=first_err {
        return Err(err);
    }
    Ok(result)
}
fn verify(root:&Path,expected:&BTreeMap<String,Entry>)->Result<Vec<(PathBuf,fs::Metadata)>,String> {
    // WebView2Loader.dll is not managed: a real installation contains it while a silent
    // baseline install (/S /UPDATE) does not, so it must never decide the comparison.
    let tree=collect(root)?;validate(expected)?;
    let actual=entries(root,&tree,true)?;
    if &actual!=expected{return Err("Windows 增量程序文件校验失败，请改用完整安装包".into());}
    Ok(tree)
}
fn version(root:&Path)->Result<String,String> {
    let value:serde_json::Value=serde_json::from_slice(&fs::read(root.join("payload/manifest.json")).map_err(|e|e.to_string())?).map_err(|e|e.to_string())?;
    value["version"].as_str().map(str::to_owned).ok_or("Windows 程序版本无效".into())
}
pub fn stage_path(root:&Path,stage:&Path,token:&str)->Result<PathBuf,String> {
    if !stage.is_absolute() || stage.file_name().and_then(|s|s.to_str())!=Some(&format!(".electricity-toolbox-stage-{token}")) ||
        stage.parent().ok_or("Windows 暂存目录无效")?.canonicalize().map_err(|e|e.to_string())?!=root.parent().ok_or("Windows 安装目录无效")?.canonicalize().map_err(|e|e.to_string())? {
        return Err("Windows 增量暂存目录不属于本次更新".into());
    }
    plain(stage)?;stage.canonicalize().map_err(|e|e.to_string())
}
pub fn verify_prepared(metadata:&Path,root:&Path,stage:&Path,target:&str)->Result<(),String> {
    if plain(metadata)?.len()>32*1024*1024{return Err("Windows 增量清单过大".into());}
    let prepared:Prepared=serde_json::from_slice(&fs::read(metadata).map_err(|e|e.to_string())?).map_err(|e|e.to_string())?;
    if prepared.format!=1 || prepared.platform!="windows-x64" || prepared.target!=target || prepared.base!=version(root)? || prepared.target!=version(stage)? {
        return Err("Windows 增量版本或平台不匹配".into());
    }
    let root_tree=verify(root,&prepared.before)?;
    let stage_tree=verify(stage,&prepared.after)?;
    if entries(root,&root_tree,false)?!=entries(stage,&stage_tree,false)?{return Err("本地附加文件在准备更新后发生变化，已保留旧程序，请重试".into());}Ok(())
}
fn extras(root:&Path)->Result<BTreeMap<String,Entry>,String> {
    let mut tree=Vec::new();
    for child in fs::read_dir(root).map_err(|e|e.to_string())?{
        let child=child.map_err(|e|e.to_string())?;
        if !managed(&child.file_name().to_string_lossy().to_lowercase()){
            tree.extend(collect(&child.path())?);
        }
    }
    entries(root,&tree,false)
}
pub fn preserve_extras(old:&Path,new:&Path)->Result<(),String> {
    let entries=extras(old)?;
    fs::create_dir(new).map_err(|e|e.to_string())?;
    // The newly generated uninstaller belongs to the new NSIS package.
    let mut rows:Vec<_>=entries.iter().collect();rows.sort_by_key(|(name,_)|(name.matches('/').count(),*name));
    for (name,item) in rows {
        if name.eq_ignore_ascii_case("uninstall.exe"){continue;}
        let target=new.join(name);
        match item {
            Entry::Dir=>fs::create_dir(&target).map_err(|e|e.to_string())?,
            Entry::File{..}=>{fs::copy(old.join(name),target).map_err(|e|e.to_string())?;}
        }
    }Ok(())
}
pub fn cleanup(stage:&Path)->Result<(),String> {
    // First inspect every entry; never recursively follow a junction introduced later.
    fn check(path:&Path)->Result<(),String>{if plain(path)?.is_dir(){for child in fs::read_dir(path).map_err(|e|e.to_string())?{check(&child.map_err(|e|e.to_string())?.path())?;}}Ok(())}
    if stage.try_exists().map_err(|e|e.to_string())?{check(stage)?;fs::remove_dir_all(stage).map_err(|e|e.to_string())?;}Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parallel_entries_match_single_file_hash_and_honor_cancel() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        fs::create_dir_all(root.join("payload/app")).unwrap();
        fs::write(root.join("electricity-toolbox.exe"), b"exe-header").unwrap();
        for i in 0..48 {
            let data = vec![(i as u8).wrapping_mul(37); 4096 + i * 17];
            fs::write(root.join(format!("payload/app/f_{i:02}.bin")), data).unwrap();
        }
        let tree = collect(root).unwrap();
        let actual = entries(root, &tree, true).unwrap();
        assert_eq!(actual.len(), 51); // payload, payload/app, exe, 48 files
        for i in 0..48 {
            let rel = format!("payload/app/f_{i:02}.bin");
            let expected = hash(&root.join(&rel)).unwrap();
            assert_eq!(
                actual.get(&rel),
                Some(&Entry::File {
                    size: (4096 + i * 17) as u64,
                    sha256: expected,
                })
            );
        }
        let cancelled = AtomicBool::new(true);
        let err = entries_checked(root, &tree, true, &|| {
            if cancelled.load(Ordering::Relaxed) {
                Err("已取消".into())
            } else {
                Ok(())
            }
        })
        .unwrap_err();
        assert_eq!(err, "已取消");
    }

    #[test]
    #[ignore]
    fn bench_parallel_vs_sequential_sha256_80mb() {
        use std::time::Instant;
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        fs::create_dir_all(root.join("payload/runtime")).unwrap();
        fs::write(root.join("electricity-toolbox.exe"), vec![0x5Au8; 512 * 1024]).unwrap();
        for i in 0..160usize {
            let mut data = vec![(i as u8).wrapping_mul(29); 512 * 1024];
            data[0] = (i & 0xff) as u8;
            data[1] = (i >> 8) as u8;
            fs::write(root.join(format!("payload/runtime/chunk_{i:03}.bin")), data).unwrap();
        }
        let tree = collect(root).unwrap();
        let seq = || -> BTreeMap<String, Entry> {
            let mut out = BTreeMap::new();
            for (path, _) in &tree {
                let Ok(rel) = path.strip_prefix(root) else { continue };
                let name = rel.to_string_lossy().replace('\\', "/");
                if name.is_empty() { continue; }
                let info = plain(path).unwrap();
                let item = if info.is_dir() {
                    Entry::Dir
                } else {
                    Entry::File { size: info.len(), sha256: hash(path).unwrap() }
                };
                out.insert(name, item);
            }
            out
        };
        let mut before = Vec::new();
        let mut after = Vec::new();
        for r in 0..5 {
            if r % 2 == 0 {
                let t0 = Instant::now();
                let b = seq();
                before.push(t0.elapsed().as_secs_f64() * 1000.0);
                let t1 = Instant::now();
                let a = entries(root, &tree, true).unwrap();
                after.push(t1.elapsed().as_secs_f64() * 1000.0);
                assert_eq!(a, b);
            } else {
                let t1 = Instant::now();
                let a = entries(root, &tree, true).unwrap();
                after.push(t1.elapsed().as_secs_f64() * 1000.0);
                let t0 = Instant::now();
                let b = seq();
                before.push(t0.elapsed().as_secs_f64() * 1000.0);
                assert_eq!(a, b);
            }
        }
        let mut sb = before.clone();
        let mut sa = after.clone();
        sb.sort_by(f64::total_cmp);
        sa.sort_by(f64::total_cmp);
        println!(
            "windows_delta_sha256_160x512k: before_ms={:.2} after_ms={:.2} speedup={:.2}x before={:?} after={:?}",
            sb[2], sa[2], sb[2] / sa[2], before, after
        );
    }
}
