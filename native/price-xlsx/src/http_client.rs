//! Shared transport settings for public HTTPS reads. Callers own the URL allowlist.
use reqwest::{Client, Response};
use std::time::Duration;

pub fn client(agent: &str) -> Result<Client, String> {
    let builder = Client::builder()
        .user_agent(agent)
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(30));
    #[cfg(test)]
    let builder = builder.no_proxy();
    #[cfg(not(test))]
    let builder = builder.https_only(true);
    builder
        .build()
        .map_err(|_| "无法初始化 HTTPS 客户端".into())
}

pub async fn read_limited(mut response: Response, limit: u64) -> Result<Vec<u8>, String> {
    let mut body = Vec::new();
    while let Some(block) = response.chunk().await.map_err(|_| "读取网络响应失败")? {
        if (body.len() + block.len()) as u64 > limit {
            return Err("网络响应超过大小限制".into());
        }
        body.extend_from_slice(&block);
    }
    Ok(body)
}
