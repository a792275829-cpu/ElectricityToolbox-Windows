use super::*;
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    net::TcpListener,
    sync::mpsc,
    time::Instant,
};
use tempfile::{tempdir, TempDir};

#[test]
fn staging_failure_rechecks_release_then_verifies_full_before_handoff() {
    let fixture = Fixture::new();
    let server = Server::new(vec![
        reply(200, "", &delta_metadata()),
        reply(200, "", &index().to_string()),
        reply(200, "", "ab"),
        reply(200, "", "c"),
        reply(200, "", &delta_metadata()),
        reply(200, "", &full()),
    ]);
    fs::write(fixture.root.path().join("electricity-toolbox.exe"), "base").unwrap();
    let attempt = Attempt {
        files: fixture.files(&server.net),
        home: fixture.home.path(),
        root: fixture.root.path(),
        current: "1.0",
    };
    let package = run(&fixture.cancel, attempt.package("v1.2", |_, _| {})).unwrap();
    assert!(package.reason.is_some() && package.stage.is_none());
    assert!(attempt
        .home
        .join("state/windows-update-fallback.json")
        .is_file());
    for engine in ["rust", "python"] {
        let ping = json!({"pid":20,"engine":engine,"protocol":3});
        let plan = attempt.plan(&package, 10, &ping, "v1.2").unwrap();
        assert_eq!(plan["schema"], 3);
        assert_eq!(plan["version"], "1.2");
        assert_eq!(plan["processes"][0]["role"], "host");
        assert_eq!(plan["processes"][1]["role"], "service");
        assert!(plan["processes"][1]["path"]
            .as_str()
            .unwrap()
            .ends_with(if engine == "python" {
                "python.exe"
            } else {
                "toolbox-service.exe"
            }));
        assert!(attempt.plan(&package, 20, &ping, "v1.2").is_err());
    }
    let ping = json!({"pid":20,"engine":"rust","protocol":3});
    fs::write(
        attempt.files.work.join(&package.asset.name),
        "z".repeat(full().len()),
    )
    .unwrap();
    assert!(attempt.plan(&package, 10, &ping, "v1.2").is_err());
    assert_eq!(server.finish().len(), 6);
}

