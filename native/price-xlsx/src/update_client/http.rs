use super::{html::Page, release::*};
use reqwest::{header, Client, Method, Response, Url};
use serde_json::json;
use std::{
    fs::File,
    io::{Seek, Write},
    time::Duration,
};

pub(super) struct Network {
    client: Client,
    #[cfg(test)]
    pub endpoint: Option<String>,
    pub check_timeout: Duration,
    pub retry_delay: Duration,
}

fn trusted_redirect(url: &Url, assets: bool) -> bool {
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
        && url.fragment().is_none()
        && match url.host_str() {
            Some("github.com" | "api.github.com") => true,
            Some(
                "release-assets.githubusercontent.com"
                | "objects.githubusercontent.com"
                | "github-releases.githubusercontent.com",
            ) => assets,
            _ => false,
        }
}

impl Network {
    pub fn new(current: &str) -> Result<Self, String> {
        number(current)?;
        Ok(Self {
            client: crate::http_client::client(&format!("ElectricityToolbox/{current}"))?,
            #[cfg(test)]
            endpoint: None,
            check_timeout: Duration::from_secs(10),
            retry_delay: Duration::from_millis(300),
        })
    }

    async fn request(
        &self,
        method: Method,
        raw: &str,
        range: Option<String>,
        asset: bool,
    ) -> Result<(Url, Response), String> {
        let mut url = Url::parse(raw).map_err(|_| "更新地址无效")?;
        for _ in 0..=6 {
            if !trusted_redirect(&url, asset) {
                return Err("更新服务重定向地址不受信任".into());
            }
            #[cfg(not(test))]
            let target = url.clone();
            #[cfg(test)]
            let target = Url::parse(&format!(
                "{}{}",
                self.endpoint.as_deref().expect("local fixture only"),
                url.path()
            ))
            .unwrap();
            let mut request = self
                .client
                .request(method.clone(), target)
                .header(header::ACCEPT_ENCODING, "identity")
                .header(header::CACHE_CONTROL, "no-cache");
            if url.host_str() == Some("api.github.com") {
                request = request
                    .header(header::ACCEPT, "application/vnd.github+json")
                    .header("X-GitHub-Api-Version", "2022-11-28");
            }
            if let Some(ref bytes) = range {
                request = request.header(header::RANGE, bytes);
            }
            // Never propagate reqwest's URL (CDN redirects may include signed parameters).
            let response = request.send().await.map_err(|e| {
                if e.is_timeout() {
                    "更新服务请求超时"
                } else {
                    "无法连接更新服务"
                }
            })?;
            if !matches!(response.status().as_u16(), 301 | 302 | 303 | 307 | 308) {
                return Ok((url, response));
            }
            url = response
                .headers()
                .get(header::LOCATION)
                .and_then(|v| v.to_str().ok())
                .and_then(|v| url.join(v).ok())
                .ok_or("更新服务重定向地址无效")?;
        }
        Err("更新服务重定向次数过多".into())
    }

    async fn info(&self, url: &str) -> Result<(Url, u16, Vec<u8>), String> {
        tokio::time::timeout(self.check_timeout, async {
            let (page, response) = self.request(Method::GET, url, None, false).await?;
            let status = response.status().as_u16();
            let body = if status == 200 {
                crate::http_client::read_limited(response, MAX_INFO).await?
            } else {
                Vec::new()
            };
            Ok((page, status, body))
        })
        .await
        .map_err(|_| "检查更新超时")?
    }

    async fn size(&self, url: &str) -> Result<u64, String> {
        let timeout = self.check_timeout;
        if let Ok(Ok((_, res))) =
            tokio::time::timeout(timeout, self.request(Method::HEAD, url, None, true)).await
        {
            if res.status() == 200 {
                if let Some(n) = res
                    .headers()
                    .get(header::CONTENT_LENGTH)
                    .and_then(|s| s.to_str().ok())
                    .and_then(|s| s.parse::<u64>().ok())
                    .filter(|n| *n > 0)
                {
                    return Ok(n);
                }
            }
        }
        let (_, res) = tokio::time::timeout(
            timeout,
            self.request(Method::GET, url, Some("bytes=0-0".into()), true),
        )
        .await
        .map_err(|_| "获取附件大小超时")??;
        let size = match res.status().as_u16() {
            200 => res.content_length(),
            206 => res
                .headers()
                .get(header::CONTENT_RANGE)
                .and_then(|s| s.to_str().ok())
                .and_then(|s| s.strip_prefix("bytes 0-0/"))
                .and_then(|s| s.parse().ok()),
            _ => None,
        };
        size.filter(|n| *n > 0)
            .ok_or_else(|| "GitHub 发布附件大小无效".into())
    }

