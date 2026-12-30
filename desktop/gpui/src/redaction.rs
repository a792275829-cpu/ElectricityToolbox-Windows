//! Log & error redaction matching `toolbox_redaction.py` and `service_main.rs`.
use regex::{Captures, Regex};
use std::sync::OnceLock;

pub fn redact(text: &str) -> String {
    static PATTERNS: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    let patterns = PATTERNS.get_or_init(|| {
        vec![
            (
                Regex::new(r"(?im)(authorization|cookie|set-cookie)\s*[:=：][^\n]+").unwrap(),
                "$1: [已隐藏]",
            ),
            (
                Regex::new(r#"(?i)(["']?(?:password_dpapi|password|passwd|pwd|username|access_token|refresh_token|api_key|apikey|x-auth-token|jsessionid|token|secret|密码|账号)["']?\s*[:=：]\s*)(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[^\s,;&}\n]+)"#).unwrap(),
                "$1[已隐藏]",
            ),
            (
                Regex::new(r"(?i)\b(Bearer\s+)\S+").unwrap(),
                "$1[已隐藏]",
            ),
            (
                Regex::new(r#"(?i)(--(?:password|username|token|secret)\s+)(?:"[^"]*"|'[^']*'|\S+)"#).unwrap(),
                "$1[已隐藏]",
            ),
            (
                Regex::new(r"(?i)((?:https?|socks5h?)://)[^\s/@]+:[^\s/]+@").unwrap(),
                "$1[已隐藏]@",
            ),
        ]
    });

    let mut result = text.to_string();
    for (pattern, replacement) in patterns {
        result = pattern.replace_all(&result, *replacement).into_owned();
    }

    static URL: OnceLock<Regex> = OnceLock::new();
    URL.get_or_init(|| Regex::new(r#"https?://[^\s<>"']+"#).unwrap())
        .replace_all(&result, |capture: &Captures| {
            capture[0]
                .split_once('?')
                .map(|(base, _)| format!("{base}?[参数已隐藏]"))
                .unwrap_or_else(|| capture[0].to_string())
        })
        .into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_secrets_and_query_params() {
        assert_eq!(redact("password=abc123"), "password=[已隐藏]");
        assert_eq!(redact("Authorization: Bearer xyz"), "Authorization: [已隐藏]");
        assert_eq!(
            redact("https://user:pass@example.com/path?token=123"),
            "https://[已隐藏]@example.com/path?[参数已隐藏]"
        );
        assert_eq!(redact("--password secret"), "--password [已隐藏]");
        assert_eq!(redact("密码: mypwd"), "密码: [已隐藏]");
        assert_eq!(redact("密码：mypwd"), "密码：[已隐藏]");
        assert_eq!(redact(r#"{"password": "a\"secret"}"#), r#"{"password": [已隐藏]}"#);
        assert_eq!(redact("Bearer tok_12345"), "Bearer [已隐藏]");
    }
}