// Exercise the actual release producer (Python tarfile/PAX + XZ) against the Rust reader.
#[test]
fn published_patch_chain_keeps_live_installation_immutable_and_validates_plan() {
    let fixture = Fixture::new();
    let root = fixture.root.path();
    let work = fixture.work.path();
    let repo = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    let python = repo.join(".venv/Scripts/python.exe");
    let output=std::process::Command::new(if python.is_file(){python}else{PathBuf::from("python.exe")})
        .current_dir(repo.join("desktop/python")).args(["-B","-X","utf8","-c",r#"
from pathlib import Path
import json,sys,tarfile,io
from windows_delta import create_patch,patch_name
root,work=map(Path,sys.argv[1:])
trees=[root,work/'middle',work/'end']
for index,tree in enumerate(trees):
    for name,data in {
        'electricity-toolbox.exe':str(index),
        'payload/manifest.json':json.dumps({'version':f'1.{index}'}),
        'payload/app/core/bin/toolbox-service.exe':'helper'+str(index),
        'payload/app/测试.py':'module',
        'payload/app/'+'长目录/'*40+'数据.txt':str(index),
        ('payload/old' if index==0 else 'payload/new'):'data',
    }.items():
        file=tree/name
        file.parent.mkdir(exist_ok=True,parents=True)
        file.write_text(data,encoding='utf-8')
edges=[create_patch(a,b,work/patch_name(f'1.{i}',f'1.{i+1}')) for i,(a,b) in enumerate(zip(trees,trees[1:]))]
with tarfile.open(work/edges[0]['name'],'r:xz') as original:
    files=[(member,original.extractfile(member).read()) for member in original]
for mode in ('duplicate','traversal','symlink','missing','wrong_hash'):
    with tarfile.open(work/mode,'w:xz') as out:
        for member,raw in files:
            if mode=='missing' and member is files[-1][0]: continue
            if mode=='wrong_hash' and member is files[-1][0]: raw=b'x'*len(raw)
            out.addfile(member,io.BytesIO(raw))
        if mode=='duplicate':out.addfile(files[-1][0],io.BytesIO(files[-1][1]))
        if mode in ('traversal','symlink'):
            extra=tarfile.TarInfo('../escape' if mode=='traversal' else 'files/link')
            if mode=='symlink':extra.type=tarfile.SYMTYPE;extra.linkname='../escape'
            out.addfile(extra)
for edge in edges:
    edge['browser_download_url']='https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/download/v'+edge['target']+'/'+edge['name']
print(json.dumps(edges))
"#]).arg(root).arg(work).output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let edges: Vec<Patch> = serde_json::from_slice(&output.stdout).unwrap();
    let bytecode = root.join("payload/app/__pycache__/测试.cpython-312.pyc");
    fs::create_dir(bytecode.parent().unwrap()).unwrap();
    fs::write(&bytecode, "cache").unwrap();
    fs::write(root.join("extra.txt"), "local").unwrap();
    let prepare = |edges: &[Patch], target: &str| {
        crate::windows_delta::prepare(root, work, edges, "1.0", target, &fixture.cancel, |_| {})
    };
    let stage = prepare(&edges, "1.2").unwrap();
    let path = stage.path.clone();
    assert_eq!(
        fs::read(root.join("electricity-toolbox.exe")).unwrap(),
        b"0"
    );
    assert_eq!(
        fs::read(path.join("electricity-toolbox.exe")).unwrap(),
        b"2"
    );
    assert!(root.join("payload/old").exists() && !path.join("payload/old").exists());
    assert!(bytecode.exists() && !path.join("payload/app/__pycache__").exists());
    assert_eq!(fs::read(path.join("extra.txt")).unwrap(), b"local");
    let meta = work.join("delta-plan.json");
    crate::windows_delta::verify_prepared(&meta, root, &path, "1.2").unwrap();
    let net = Network::new("1.0").unwrap();
    let attempt = Attempt {
        files: fixture.files(&net),
        home: fixture.home.path(),
        root,
        current: "1.0",
    };
    let asset = Asset {
        name: "delta-plan.json".into(),
        size: meta.metadata().unwrap().len(),
        digest: format!("sha256:{}", stage.plan_hash),
        browser_download_url: String::new(),
    };
    let package = install::Package {
        asset,
        stage: Some(stage),
        reason: None,
    };
    let ping = json!({"engine":"rust","protocol":3,"pid":2});
    let plan = attempt.plan(&package, 1, &ping, "v1.2").unwrap();
    assert_eq!(plan["schema"], 4);
    assert_eq!(plan["staging_dir"], json!(path));
    fs::write(&meta, b"tamper").unwrap();
    assert!(attempt.plan(&package, 1, &ping, "v1.2").is_err());
    drop(package);
    assert!(!path.exists());
    for bad in ["duplicate", "traversal", "symlink", "missing", "wrong_hash"] {
        let mut edge = edges[0].clone();
        let data = fs::read(work.join(bad)).unwrap();
        edge.file.name = bad.into();
        edge.file.size = data.len() as u64;
        edge.file.digest = format!("sha256:{:x}", Sha256::digest(data));
        assert!(prepare(&[edge], "1.1").is_err(), "{bad}");
        assert_eq!(
            fs::read(root.join("electricity-toolbox.exe")).unwrap(),
            b"0"
        );
    }
    assert!(prepare(&edges[1..], "1.2").is_err());
    fs::write(root.join("payload/old"), "user").unwrap();
    assert!(prepare(&edges, "1.2").is_err());
    fixture.cancel.store(true, Ordering::Release);
    assert!(prepare(&edges, "1.2").is_err());
}

fn reply(status: u16, extra: &str, body: &str) -> String {
    format!(
        "HTTP/1.1 {status} Test\r\nConnection: close\r\nContent-Length: {}\r\n{extra}\r\n{body}",
        body.len()
    )
}

struct Server {
    net: Network,
    requests: mpsc::Receiver<String>,
    handle: thread::JoinHandle<()>,
}
impl Server {
    fn new(responses: Vec<String>) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let mut net = Network::new("1.0").unwrap();
        net.endpoint = Some(format!("http://{}", listener.local_addr().unwrap()));
        net.retry_delay = Duration::from_millis(1);
        let (tx, requests) = mpsc::channel();
        let handle = thread::spawn(move || {
            for response in responses {
                let deadline = Instant::now() + Duration::from_secs(8);
                let mut stream = loop {
                    if let Ok((s, _)) = listener.accept() {
                        break s;
                    }
                    assert!(Instant::now() < deadline, "missing request");
                    thread::sleep(Duration::from_millis(2));
                };
                stream.set_nonblocking(false).unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut headers = String::new();
                let mut reader = BufReader::new(&stream);
                while !headers.ends_with("\r\n\r\n") {
                    if reader.read_line(&mut headers).unwrap() == 0 {
                        break;
                    }
                }
                if tx.send(headers).is_err() {
                    return;
                }
                if response == "stall" {
                    thread::sleep(Duration::from_millis(250));
                    continue;
                }
                stream.write_all(response.as_bytes()).unwrap();
            }
        });
        Self {
            net,
            requests,
            handle,
        }
    }
    fn finish(self) -> Vec<String> {
        self.handle.join().unwrap();
        self.requests.try_iter().collect()
    }
}
fn asset(tag: &str, name: &str, body: &str) -> Value {
    json!({"name":name,"size":body.len(),"digest":format!("sha256:{:x}",Sha256::digest(body.as_bytes())),
        "browser_download_url":format!("https://github.com/{REPO}/releases/download/{tag}/{name}")})
}
fn metadata(body: &str) -> Value {
    json!({"tag_name":"v1.2","html_url":format!("https://github.com/{REPO}/releases/tag/v1.2"),
        "prerelease":false,"draft":false,"body":"说明","assets":[asset("v1.2",&installer("1.2"),body)]})
}
fn patch(base: &str, end: &str, body: &str) -> Value {
    let mut v = asset(&format!("v{end}"), &patch_name(base, end), body);
    v["base"] = json!(base);
    v["target"] = json!(end);
    v
}
fn index() -> Value {
    json!({"version":"1.2","format":1,"platform":"windows-x64","patches":[
        patch("1.0","1.2","expensive"),patch("1.0","1.1","ab"),patch("1.1","1.2","c")]})
}
fn full() -> String {
    "x".repeat(4096)
}
fn delta_metadata() -> String {
    let mut data = metadata(&full());
    data["assets"]
        .as_array_mut()
        .unwrap()
        .push(asset("v1.2", INDEX, &index().to_string()));
    data.to_string()
}

struct Fixture {
    home: TempDir,
    root: TempDir,
    work: TempDir,
    cancel: AtomicBool,
}
impl Fixture {
    fn new() -> Self {
        let root = tempdir().unwrap();
        fs::create_dir(root.path().join("payload")).unwrap();
        fs::write(
            root.path().join("payload/manifest.json"),
            r#"{"version":"1.0"}"#,
        )
        .unwrap();
        Self {
            home: tempdir().unwrap(),
            root,
            work: tempdir().unwrap(),
            cancel: AtomicBool::new(false),
        }
    }
    fn files<'a>(&'a self, net: &'a Network) -> Downloads<'a> {
        let cache = cache::directory(self.home.path());
        cache::prune(cache.as_ref().unwrap(), MAX_FILE);
        Downloads {
            net,
            work: self.work.path(),
            cache,
            cancel: &self.cancel,
        }
    }
    fn fetch(&self, net: &Network, body: &str) -> Result<PathBuf, String> {
        let file = serde_json::from_value(asset("v1.2", "file", body)).unwrap();
        run(&self.cancel, self.files(net).fetch(&file, |_| {}))
    }
    fn download(&self, net: &Network, full: bool) -> Result<Value, String> {
        let attempt = Attempt {
            files: self.files(net),
            home: self.home.path(),
            root: self.root.path(),
            current: "1.0",
        };
        run(&self.cancel, attempt.download("v1.2", full, |_, _| {}))
    }
}

#[test]
fn strict_release_and_optional_index() {
    let mut data = metadata("abcd");
    data["assets"]
        .as_array_mut()
        .unwrap()
        .push(json!({"name":INDEX,"size":true}));
    assert!(parse(&data, "1.0").unwrap().unwrap().update_asset.is_none());
    assert!(parse(&data, "1.2.0.0").unwrap().is_none());
    assert!(number("v1.2-rc").is_err());
    for field in ["draft", "prerelease"] {
        let mut draft = data.clone();
        draft[field] = json!(true);
        assert!(parse(&draft, "1.0").unwrap().is_none());
    }
    for field in ["size", "digest", "browser_download_url"] {
        let mut bad = data.clone();
        bad["assets"][0][field] = json!(true);
        assert!(parse(&bad, "1.0").is_err());
    }
    for bad in [
        "http://github.com",
        "https://github.com.evil",
        "https://bad@github.com",
        "https://github.com/%2e%2e",
    ] {
        let mut invalid = data.clone();
        invalid["html_url"] = json!(format!("{bad}/{REPO}/releases/tag/v1.2"));
        assert!(parse(&invalid, "1.0").is_err());
    }
    let duplicate = data["assets"][0].clone();
    data["assets"].as_array_mut().unwrap().push(duplicate);
    assert!(parse(&data, "1.0").is_err());
}

#[test]
fn route_validates_all_edges_and_cost_including_index() {
    let mut v = index();
    let patches = route(&v, "1.0", "1.2", 4).unwrap();
    assert_eq!(patches.len(), 2);
    assert_eq!(patches[1].base, "1.1");
    assert!(route(&v, "1.0", "1.2", 3).unwrap().is_empty());
    v["patches"][0]["browser_download_url"] = json!("https://github.com/other/update");
    assert!(route(&v, "1.0", "1.2", 100).is_err());
    v = index();
    v["platform"] = json!("other");
    assert!(route(&v, "1.0", "1.2", 100).is_err());
    v = index();
    v["patches"] = json!([patch("1.0", "1.0", "a")]);
    assert!(route(&v, "1.0", "1.2", 100).is_err());
}

#[test]
fn coalesces_checks_and_reports_result_without_holding_task_lock() {
    let checks = Checks::default();
    let (send, wait) = mpsc::channel();
    let server = Server::new(vec![reply(200, "", &metadata("file").to_string())]);
    checks
        .start(move || {
            wait.recv().unwrap();
            let result = run(&AtomicBool::new(false), server.net.check("1.0"));
            assert_eq!(server.finish().len(), 1);
            result
        })
        .unwrap();
    assert_eq!(checks.status()["checking"], true);
    checks.start(|| panic!("must not run")).unwrap();
    send.send(()).unwrap();
    let finish = || {
        let deadline = Instant::now() + Duration::from_secs(5);
        while checks.status()["checking"] == true {
            assert!(Instant::now() < deadline);
            thread::sleep(Duration::from_millis(10));
        }
        checks.status()
    };
    assert_eq!(finish()["release"]["asset"]["size"], 4);
    checks.start(|| Err("invalid".into())).unwrap();
    assert_eq!(
        finish(),
        json!({"checking":false,"error":"invalid","release":null})
    );
}

#[test]
fn api_quota_falls_back_to_html_and_range_probe() {
    let page = format!("https://github.com/{REPO}/releases/tag/v1.2");
    let url = format!("/{REPO}/releases/download/v1.2/{}", installer("v1.2"));
    let hash = format!("sha256:{:x}", Sha256::digest(b"body"));
    for digest in [
        format!("<span>{hash}</span>"),
        format!(r#"<clipboard-copy value="{hash}"></clipboard-copy>"#),
    ] {
        let server = Server::new(vec![
            reply(403, "", ""),
            reply(302, &format!("Location: {page}\r\n"), ""),
            reply(
                200,
                "",
                r#"<div class="markdown-body"><p>更新 &amp; <b>说明</b></p></div>"#,
            ),
            reply(
                200,
                "",
                &format!(r#"<li><a href="{url}">file</a>{digest}</li>"#),
            ),
            reply(405, "", ""),
            reply(206, "Content-Range: bytes 0-0/4\r\n", "b"),
        ]);
        let release = run(&AtomicBool::new(false), server.net.check("1.0"))
            .unwrap()
            .unwrap();
        assert_eq!(release.asset.size, 4);
        assert_eq!(release.notes, "更新 & 说明");
        let requests = server.finish();
        assert!(requests[4].starts_with("HEAD "));
        assert!(requests[5].to_lowercase().contains("range: bytes=0-0"));
    }
}

#[test]
fn interrupted_transfer_resumes_or_restarts_on_200() {
    for status in [200, 206] {
        let fixture = Fixture::new();
        let response = if status == 200 {
            reply(200, "", "abcdef")
        } else {
            reply(206, "Content-Range: bytes 3-5/6\r\n", "def")
        };
        let server = Server::new(vec![reply(200, "", "abc"), response]);
        let path = fixture.fetch(&server.net, "abcdef").unwrap();
        assert_eq!(fs::read(path).unwrap(), b"abcdef");
        assert!(server.finish()[1]
            .to_lowercase()
            .contains("range: bytes=3-"));
    }
}

#[test]
fn invalid_range_corruption_overflow_and_redirect_leave_no_output() {
    for replies in [
        vec![
            reply(200, "", "abc"),
            reply(206, "Content-Range: bytes 2-5/6\r\n", "def"),
        ],
        vec![reply(200, "", "xxxxxx")],
        vec![reply(200, "", "abcdefg")],
        vec![reply(404, "", "")],
        vec![reply(302, "Location: http://localhost/file?secret=abcd\r\n", ""); 3],
    ] {
        let server = Server::new(replies);
        let fixture = Fixture::new();
        let err = fixture.fetch(&server.net, "abcdef").unwrap_err();
        assert!(!err.contains("abcd"));
        assert_eq!(fs::read_dir(fixture.work.path()).unwrap().count(), 0);
        assert_eq!(
            fs::read_dir(cache::directory(fixture.home.path()).unwrap())
                .unwrap()
                .count(),
            0
        );
        server.finish();
    }
}

#[test]
fn timeout_and_cancel_while_waiting_for_http() {
    let mut server = Server::new(vec!["stall".into(), "stall".into()]);
    server.net.check_timeout = Duration::from_millis(100);
    let fixture = Fixture::new();
    let err = run(&fixture.cancel, server.net.check("1.0")).unwrap_err();
    assert!(err.contains("超时"));
    server.finish();
    let server = Server::new(vec!["stall".into()]);
    thread::scope(|s| {
        let download = s.spawn(|| fixture.fetch(&server.net, "abc"));
        server
            .requests
            .recv_timeout(Duration::from_secs(4))
            .unwrap();
        fixture.cancel.store(true, Ordering::Release);
        assert!(download.join().unwrap().unwrap_err().contains("取消"));
    });
    assert_eq!(fs::read_dir(fixture.work.path()).unwrap().count(), 0);
    server.finish();
}

#[test]
fn delta_uses_cheapest_route_and_rechecks_release_on_cache_hit() {
    let fixture = Fixture::new();
    let server = Server::new(vec![
        reply(200, "", &delta_metadata()),
        reply(200, "", &index().to_string()),
        reply(200, "", "ab"),
        reply(200, "", "c"),
        reply(200, "", &delta_metadata()),
    ]);
    let result = fixture.download(&server.net, false).unwrap();
    assert_eq!(result["patches"].as_array().unwrap().len(), 2);
    for p in fs::read_dir(fixture.work.path()).unwrap() {
        fs::remove_file(p.unwrap().path()).unwrap();
    }
    let cached = fixture.download(&server.net, false).unwrap();
    assert_eq!(result, cached);
    let requests = server.finish();
    assert!(requests[2].contains("1.0-to-1.1"));
    assert!(requests[4].contains("releases/latest"));
}

#[test]
fn failed_patch_or_failed_previous_delta_falls_back_to_verified_full() {
    for previous in [false, true] {
        let fixture = Fixture::new();
        let mut replies = vec![reply(200, "", &delta_metadata())];
        if previous {
            crate::service_config::save(
                &fixture.home.path().join("state/windows-update.json"),
                &json!({"state":"failed","mode":"delta","version":"1.2","error":"rollback"}),
            )
            .unwrap();
        } else {
            replies.extend([reply(200, "", &index().to_string()), reply(200, "", "xx")]);
        }
        replies.push(reply(200, "", &full()));
        let server = Server::new(replies);
        let result = fixture.download(&server.net, false).unwrap();
        assert!(result["patches"].as_array().unwrap().is_empty());
        assert!(result["fallback"].is_string());
        assert_eq!(
            fs::read_to_string(fixture.work.path().join(installer("1.2"))).unwrap(),
            full()
        );
        assert!(server.finish().last().unwrap().contains("_setup.exe"));
    }
}

#[test]
fn full_mode_and_target_changes_never_apply_an_unexpected_release() {
    let fixture = Fixture::new();
    let server = Server::new(vec![
        reply(200, "", &delta_metadata()),
        reply(503, "", ""),
        reply(200, "", &full()),
    ]);
    let result = fixture.download(&server.net, true).unwrap();
    assert_eq!(result["patches"], json!([]));
    assert_eq!(server.finish().len(), 3);
    let server = Server::new(vec![reply(
        200,
        "",
        &metadata("file").to_string().replace("1.2", "1.3"),
    )]);
    assert!(fixture
        .download(&server.net, true)
        .unwrap_err()
        .contains("已变化"));
    server.finish();
}

#[test]
fn corrupt_or_expired_cache_refetches_and_evicts_owned_files_only() {
    let fixture = Fixture::new();
    let server = Server::new(vec![reply(200, "", "abc"); 3]);
    let cache = cache::directory(fixture.home.path()).unwrap();
    let path = cache.join(format!("{:x}.bin", Sha256::digest(b"abc")));
    let other = cache.join("user.bin");
    fs::write(&other, "preserve").unwrap();
    for _ in 0..2 {
        let out = fixture.fetch(&server.net, "abc").unwrap();
        assert_eq!(fs::read(&out).unwrap(), b"abc");
        fs::remove_file(out).unwrap();
        fs::write(&path, "bad").unwrap();
    }
    fs::write(&path, "abc").unwrap();
    fs::File::options()
        .write(true)
        .open(&path)
        .unwrap()
        .set_modified(std::time::SystemTime::now() - Duration::from_secs(8 * 86400))
        .unwrap();
    fixture.fetch(&server.net, "abc").unwrap();
    assert_eq!(server.finish().len(), 3);
    cache::prune(&cache, 2);
    assert!(!path.exists());
    assert!(other.is_file());
}

#[test]
fn recovery_notifies_once_and_only_cleans_owned_success() {
    let fixture = Fixture::new();
    let home = fixture.home.path();
    let status = home.join("state/windows-update.json");
    crate::service_config::save(
        &status,
        &json!({"state":"failed","version":"1.2","error":"test failure"}),
    )
    .unwrap();
    assert_eq!(recovery(home, "1.0")["error"], "test failure");
    assert!(recovery(home, "1.0")["error"].is_null());
    let parent = fixture.work.path();
    let cache = parent.join(format!("{}test", cache::PREFIX));
    fs::create_dir(&cache).unwrap();
    fs::write(
        cache.join("plan.json"),
        json!({"app_home":home,"version":"1.2"}).to_string(),
    )
    .unwrap();
    fs::write(cache.join("foreign.txt"), "keep").unwrap();
    let state = json!({"state":"succeeded","version":"1.2","cache":cache});
    assert!(cache::cleanup(home, parent, &state).is_none());
    assert!(cache.join("foreign.txt").exists());
    fs::remove_file(cache.join("foreign.txt")).unwrap();
    assert!(cache::cleanup(fixture.root.path(), parent, &state).is_none());
    assert!(cache::cleanup(home, parent, &state).is_some());
    assert!(!cache.exists());
}

#[test]
fn recovery_waits_for_installing_transition_to_finish() {
    let fixture = Fixture::new();
    let home = fixture.home.path().to_path_buf();
    let status = home.join("state/windows-update.json");
    crate::service_config::save(
        &status,
        &json!({"state":"installing","version":"1.2"}),
    )
    .unwrap();
    let status_writer = status.clone();
    let writer = thread::spawn(move || {
        thread::sleep(Duration::from_millis(40));
        crate::service_config::save(
            &status_writer,
            &json!({"state":"failed","version":"1.2","error":"delayed rollback"}),
        )
        .unwrap();
    });
    let result = recovery_with_poll(&home, "1.0", 40, Duration::from_millis(10));
    writer.join().unwrap();
    assert_eq!(result["error"], "delayed rollback");
}
