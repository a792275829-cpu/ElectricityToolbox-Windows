//! Admission and cooperative time sharing. Only the service owns these reservations.
use super::{
    service_config::{expand, resolve},
    Config,
};
use serde_json::{json, Value};
use std::{collections::HashSet, path::PathBuf, sync::mpsc, time::Instant};

const LIMIT: usize = 3;
const HEAVY_LIMIT: usize = 2;
pub const AGE_SECONDS: u64 = 120;

pub fn priority(value: Option<&Value>) -> Result<u8, String> {
    match value.and_then(Value::as_str) {
        None if value.is_none() => Ok(1),
        Some("low") => Ok(0),
        Some("normal") => Ok(1),
        Some("high") => Ok(2),
        _ => Err("任务优先级无效".into()),
    }
}

#[derive(Default)]
struct Resources {
    paths: HashSet<PathBuf>,
    profile: bool,
    units: HashSet<String>,
    submission: bool,
    heavy: bool,
    implicit_workbooks: bool,
}

impl Resources {
    fn new(cfg: &Config, tool: &str, action: &str, data: &Value, submission: bool) -> Self {
        let mut r = Self {
            submission,
            profile: matches!(tool, "private-batch-upload" | "summary-upload"),
            ..Self::default()
        };
        if action == "login" {
            return r;
        }
        r.heavy = matches!(
            tool,
            "trade-analysis"
                | "section-analysis"
                | "guangdong-price"
                | "market-report"
                | "report"
                | "summary-upload"
                | "daily-pdf-parser"
        );
        if let Some(unit) = data["unit"].as_str().filter(|s| !s.trim().is_empty()) {
            r.units.insert(unit.trim().to_lowercase());
        }
        for (field, unit) in [
            ("guihu_selected", "归湖"),
            ("tuolian_selected", "鮀莲"),
            ("haifeng_selected", "海风"),
        ] {
            if data[field] == true {
                r.units.insert(unit.to_string());
            }
        }
        // WPS may load its mappings from the saved settings at execution time.
        r.implicit_workbooks = tool == "wps-writer";
        let mut add = |raw: &str| {
            if !raw.trim().is_empty() {
                r.paths.insert(PathBuf::from(
                    resolve(cfg, &expand(raw.trim()))
                        .to_string_lossy()
                        .to_lowercase(),
                ));
            }
        };
        for (key, value) in data.as_object().into_iter().flatten() {
            if key == "workbook"
                || key.ends_with("_workbook")
                || matches!(
                    key.as_str(),
                    "day_report"
                        | "previous_report"
                        | "d2_report"
                        | "template_report"
                        | "output_path"
                        | "output_file"
                        | "input_dir"
                        | "output_dir"
                        | "output_root"
                        | "prediction_output_dir"
                )
            {
                if let Some(prefix) = key.strip_suffix("_workbook") {
                    if data[format!("{prefix}_selected")] == false {
                        continue;
                    }
                }
                if let Some(s) = value.as_str() {
                    add(s);
                }
            }
        }
        for s in data["files"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            add(s);
        }
        r
    }

    fn conflict(&self, other: &Self) -> Option<&'static str> {
        if !self.units.is_disjoint(&other.units) {
            return Some("同一单元正在使用");
        }
        if self.profile && other.profile {
            return Some("上传登录环境正在使用");
        }
        if (self.implicit_workbooks && !other.paths.is_empty())
            || (other.implicit_workbooks && !self.paths.is_empty())
            || self
                .paths
                .iter()
                .any(|a| a.ancestors().any(|p| other.paths.contains(p)))
            || other
                .paths
                .iter()
                .any(|b| b.ancestors().any(|p| self.paths.contains(p)))
        {
            return Some("工作簿或目录正在使用");
        }
        if self.submission && other.submission {
            return Some("等待外部提交完成");
        }
        None
    }
}

pub struct Ticket {
    id: String,
    priority: u8,
    added: Instant,
    resources: Resources,
    gate: Option<mpsc::Sender<()>>,
    can_pause: bool,
    yielding: bool,
    paused: bool,
    position: usize,
    reason: &'static str,
}

