//! Read GitHub public release notes and SHA-256 values when the API is unavailable.
use super::release::Asset;
use html5ever::tokenizer::{BufferQueue, StartTag, Token, TokenSink, TokenSinkResult, Tokenizer};

#[derive(Default)]
pub(super) struct Page {
    pub notes: String,
    pub assets: Vec<Asset>,
    depth: usize,
    in_asset: bool,
    visible: String,
}
impl Page {
    pub fn parse(data: &[u8]) -> Result<Self, String> {
        let text = std::str::from_utf8(data).map_err(|_| "GitHub 发布页面编码无效")?;
        let mut input = BufferQueue::default();
        input.push_back(text.into());
        let mut parser = Tokenizer::new(Page::default(), Default::default());
        let _ = parser.feed(&mut input);
        parser.end();
        let mut page = parser.sink;
        page.finish_asset();
        Ok(page)
    }
    fn finish_asset(&mut self) {
        if self.in_asset {
            let asset = self.assets.last_mut().unwrap();
            if asset.digest.is_empty() {
                if let Some((_, value)) = self.visible.split_once("sha256:") {
                    let hex: String = value.chars().take_while(char::is_ascii_hexdigit).collect();
                    asset.digest = format!("sha256:{hex}");
                }
            }
        }
        self.in_asset = false;
        self.visible.clear();
    }
}
impl TokenSink for Page {
    type Handle = ();
    fn process_token(&mut self, token: Token, _: u64) -> TokenSinkResult<()> {
        match token {
            Token::TagToken(tag) => {
                let start = tag.kind == StartTag;
                let attr = |key: &str| {
                    tag.attrs
                        .iter()
                        .find(|a| a.name.local.as_ref() == key)
                        .map(|a| a.value.as_ref())
                        .unwrap_or("")
                };
                let name = tag.name.as_ref();
                match name {
                    "div" if !start => self.depth = self.depth.saturating_sub(1),
                    "div"
                        if self.depth > 0
                            || attr("class")
                                .split_whitespace()
                                .any(|c| c == "markdown-body") =>
                    {
                        self.depth += 1
                    }
                    "li" => self.finish_asset(),
                    "a" if start && attr("href").contains("/releases/download/") => {
                        self.finish_asset();
                        let href = attr("href");
                        let url = if href.starts_with('/') {
                            format!("https://github.com{href}")
                        } else {
                            href.to_owned()
                        };
                        self.assets.push(Asset {
                            name: href.rsplit('/').next().unwrap_or("").into(),
                            browser_download_url: url,
                            digest: String::new(),
                            size: 1,
                        });
                        self.in_asset = true;
                    }
                    "clipboard-copy" if start && self.in_asset && !attr("value").is_empty() => {
                        self.assets.last_mut().unwrap().digest = attr("value").to_owned();
                    }
                    _ => {}
                }
                if start && self.depth > 0 && matches!(name, "p" | "li" | "br" | "h1" | "h2" | "h3")
                {
                    self.notes.push('\n');
                }
            }
            Token::CharacterTokens(value) if self.depth > 0 => self.notes.push_str(&value),
            Token::CharacterTokens(value) if self.in_asset => self.visible.push_str(&value),
            _ => {}
        }
        TokenSinkResult::Continue
    }
}
