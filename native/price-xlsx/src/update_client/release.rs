use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::cmp::Reverse;
use std::collections::{BinaryHeap, HashMap};

pub(super) const REPO: &str = "a792275829-cpu/ElectricityToolbox-Windows";
pub(super) const INDEX: &str = "windows-update-manifest.json";
pub(super) const MAX_INFO: u64 = 2 << 20;
pub(super) const MAX_FILE: u64 = 2 << 30;

pub(crate) fn number(s: &str) -> Result<[u64; 4], String> {
    let raw = s.strip_prefix('v').unwrap_or(s);
    let mut out = [0; 4];
    let invalid = "版本号无效";
    if raw.len() > 72 || !(2..=4).contains(&raw.split('.').count()) {
        return Err(invalid.into());
    }
    for (i, part) in raw.split('.').enumerate() {
        if !part.bytes().all(|b| b.is_ascii_digit()) {
            return Err(invalid.into());
        }
        out[i] = part.parse().map_err(|_| invalid)?;
    }
    Ok(out)
}

pub(super) fn installer(tag: &str) -> String {
    format!(
        "ElectricityToolbox_{}_windows_x64_setup.exe",
        tag.trim_start_matches('v')
    )
}

// Check the literal path before URL parsing can normalize traversal or escapes.
pub(super) fn release_path(url: &str) -> Option<&str> {
    let rest = url.strip_prefix("https://")?;
    let (host, rest) = rest.split_once('/')?;
    let (repo, path) = rest.split_once("/releases/")?;
    (host.eq_ignore_ascii_case("github.com")
        && (repo.eq_ignore_ascii_case(REPO)
            || repo.eq_ignore_ascii_case("a792275829-cpu/electricity_toolbox-Windows")))
    .then_some(path)
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(crate) struct Asset {
    pub name: String,
    pub browser_download_url: String,
    pub digest: String,
    pub size: u64,
}

impl Asset {
    pub fn valid(&self, tag: &str, name: &str, max: u64) -> bool {
        self.name == name
            && (1..=max).contains(&self.size)
            && self
                .digest
                .strip_prefix("sha256:")
                .is_some_and(|hex| hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
            && release_path(&self.browser_download_url)
                == Some(format!("download/{tag}/{name}").as_str())
    }

    pub fn hash(&self) -> String {
        self.digest[7..].to_ascii_lowercase()
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Release {
    pub version: String,
    pub page: String,
    pub notes: String,
    pub asset: Asset,
    pub update_asset: Option<Asset>,
}

pub(super) fn parse(data: &Value, current: &str) -> Result<Option<Release>, String> {
    let invalid = "Windows 版本信息无效";
    let tag = data["tag_name"].as_str().ok_or(invalid)?;
    let latest = number(tag)?;
    if data["draft"].as_bool().ok_or(invalid)?
        || data["prerelease"].as_bool().ok_or(invalid)?
        || latest <= number(current)?
    {
        return Ok(None);
    }
    let page = data["html_url"].as_str().ok_or(invalid)?;
    if release_path(page) != Some(format!("tag/{tag}").as_str()) {
        return Err("Windows 版本发布页面无效".into());
    }
    let assets = data["assets"].as_array().ok_or(invalid)?;
    let unique = |name: &str, limit| {
        let mut matches = assets.iter().filter(|a| a["name"] == name);
        let item = matches.next()?;
        if matches.next().is_some() {
            return None;
        }
        serde_json::from_value::<Asset>(item.clone())
            .ok()
            .filter(|a| a.valid(tag, name, limit))
    };
    Ok(Some(Release {
        version: tag.into(),
        page: page.into(),
        notes: data["body"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("此版本没有提供更新说明。")
            .chars()
            .take(100_000)
            .collect(),
        asset: unique(&installer(tag), MAX_FILE)
            .ok_or("此版本缺少唯一且可校验的 Windows x64 安装包")?,
        update_asset: unique(INDEX, MAX_INFO),
    }))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(crate) struct Patch {
    pub base: String,
    pub target: String,
    #[serde(flatten)]
    pub file: Asset,
}
pub(super) fn patch_name(base: &str, end: &str) -> String {
    format!("ElectricityToolbox-{base}-to-{end}-windows-x64.patch.tar.xz")
}

pub(super) fn route(
    index: &Value,
    current: &str,
    target: &str,
    budget: u64,
) -> Result<Vec<Patch>, String> {
    if index["format"] != 1 || index["platform"] != "windows-x64" || index["version"] != target {
        return Err("Windows 增量索引平台或版本无效".into());
    }
    let invalid = "Windows 增量更新路径无效";
    let edges = index["patches"]
        .as_array()
        .filter(|a| a.len() <= 2048)
        .ok_or(invalid)?;
    let mut graph: HashMap<String, Vec<Patch>> = HashMap::new();
    for value in edges {
        let edge: Patch = serde_json::from_value(value.clone()).map_err(|_| invalid)?;
        let (start, end) = (&edge.base, &edge.target);
        if start.starts_with('v')
            || end.starts_with('v')
            || number(start)? >= number(end)?
            || number(end)? > number(target)?
            || !edge
                .file
                .valid(&format!("v{end}"), &patch_name(start, end), MAX_FILE)
            || edge.file.digest.bytes().any(|b| b.is_ascii_uppercase())
        {
            return Err(invalid.into());
        }
        graph.entry(start.clone()).or_default().push(edge);
    }
    // Stable tie-breaking matches the Python updater. Keep the hop budget in
    // the state so a cheap 16-hop dead end cannot hide a valid shorter path.
    let mut queue = BinaryHeap::from([Reverse((0u64, 0usize, 0usize, current))]);
    let mut costs = HashMap::from([((current, 0usize), 0u64)]);
    let mut previous = HashMap::new();
    let mut serial = 0;
    while let Some(Reverse((cost, _, hops, node))) = queue.pop() {
        if costs[&(node, hops)] != cost {
            continue;
        }
        if node == target {
            let mut path = Vec::new();
            let mut key = (node, hops);
            while key.1 > 0 {
                let edge: &Patch = previous[&key];
                path.push(edge.clone());
                key = (&edge.base, key.1 - 1);
            }
            path.reverse();
            return Ok(path);
        }
        if hops == 16 {
            continue;
        }
        for edge in graph.get(node).into_iter().flatten() {
            let key = (edge.target.as_str(), hops + 1);
            let next = cost + edge.file.size;
            if next < costs.get(&key).copied().unwrap_or(budget) {
                serial += 1;
                costs.insert(key, next);
                previous.insert(key, edge);
                queue.push(Reverse((next, serial, key.1, key.0)));
            }
        }
    }
    Ok(vec![])
}
