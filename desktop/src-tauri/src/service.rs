use command_group::{CommandGroup, GroupChild};
use serde::Deserialize;
use std::env;
use std::io::{self, BufRead, BufReader, Read};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;
use tauri::{AppHandle, Manager, Url};
use tokio::sync::{oneshot, Mutex as AsyncMutex};

const START_TIMEOUT: Duration = Duration::from_secs(45);
const MAX_HELLO: usize = 8192;
const HELLO_ERROR: &str =
    "个人助手未返回有效的本机启动链接。请检查 FFmpeg、ffprobe 和已配置的模型文件。";

type Startup = oneshot::Receiver<Result<Url, String>>;

#[derive(Deserialize)]
struct Hello {
    url: String,
}

fn launch_url(line: &[u8]) -> Result<Url, String> {
    if line.len() > MAX_HELLO || !line.ends_with(b"\n") {
        return Err(HELLO_ERROR.into());
    }
    let hello: Hello = serde_json::from_slice(line).map_err(|_| HELLO_ERROR)?;
    let url = Url::parse(&hello.url).map_err(|_| HELLO_ERROR)?;
    if url.scheme() != "http"
        || url.host_str() != Some("127.0.0.1")
        || url.port().unwrap_or(0) == 0
        || !url.username().is_empty()
        || url.password().is_some()
        || url.fragment().is_some()
        || url.path() != "/launch"
        || !url
            .query_pairs()
            .any(|(key, value)| key == "ticket" && !value.is_empty())
    {
        return Err(HELLO_ERROR.into());
    }
    Ok(url)
}

struct Session {
    label: String,
    port: Option<u16>,
    process: GroupChild,
}

impl Session {
    fn running(&mut self) -> bool {
        // Check the service itself, even when a transcoder outlives it.
        matches!(self.process.inner().try_wait(), Ok(None))
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        // The process group / Job Object includes probes, previews and encoders.
        let _ = self.process.kill();
        let _ = self.process.wait();
    }
}

#[derive(Default)]
struct State {
    session: Option<Session>,
    exiting: bool,
}

#[derive(Default)]
pub struct PersonalService {
    pub launch_gate: AsyncMutex<()>,
    state: Mutex<State>,
}

fn program(app: &AppHandle) -> Result<Command, String> {
    let resources = app.path().resource_dir().map_err(|e| e.to_string())?;
    let packaged = resources
        .join("sidecar")
        .join(format!("cueback-service{}", env::consts::EXE_SUFFIX));
    if packaged.is_file() {
        return Ok(Command::new(packaged));
    }
    #[cfg(debug_assertions)]
    {
        let interpreter = env::var_os("CUEBACK_PYTHON").unwrap_or_else(|| {
            if cfg!(windows) {
                "python".into()
            } else {
                "python3".into()
            }
        });
        let mut command = Command::new(interpreter);
        command
            .current_dir(std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."))
            .args(["-m", "cueback"]);
        Ok(command)
    }
    #[cfg(not(debug_assertions))]
    Err("安装包缺少个人助手，请重新安装 CueBack。".into())
}

fn tool_path() -> Result<std::ffi::OsString, String> {
    let mut paths = Vec::new();
    if let Some(dir) = env::var_os("CUEBACK_FFMPEG_DIR")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        paths.push(dir);
    }
    paths.extend(
        env::split_paths(&env::var_os("PATH").unwrap_or_default()).filter(|p| p.is_absolute()),
    );
    #[cfg(target_os = "macos")]
    paths.extend([
        PathBuf::from("/opt/homebrew/bin"),
        PathBuf::from("/usr/local/bin"),
    ]);
    #[cfg(windows)]
    {
        if let Some(local) = env::var_os("LOCALAPPDATA") {
            paths.push(PathBuf::from(local).join("Microsoft/WinGet/Links"));
        }
        if let Some(choco) = env::var_os("ChocolateyInstall") {
            paths.push(PathBuf::from(choco).join("bin"));
        }
    }
    env::join_paths(paths).map_err(|e| e.to_string())
}

impl PersonalService {
    pub fn current(&self) -> Option<(String, bool)> {
        self.state
            .lock()
            .unwrap()
            .session
            .as_mut()
            .map(|s| (s.label.clone(), s.running()))
    }

