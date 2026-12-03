use std::collections::{HashMap, VecDeque};
use std::io::Read;
use std::sync::{Arc, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime};

use cad_envelope::ToolError;
use reqwest::{Url, blocking::Client, redirect::Policy};

use super::{LookupResult, external};

const MAX_BODY_BYTES: usize = 12 * 1024 * 1024;
const MAX_CACHE_BYTES: usize = 48 * 1024 * 1024;
const MAX_CACHE_ENTRIES: usize = 64;
const TTL: Duration = Duration::from_secs(300);
const REQUEST_INTERVAL: Duration = Duration::from_millis(500);

#[derive(Clone)]
pub(super) struct Response {
    pub body: Arc<str>,
    pub retrieved_at: SystemTime,
}

pub(super) trait Fetch {
    fn get(&self, endpoint: &str, query: &[(&str, &str)]) -> LookupResult<Response>;
}

pub(super) struct Http;

struct CacheEntry {
    url: Url,
    expires: Instant,
    response: Response,
}

#[derive(Default)]
struct State {
    cache: VecDeque<CacheEntry>,
    bytes: usize,
    last_request: HashMap<String, Instant>,
}

static STATE: Mutex<Option<State>> = Mutex::new(None);
static CLIENT: OnceLock<Result<Client, ToolError>> = OnceLock::new();

impl Fetch for Http {
    fn get(&self, endpoint: &str, query: &[(&str, &str)]) -> LookupResult<Response> {
        let url = Url::parse_with_params(endpoint, query)
            .map_err(|_| ToolError::new("E_CONFIG", "Invalid lookup endpoint in the registry."))?;
        let host = url
            .host_str()
            .filter(|_| {
                url.scheme() == "https" && url.username().is_empty() && url.password().is_none()
            })
            .ok_or_else(|| {
                ToolError::new(
                    "E_CONFIG",
                    "Lookup endpoints must use HTTPS without credentials.",
                )
            })?;
        let client = CLIENT
            .get_or_init(|| {
                Client::builder()
                    .redirect(Policy::none())
                    .user_agent(concat!(
                        "spatial-cad-mcp/",
                        env!("CARGO_PKG_VERSION"),
                        " (public location lookup)"
                    ))
                    .connect_timeout(Duration::from_secs(5))
                    .timeout(Duration::from_secs(18))
                    .build()
                    .map_err(|_| external(host, "HTTP client initialization failed"))
            })
            .as_ref()
            .map_err(Clone::clone)?;

        // Hold the lock through a request so concurrent identical queries reuse its response.
        let mut guard = STATE
            .lock()
            .map_err(|_| external(host, "request cache unavailable"))?;
        let state = guard.get_or_insert_with(State::default);
        let now = Instant::now();
        while state
            .cache
            .front()
            .is_some_and(|entry| entry.expires <= now)
        {
            state.evict_oldest();
        }
        if let Some(entry) = state.cache.iter().find(|entry| entry.url == url) {
            return Ok(entry.response.clone());
        }
        if let Some(last) = state.last_request.get(host) {
            thread::sleep(REQUEST_INTERVAL.saturating_sub(last.elapsed()));
        }
        state.last_request.insert(host.to_owned(), Instant::now());

        let reply = client
            .get(url.clone())
            .send()
            .map_err(|_| external(host, "connection or request failed"))?;
        if !reply.status().is_success() {
            return Err(external(host, &format!("HTTP {}", reply.status().as_u16())));
        }
        let mut body = Vec::new();
        reply
            .take((MAX_BODY_BYTES + 1) as u64)
            .read_to_end(&mut body)
            .map_err(|_| external(host, "response could not be read"))?;
        if body.len() > MAX_BODY_BYTES {
            return Err(super::resource_limit(
                "The provider response exceeded 12 MiB.",
            ));
        }
        let body = String::from_utf8(body).map_err(|_| external(host, "response is not UTF-8"))?;
        let response = Response {
            body: Arc::from(body),
            retrieved_at: SystemTime::now(),
        };
        while state.bytes + response.body.len() > MAX_CACHE_BYTES
            || state.cache.len() >= MAX_CACHE_ENTRIES
        {
            state.evict_oldest();
        }
        state.bytes += response.body.len();
        state.cache.push_back(CacheEntry {
            url,
            expires: Instant::now() + TTL,
            response: response.clone(),
        });
        Ok(response)
    }
}

impl State {
    fn evict_oldest(&mut self) {
        if let Some(entry) = self.cache.pop_front() {
            self.bytes -= entry.response.body.len();
        }
    }
}