impl Ticket {
    pub fn new(
        cfg: &Config,
        id: &str,
        tool: &str,
        action: &str,
        prepared: &Value,
        priority: u8,
    ) -> (Self, mpsc::Receiver<()>) {
        let (gate, receiver) = mpsc::channel();
        let submission = prepared["cancellable"] == false;
        (
            Self {
                id: id.into(),
                priority,
                added: Instant::now(),
                resources: Resources::new(cfg, tool, action, &prepared["values"], submission),
                gate: Some(gate),
                can_pause: prepared["cooperative"] == true && !submission,
                yielding: false,
                paused: false,
                position: 0,
                reason: "",
            },
            receiver,
        )
    }
    fn rank(&self) -> u64 {
        (self.priority as u64 + self.added.elapsed().as_secs() / AGE_SECONDS).min(2)
    }
    fn admit(&mut self) {
        self.can_pause &= self.rank() < 2;
        self.position = 0;
        self.reason = "";
        let _ = self.gate.take().unwrap().send(());
    }
}

#[derive(Default)]
pub struct Queue(Vec<Ticket>);

impl Queue {
    pub fn push(&mut self, ticket: Ticket) {
        self.0.push(ticket);
        self.dispatch();
    }

    pub fn waiting(&self, id: &str) -> bool {
        self.0.iter().any(|t| t.id == id && t.gate.is_some())
    }

    pub fn remove(&mut self, id: &str) {
        self.withdraw(id);
        self.dispatch();
    }

    pub fn withdraw(&mut self, id: &str) {
        self.0.retain(|t| t.id != id);
    }

    pub fn reprioritize(&mut self, id: &str, priority: u8) -> Result<(), String> {
        let ticket = self
            .0
            .iter_mut()
            .find(|t| t.id == id && t.gate.is_some())
            .ok_or("只能调整排队中任务的优先级")?;
        ticket.priority = priority;
        self.dispatch();
        Ok(())
    }

    pub fn snapshot(&self, id: &str, mut value: Value) -> Value {
        if let Some(t) = self.0.iter().find(|t| t.id == id) {
            value["priority"] = json!(["low", "normal", "high"][t.priority as usize]);
            value["queue_position"] = json!(t.position);
            value["wait_reason"] = json!(t.reason);
            value["paused"] = json!(t.paused);
            value["pausing"] = json!(t.yielding);
            if t.gate.is_some() {
                value["cancellable"] = json!(true);
            }
        }
        value
    }

    pub fn pause_requested(&self, id: &str) -> bool {
        self.0
            .iter()
            .any(|t| t.id == id && (t.yielding || t.paused))
    }

    pub fn acknowledge(&mut self, id: &str) -> bool {
        let Some(t) = self.0.iter_mut().find(|t| t.id == id && t.yielding) else {
            return false;
        };
        t.yielding = false;
        t.paused = true;
        self.dispatch_inner(true);
        true
    }

    pub fn dispatch(&mut self) {
        self.dispatch_inner(false);
    }