    pub fn start(&self, app: &AppHandle, label: &str) -> Result<Startup, String> {
        let data = app.path().app_local_data_dir().map_err(|e| e.to_string())?;
        std::fs::create_dir_all(&data).map_err(|e| format!("无法建立本机数据目录。{e}"))?;
        let mut command = program(app)?;
        command
            .args(["serve", "--host", "127.0.0.1", "--port", "0", "--data-dir"])
            .arg(data)
            .env("PATH", tool_path()?)
            .env("PYTHONUNBUFFERED", "1")
            .env("CUEBACK_DESKTOP_PIPE", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        let mut state = self.state.lock().unwrap();
        if state.exiting || state.session.is_some() {
            return Err("启动器正在关闭或个人助手已经运行。".into());
        }
        #[cfg(windows)]
        let process = command
            .group()
            .kill_on_drop(true)
            .creation_flags(0x08000000)
            .spawn(); // CREATE_NO_WINDOW
        #[cfg(not(windows))]
        let process = command.group_spawn();
        let mut process = process.map_err(|e| format!("无法启动个人助手。{e}"))?;
        let stdout = process.inner().stdout.take().expect("piped stdout");
        state.session = Some(Session {
            label: label.to_owned(),
            port: None,
            process,
        });
        let (send, receive) = oneshot::channel();
        thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            let mut line = Vec::new();
            let result = reader
                .by_ref()
                .take(MAX_HELLO as u64 + 1)
                .read_until(b'\n', &mut line)
                .map_err(|_| HELLO_ERROR.to_owned())
                .and_then(|_| launch_url(&line));
            let _ = send.send(result);
            // Never log the first line: the ticket is a credential.
            let _ = io::copy(&mut reader, &mut io::sink());
        });
        Ok(receive)
    }

    pub async fn ready(&self, label: &str, receive: Startup) -> Result<Url, String> {
        let url = tokio::time::timeout(START_TIMEOUT, receive)
            .await
            .map_err(|_| "等待个人助手启动超时，请检查运行环境后重试。")?
            .map_err(|_| HELLO_ERROR)??;
        let mut state = self.state.lock().unwrap();
        let session = state
            .session
            .as_mut()
            .filter(|s| s.label == label)
            .ok_or(HELLO_ERROR)?;
        if !session.running() {
            return Err(HELLO_ERROR.into());
        }
        session.port = url.port();
        Ok(url)
    }

    pub fn permits(&self, label: &str, url: &Url) -> bool {
        let mut state = self.state.lock().unwrap();
        let Some(session) = state.session.as_mut() else {
            return false;
        };
        session.label == label
            && session.port.is_some()
            && session.port == url.port()
            && url.scheme() == "http"
            && url.host_str() == Some("127.0.0.1")
            && matches!(url.path(), "/" | "/index.html")
            && session.running()
    }

    pub fn close(&self, label: &str) {
        let mut state = self.state.lock().unwrap();
        if state.session.as_ref().is_some_and(|s| s.label == label) {
            state.session.take();
        }
    }

    pub fn shutdown(&self) {
        let mut state = self.state.lock().unwrap();
        state.exiting = true;
        state.session.take();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_only_the_helpers_loopback_handshake() {
        let valid = b"{\"url\":\"http://127.0.0.1:47001/launch?ticket=example\"}\n";
        assert_eq!(launch_url(valid).unwrap().port(), Some(47001));
        for address in [
            "https://127.0.0.1:7001/launch?ticket=x",
            "http://127.0.0.1:7001/",
            "http://other.local:7001/launch?ticket=x",
            "http://u@127.0.0.1:7001/launch?ticket=x",
            "http://127.0.0.1/launch?ticket=x",
            "http://127.0.0.1:7001/launch?ticket=",
        ] {
            let line = format!("{}\n", serde_json::json!({"url": address}));
            assert!(launch_url(line.as_bytes()).is_err());
        }
        assert!(launch_url(&valid[..valid.len() - 1]).is_err());
        assert!(launch_url(&vec![b'x'; MAX_HELLO + 1]).is_err());
    }
}