    async fn public(&self, current: &str) -> Result<Option<Release>, String> {
        let base = format!("https://github.com/{REPO}/releases");
        let (url, status, body) = self.info(&format!("{base}/latest")).await?;
        let tag = release_path(url.as_str())
            .and_then(|s| s.strip_prefix("tag/"))
            .filter(|_| status == 200)
            .ok_or("GitHub 最新版本跳转地址无效")?;
        if number(tag)? <= number(current)? {
            return Ok(None);
        }
        let notes = Page::parse(&body)?.notes;
        let (_, status, body) = self.info(&format!("{base}/expanded_assets/{tag}")).await?;
        if status != 200 {
            return Err("GitHub 发布页面无效".into());
        }
        let mut assets = Page::parse(&body)?.assets;
        let name = installer(tag);
        assets.retain(|a| a.name == name || a.name == INDEX);
        if assets.iter().filter(|a| a.name == name).count() != 1 {
            return Err("GitHub 发布页面未找到唯一的安装包".into());
        }
        let unique_index = assets.iter().filter(|a| a.name == INDEX).count() == 1;
        for asset in &mut assets {
            if asset.name == INDEX && !unique_index {
                continue;
            }
            if asset.valid(tag, &asset.name, MAX_FILE) {
                match self.size(&asset.browser_download_url).await {
                    Ok(n) => asset.size = n,
                    Err(_) if asset.name == INDEX => asset.size = 0,
                    Err(e) => return Err(e),
                }
            }
        }
        parse(
            &json!({"tag_name":tag,"html_url":url.as_str(),"body":notes.trim(),"assets":assets,
            "draft":false,"prerelease":false}),
            current,
        )
    }

    pub async fn check(&self, current: &str) -> Result<Option<Release>, String> {
        let reason = match self
            .info(&format!(
                "https://api.github.com/repos/{REPO}/releases/latest"
            ))
            .await
        {
            Ok((_, 200, body)) => match serde_json::from_slice(&body) {
                Ok(data) => return parse(&data, current),
                Err(_) => "GitHub 版本信息无效".into(),
            },
            Ok((_, 404, _)) => return Err("更新仓库尚未发布正式版本".into()),
            Ok((_, code @ (403 | 429 | 500..=599), _)) => format!("HTTP {code}"),
            Ok((_, code, _)) => return Err(format!("更新服务返回错误（HTTP {code}）")),
            Err(e) => e,
        };
        self.public(current)
            .await
            .map_err(|e| format!("GitHub 更新接口不可用（{reason}），备用检测失败：{e}"))
    }

    pub async fn stream(
        &self,
        file: &mut File,
        asset: &Asset,
        mut progress: impl FnMut(u64),
    ) -> Result<(), String> {
        let mut count = 0;
        let size = asset.size;
        let mut last_error = String::new();
        for attempt in 0..3 {
            if attempt != 0 {
                tokio::time::sleep(self.retry_delay * attempt).await;
            }
            let range = (count != 0).then(|| format!("bytes={count}-"));
            let mut response = match self
                .request(Method::GET, &asset.browser_download_url, range, true)
                .await
            {
                Ok((_, response)) => response,
                Err(e) => {
                    last_error = e;
                    continue;
                }
            };
            match response.status().as_u16() {
                206 => {
                    let expected = format!("bytes {count}-{}/{size}", size - 1);
                    if response
                        .headers()
                        .get(header::CONTENT_RANGE)
                        .and_then(|s| s.to_str().ok())
                        != Some(&expected)
                    {
                        return Err("断点续传范围无效".into());
                    }
                }
                200 => {
                    file.set_len(0)
                        .and_then(|_| file.rewind())
                        .map_err(|_| "无法重置下载文件")?;
                    count = 0;
                }
                status @ (408 | 429 | 500 | 502 | 503 | 504) => {
                    last_error = format!("HTTP {status}");
                    continue;
                }
                status => return Err(format!("下载失败（HTTP {status}）")),
            }
            last_error = "下载连接提前结束或超时".into();
            loop {
                match response.chunk().await {
                    Ok(Some(bytes)) => {
                        count += bytes.len() as u64;
                        if count > size {
                            return Err("更新文件大小校验失败".into());
                        }
                        file.write_all(&bytes)
                            .map_err(|_| "无法保存下载文件，请检查磁盘空间")?;
                        progress(count);
                    }
                    Ok(None) if count == size => return Ok(()),
                    _ => break,
                }
            }
            if count == size {
                return Err("更新文件传输未正常结束".into());
            }
        }
        Err(format!("下载重试后仍失败：{last_error}"))
    }
}