    fn dispatch_inner(&mut self, acknowledged: bool) {
        let jobs = &mut self.0;
        let mut running = jobs
            .iter()
            .filter(|t| t.gate.is_none() && !t.paused)
            .count();
        let mut heavy = jobs
            .iter()
            .filter(|t| t.gate.is_none() && !t.paused && t.resources.heavy)
            .count();
        let mut pending: Vec<usize> = (0..jobs.len())
            .filter(|&i| jobs[i].gate.is_some())
            .collect();
        pending.sort_by_cached_key(|&i| std::cmp::Reverse(jobs[i].rank()));
        let paused = jobs.iter().position(|t| t.paused);
        // Resume before admitting more work, except for the single handoff just acknowledged.
        let resume = |jobs: &mut Vec<Ticket>, running: &mut usize, heavy: &mut usize| {
            if let Some(i) = paused {
                if jobs[i].paused
                    && *running < LIMIT
                    && (!jobs[i].resources.heavy || *heavy < HEAVY_LIMIT)
                {
                    jobs[i].paused = false;
                    *running += 1;
                    *heavy += jobs[i].resources.heavy as usize;
                }
            }
        };
        if !acknowledged {
            resume(jobs, &mut running, &mut heavy);
        }
        let mut position = 0;
        let mut victim = None;
        let mut reserved: Vec<usize> = Vec::new();
        for i in pending {
            let job = &jobs[i];
            let conflict = jobs
                .iter()
                .filter(|t| t.gate.is_none())
                .find_map(|t| job.resources.conflict(&t.resources))
                .or_else(|| {
                    reserved.iter().find_map(|&j| {
                        job.resources
                            .conflict(&jobs[j].resources)
                            .map(|_| "等待更早的任务")
                    })
                });
            let heavy_full = job.resources.heavy && heavy >= HEAVY_LIMIT;
            if conflict.is_none() && running < LIMIT && !heavy_full {
                running += 1;
                heavy += job.resources.heavy as usize;
                jobs[i].admit();
                if acknowledged {
                    resume(jobs, &mut running, &mut heavy);
                }
                continue;
            }
            if job.rank() == 2 {
                reserved.push(i);
                if victim.is_none() && conflict.is_none() && paused.is_none() {
                    victim = jobs
                        .iter()
                        .enumerate()
                        .filter(|(_, t)| {
                            t.gate.is_none()
                                && (t.can_pause || t.yielding)
                                && t.priority < 2
                                && (!heavy_full || t.resources.heavy)
                        })
                        .min_by_key(|(_, t)| t.priority)
                        .map(|(j, _)| j);
                }
            }
            position += 1;
            jobs[i].position = position;
            jobs[i].reason = conflict.unwrap_or(if heavy_full {
                "等待计算名额"
            } else {
                "等待运行名额"
            });
        }
        if acknowledged {
            resume(jobs, &mut running, &mut heavy);
        }
        for (i, t) in jobs.iter_mut().enumerate() {
            t.yielding = victim == Some(i);
            if t.yielding {
                t.can_pause = false;
            } // at most one pause per task
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ticket(id: &str, priority: u8, protected: bool) -> Ticket {
        let cfg = Config {
            workspace: PathBuf::new(),
            code_root: PathBuf::new(),
            python: PathBuf::new(),
        };
        Ticket::new(
            &cfg,
            id,
            id,
            "run",
            &json!({"values":{}, "cooperative":true,"cancellable":!protected}),
            priority,
        )
        .0
    }

    #[test]
    fn aged_heavy_task_wins_ties_and_unrelated_light_work_can_pass() {
        let mut q = Queue::default();
        q.push(ticket("section-analysis", 1, false));
        q.push(ticket("report", 1, false));
        let mut old = ticket("trade-analysis", 0, false);
        old.added -= std::time::Duration::from_secs(2 * AGE_SECONDS);
        q.push(old);
        q.push(ticket("market-report", 2, false));
        q.push(ticket("online-energy", 1, false));
        assert!(!q.waiting("online-energy"));
        assert!(q.waiting("trade-analysis"));
        assert_eq!(q.snapshot("trade-analysis", json!({}))["queue_position"], 1);
        q.remove("report");
        assert!(!q.waiting("trade-analysis"));
        assert!(q.waiting("market-report"));
    }

    #[test]
    fn station_selection_and_upload_unit_share_the_same_lock() {
        let cfg = Config {
            workspace: PathBuf::new(),
            code_root: PathBuf::new(),
            python: PathBuf::new(),
        };
        let station = Resources::new(
            &cfg,
            "spot-price",
            "run",
            &json!({"guihu_selected":true,"haifeng_selected":false}),
            false,
        );
        let upload = |unit: &str| {
            Resources::new(
                &cfg,
                "private-batch-upload",
                "run",
                &json!({"unit":unit}),
                true,
            )
        };
        assert_eq!(station.conflict(&upload("归湖")), Some("同一单元正在使用"));
        assert_eq!(station.conflict(&upload("海风")), None);
    }

    #[test]
    fn protected_submissions_never_yield_and_uploader_profile_is_exclusive() {
        let mut q = Queue::default();
        q.push(ticket("private-batch-upload", 0, true));
        q.push(ticket("summary-upload", 2, false));
        q.push(ticket("group-upload", 2, true));
        assert!(q.waiting("summary-upload") && q.waiting("group-upload"));
        assert!(!q.pause_requested("private-batch-upload"));
        q.remove("private-batch-upload");
        assert!(!q.waiting("summary-upload") && !q.waiting("group-upload"));
    }
}
