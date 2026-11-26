use serde::Deserialize;
use std::{
    fs::{self, OpenOptions},
    io::{BufRead, BufReader},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};

#[derive(Deserialize)]
struct Ready {
    protocol: u8,
    base_url: String,
}

fn ready_endpoint(line: &str) -> Result<String, String> {
    let ready: Ready = serde_json::from_str(line).map_err(|_| "服务启动响应无效")?;
    let port = ready
        .base_url
        .strip_prefix("http://127.0.0.1:")
        .and_then(|s| s.strip_suffix("/api/v1/workspace"))
        .and_then(|s| s.parse::<u16>().ok());
    if ready.protocol != 1 || !matches!(port, Some(1..=65535)) {
        return Err("服务地址无效".into());
    }
    Ok(ready.base_url)
}

pub struct Backend {
    python: PathBuf,
    source: PathBuf,
    data: PathBuf,
    process: Mutex<Option<(Child, String)>>,
    stopping: AtomicBool,
}

impl Backend {
    pub fn new(python: PathBuf, source: PathBuf, data: PathBuf) -> Self {
        Self {
            python,
            source,
            data,
            process: Mutex::new(None),
            stopping: AtomicBool::new(false),
        }
    }

    pub fn endpoint(&self) -> Result<String, String> {
        let mut process = self.process.lock().map_err(|_| "服务状态不可用")?;
        if self.stopping.load(Ordering::SeqCst) {
            return Err("应用正在退出".into());
        }
        if let Some((child, url)) = process.as_mut() {
            match child.try_wait().map_err(|_| "无法读取服务状态")? {
                None => return Ok(url.clone()),
                Some(_) => {
                    process.take();
                }
            }
        }
        fs::create_dir_all(&self.data).map_err(|_| "无法创建应用数据目录")?;
        let log_path = self.data.join("backend.log");
        if fs::metadata(&log_path)
            .map(|m| m.len() > 2_000_000)
            .unwrap_or(false)
        {
            let _ = fs::rename(&log_path, self.data.join("backend.previous.log"));
        }
        let log = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)
            .map_err(|_| "无法创建服务日志")?;
        let mut command = Command::new(&self.python);
        command
            .arg("-B")
            .arg(self.source.join("desktop_entry.py"))
            .arg("--data-dir")
            .arg(&self.data)
            .current_dir(&self.source)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::from(log));
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }
        let mut child = command.spawn().map_err(|_| {
            format!(
                "无法启动本地服务，请检查运行环境：{}",
                self.python.display()
            )
        })?;
        let stdout = child.stdout.take().ok_or("无法读取服务启动状态")?;
        let (sender, receiver) = mpsc::channel();
        thread::spawn(move || {
            use std::io::Read;
            let mut line = String::new();
            let result = BufReader::new(stdout)
                .take(8192)
                .read_line(&mut line)
                .map_err(|_| "无法读取服务启动响应".to_string())
                .and_then(|_| ready_endpoint(&line));
            let _ = sender.send(result);
        });
        let ready = receiver
            .recv_timeout(Duration::from_secs(20))
            .map_err(|_| "服务启动超时".to_string())
            .and_then(|result| result);
        match ready {
            Ok(url) if child.try_wait().ok().flatten().is_none() => {
                *process = Some((child, url.clone()));
                Ok(url)
            }
            result => {
                finish(&mut child);
                Err(format!(
                    "{}。日志：{}",
                    result.err().unwrap_or("服务已退出".into()),
                    log_path.display()
                ))
            }
        }
    }

    pub fn stop(&self) {
        self.stopping.store(true, Ordering::SeqCst);
        if let Ok(mut process) = self.process.lock() {
            if let Some((mut child, _)) = process.take() {
                finish(&mut child);
            }
        }
    }
}

fn finish(child: &mut Child) {
    // Only this owned child's pipe is closed. No port-based or global process kill.
    drop(child.stdin.take());
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            _ if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return;
            }
            _ => thread::sleep(Duration::from_millis(100)),
        }
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_versioned_loopback_endpoints() {
        assert_eq!(
            ready_endpoint(
                r#"{"protocol":1,"base_url":"http://127.0.0.1:12345/api/v1/workspace"}"#
            )
            .unwrap(),
            "http://127.0.0.1:12345/api/v1/workspace"
        );
        for line in [
            "",
            r#"{"protocol":2,"base_url":"http://127.0.0.1:8/api/v1/workspace"}"#,
            r#"{"protocol":1,"base_url":"http://example.com:8/api/v1/workspace"}"#,
            r#"{"protocol":1,"base_url":"http://127.0.0.1:0/api/v1/workspace"}"#,
        ] {
            assert!(ready_endpoint(line).is_err());
        }
    }

    #[test]
    fn real_backend_reuses_owned_process_then_restarts() {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../..")
            .canonicalize()
            .unwrap();
        let data = root
            .join(".runtime")
            .join(format!("desktop-rust-{}", std::process::id()));
        let backend = Backend::new(root.join(".runtime/python/python.exe"), root, data);
        let first = backend.endpoint().unwrap();
        assert_eq!(backend.endpoint().unwrap(), first);
        {
            let mut state = backend.process.lock().unwrap();
            let child = &mut state.as_mut().unwrap().0;
            child.kill().unwrap();
            child.wait().unwrap();
        }
        assert!(backend.endpoint().unwrap().starts_with("http://127.0.0.1:"));
        backend.stop();
        assert!(backend.process.lock().unwrap().is_none());
        assert!(backend.endpoint().is_err());
    }
}
