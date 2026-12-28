//! Public Guangzhou forecast sources. Keep the report's date and text checks in Python.
use super::{json, NaiveDate, Value, R};
use crate::http_client;
use base64::{engine::general_purpose::STANDARD, Engine};
use std::time::Duration;

fn endpoint(p: &Value) -> Result<String, String> {
    let date = NaiveDate::parse_from_str(p["date"].as_str().unwrap_or(""), "%Y-%m-%d")
        .map_err(|_| "天气查询日期无效")?;
    match p["source"].as_str() {
        Some("open-meteo") => {
            let end = date
                .checked_add_days(chrono::Days::new(2))
                .ok_or("天气查询日期无效")?;
            Ok(format!("https://api.open-meteo.com/v1/forecast?latitude=23.1291&longitude=113.2644&daily=weather_code%2Ctemperature_2m_max%2Ctemperature_2m_min&timezone=Asia%2FShanghai&start_date={date}&end_date={end}"))
        }
        Some("china-weather") => Ok("https://www.weather.com.cn/weather/101280101.shtml".into()),
        _ => Err("天气来源无效".into()),
    }
}

async fn get(url: String) -> Result<Vec<u8>, String> {
    let response = http_client::client("Mozilla/5.0")?
        .get(url)
        .header("Accept-Encoding", "identity")
        .timeout(Duration::from_secs(8))
        .send()
        .await
        .map_err(|err| {
            if err.is_timeout() {
                "天气请求超时"
            } else {
                "无法连接天气服务"
            }
        })?;
    if response.status() != 200 {
        return Err(format!(
            "天气请求失败（HTTP {}）",
            response.status().as_u16()
        ));
    }
    http_client::read_limited(response, 2 << 20).await
}

pub(super) fn request(p: &Value) -> R {
    let url = endpoint(p)?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let result = runtime.block_on(get(url));
    runtime.shutdown_background();
    // A source failure goes to the alternate forecast, never a duplicate Python request.
    Ok(match result {
        Ok(body) => json!({"content":STANDARD.encode(body)}),
        Err(error) => json!({"error":error}),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{Read, Write},
        net::TcpListener,
    };
    #[test]
    fn fixed_sources_and_year_rollover() {
        let mut p = json!({"source":"open-meteo","date":"2026-12-31"});
        assert!(endpoint(&p)
            .unwrap()
            .ends_with("start_date=2026-12-31&end_date=2027-01-02"));
        p["source"] = json!("china-weather");
        assert!(endpoint(&p).unwrap().contains("101280101"));
        p["source"] = json!("https://localhost/custom");
        assert!(endpoint(&p).is_err());
    }
    #[test]
    fn forecast_preserves_source_bytes_and_refuses_redirects() {
        for status in [200, 302] {
            let server = TcpListener::bind("127.0.0.1:0").unwrap();
            let url = format!("http://{}/forecast", server.local_addr().unwrap());
            let handle = std::thread::spawn(move || {
                let (mut stream, _) = server.accept().unwrap();
                let mut request = [0; 4096];
                assert!(stream.read(&mut request).unwrap() > 0);
                write!(
                    stream,
                    "HTTP/1.1 {status} Test\r\nContent-Length: 6\r\nLocation: /other\r\n\r\n天气"
                )
                .unwrap();
            });
            let result = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(get(url));
            handle.join().unwrap();
            if status == 200 {
                assert_eq!(result.unwrap(), "天气".as_bytes());
            } else {
                assert!(result.unwrap_err().contains("302"));
            }
        }
    }
}
