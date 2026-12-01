use command_group::{CommandGroup, GroupChild};
use serde::{Deserialize, Serialize};
use std::env;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::Duration;
use tauri::{AppHandle, Manager, Url};
use tokio::sync::{oneshot, Mutex as AsyncMutex};

const START_TIMEOUT: Duration = Duration::from_secs(45);
const MAX_HELLO: usize = 8192;
const MODEL_SETTINGS_FILE: &str = "launcher.json";
const MODEL_SETTINGS_VERSION: u8 = 1;
const MAX_MODEL_SETTINGS: u64 = 16 * 1024;
const HELLO_ERROR: &str =
    "个人助手未返回有效的本机启动链接。请检查 FFmpeg、ffprobe 和已配置的模型文件。";

static NEXT_SETTINGS_TEMP: AtomicU64 = AtomicU64::new(0);

type Startup = oneshot::Receiver<Result<Url, String>>;

#[derive(Deserialize)]
struct Hello {
    url: String,
}

#[derive(Debug, Deserialize, Serialize)]
struct DesktopSettings {
    version: u8,
    #[serde(default)]
    model: Option<PathBuf>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum ModelState {
    Unset,
    Ready,
    Missing,
    Invalid,
    Error,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelStatus {
    pub state: ModelState,
    pub path: Option<String>,
    pub file_name: Option<String>,
    pub message: String,
}

impl ModelStatus {
    fn unset() -> Self {
        Self {
            state: ModelState::Unset,
            path: None,
            file_name: None,
            message: "未绑定语义模型。仍可检索片名与字幕；CueBack 不会自动下载模型。".into(),
        }
    }

    fn ready(path: &Path) -> Self {
        Self {
            state: ModelState::Ready,
            path: path.to_str().map(str::to_owned),
            file_name: path
                .file_name()
                .map(|name| name.to_string_lossy().into_owned()),
            message: "模型已绑定，打开个人媒体库时加载。".into(),
        }
    }

    fn problem(state: ModelState, path: &Path, message: String) -> Self {
        Self {
            state,
            path: Some(path.to_string_lossy().into_owned()),
            file_name: path
                .file_name()
                .map(|name| name.to_string_lossy().into_owned()),
            message,
        }
    }

    fn config_error() -> Self {
        Self {
            state: ModelState::Error,
            path: None,
            file_name: None,
            message: "模型绑定配置无法读取。请重新选择模型或清除绑定。".into(),
        }
    }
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

fn settings_path(directory: &Path) -> PathBuf {
    directory.join(MODEL_SETTINGS_FILE)
}

fn read_settings(directory: &Path) -> Result<Option<DesktopSettings>, String> {
    let path = settings_path(directory);
    let metadata = match fs::symlink_metadata(&path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(format!("无法读取模型绑定配置。{error}")),
    };
    if !metadata.file_type().is_file() {
        return Err("模型绑定配置不是普通文件。".into());
    }
    if metadata.len() > MAX_MODEL_SETTINGS {
        return Err("模型绑定配置超出允许大小。".into());
    }
    let data = fs::read(&path).map_err(|error| format!("无法读取模型绑定配置。{error}"))?;
    if data.len() as u64 > MAX_MODEL_SETTINGS {
        return Err("模型绑定配置超出允许大小。".into());
    }
    let settings: DesktopSettings =
        serde_json::from_slice(&data).map_err(|_| "模型绑定配置格式无效。".to_owned())?;
    if settings.version != MODEL_SETTINGS_VERSION {
        return Err("模型绑定配置版本不受支持。".into());
    }
    Ok(Some(settings))
}

fn inspect_model_path(path: &Path) -> Result<PathBuf, ModelStatus> {
    let extension_ok = path
        .extension()
        .and_then(|extension| extension.to_str())
        .is_some_and(|extension| extension.eq_ignore_ascii_case("litertlm"));
    if !path.is_absolute() || !extension_ok {
        return Err(ModelStatus::problem(
            ModelState::Invalid,
            path,
            "请选择绝对路径下的普通 .litertlm 模型文件。".into(),
        ));
    }
    let metadata = match fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            return Err(ModelStatus::problem(
                ModelState::Missing,
                path,
                "已绑定的模型文件不存在。请重新选择或清除绑定。".into(),
            ));
        }
        Err(error) => {
            return Err(ModelStatus::problem(
                ModelState::Invalid,
                path,
                format!("无法检查模型文件：{error}"),
            ));
        }
    };
    if !metadata.file_type().is_file() {
        return Err(ModelStatus::problem(
            ModelState::Invalid,
            path,
            "模型必须是普通 .litertlm 文件，不能是目录或符号链接。".into(),
        ));
    }
    let mut signature = [0_u8; 8];
    File::open(path)
        .and_then(|mut file| file.read_exact(&mut signature))
        .map_err(|error| {
            ModelStatus::problem(
                ModelState::Invalid,
                path,
                format!("无法读取模型文件头：{error}"),
            )
        })?;
    if signature != *b"LITERTLM" {
        return Err(ModelStatus::problem(
            ModelState::Invalid,
            path,
            "模型文件缺少有效的 LiteRT-LM 文件头。".into(),
        ));
    }
    let canonical = fs::canonicalize(path).map_err(|error| {
        ModelStatus::problem(
            ModelState::Invalid,
            path,
            format!("无法解析模型文件路径：{error}"),
        )
    })?;
    if canonical.to_str().is_none() {
        return Err(ModelStatus::problem(
            ModelState::Invalid,
            path,
            "模型路径无法用 UTF-8 表示。".into(),
        ));
    }
    Ok(canonical)
}

fn model_status_at(directory: &Path) -> ModelStatus {
    match read_settings(directory) {
        Ok(Some(DesktopSettings {
            model: Some(path), ..
        })) => match inspect_model_path(&path) {
            Ok(canonical) => ModelStatus::ready(&canonical),
            Err(status) => status,
        },
        Ok(_) => ModelStatus::unset(),
        Err(_) => ModelStatus::config_error(),
    }
}

fn bound_model_for_launch_at(directory: &Path) -> Result<Option<PathBuf>, String> {
    let settings = read_settings(directory)
        .map_err(|_| "模型绑定配置无法读取。请重新选择模型或清除绑定。".to_owned())?;
    let Some(path) = settings.and_then(|settings| settings.model) else {
        return Ok(None);
    };
    inspect_model_path(&path)
        .map(Some)
        .map_err(|status| status.message)
}

fn write_settings(directory: &Path, model: Option<&Path>) -> Result<(), String> {
    fs::create_dir_all(directory).map_err(|error| format!("无法建立本机数据目录。{error}"))?;
    let settings = DesktopSettings {
        version: MODEL_SETTINGS_VERSION,
        model: model.map(Path::to_path_buf),
    };
    let mut body =
        serde_json::to_vec(&settings).map_err(|error| format!("无法编码模型绑定配置。{error}"))?;
    body.push(b'\n');
    if body.len() as u64 > MAX_MODEL_SETTINGS {
        return Err("模型绑定配置超出允许大小。".into());
    }

    let (mut file, temporary) = create_settings_temp(directory)?;
    let result = (|| {
        file.write_all(&body)
            .and_then(|_| file.sync_all())
            .map_err(|error| format!("无法写入模型绑定配置。{error}"))?;
        drop(file);
        replace_file(&temporary, &settings_path(directory))
            .map_err(|error| format!("无法保存模型绑定配置。{error}"))?;
        sync_directory(directory).map_err(|error| format!("无法同步模型绑定配置。{error}"))
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temporary);
    }
    result
}

fn create_settings_temp(directory: &Path) -> Result<(File, PathBuf), String> {
    for _ in 0..32 {
        let sequence = NEXT_SETTINGS_TEMP.fetch_add(1, Ordering::Relaxed);
        let temporary = directory.join(format!(
            ".{MODEL_SETTINGS_FILE}.{}.{sequence}.tmp",
            std::process::id()
        ));
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&temporary) {
            Ok(file) => return Ok((file, temporary)),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(format!("无法建立模型绑定配置临时文件。{error}")),
        }
    }
    Err("无法建立唯一的模型绑定配置临时文件。".into())
}

#[cfg(unix)]
fn replace_file(source: &Path, destination: &Path) -> io::Result<()> {
    fs::rename(source, destination)
}

#[cfg(windows)]
fn replace_file(source: &Path, destination: &Path) -> io::Result<()> {
    use std::os::windows::ffi::OsStrExt;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn MoveFileExW(
            existing_file_name: *const u16,
            new_file_name: *const u16,
            flags: u32,
        ) -> i32;
    }

    const MOVEFILE_REPLACE_EXISTING: u32 = 0x1;
    const MOVEFILE_WRITE_THROUGH: u32 = 0x8;

    let source: Vec<u16> = source
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let destination: Vec<u16> = destination
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect();
    let result = unsafe {
        MoveFileExW(
            source.as_ptr(),
            destination.as_ptr(),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
    };
    if result == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(unix)]
fn sync_directory(directory: &Path) -> io::Result<()> {
    File::open(directory)?.sync_all()
}

#[cfg(not(unix))]
fn sync_directory(_directory: &Path) -> io::Result<()> {
    Ok(())
}

fn service_args(data_dir: &Path, model: Option<&Path>) -> Vec<OsString> {
    let mut args: Vec<OsString> = ["serve", "--host", "127.0.0.1", "--port", "0", "--data-dir"]
        .into_iter()
        .map(OsString::from)
        .collect();
    args.push(data_dir.as_os_str().to_owned());
    if let Some(model) = model {
        args.push(OsString::from("--model"));
        args.push(model.as_os_str().to_owned());
    }
    args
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
    pub fn model_status(app: &AppHandle) -> ModelStatus {
        match app.path().app_local_data_dir() {
            Ok(directory) => model_status_at(&directory),
            Err(_) => ModelStatus::config_error(),
        }
    }

    pub fn select_model(app: &AppHandle, path: &Path) -> Result<ModelStatus, String> {
        let directory = app.path().app_local_data_dir().map_err(|e| e.to_string())?;
        let canonical = inspect_model_path(path).map_err(|status| status.message)?;
        write_settings(&directory, Some(&canonical))?;
        Ok(model_status_at(&directory))
    }

    pub fn clear_model(app: &AppHandle) -> Result<ModelStatus, String> {
        let directory = app.path().app_local_data_dir().map_err(|e| e.to_string())?;
        write_settings(&directory, None)?;
        Ok(model_status_at(&directory))
    }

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
        let model = bound_model_for_launch_at(&data)?;
        let mut command = program(app)?;
        command
            .args(service_args(&data, model.as_deref()))
            .env("PATH", tool_path()?)
            .env_remove("CUEBACK_MODEL")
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
    use std::sync::atomic::AtomicU64;

    static NEXT_TEST_DIR: AtomicU64 = AtomicU64::new(0);

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(name: &str) -> Self {
            let id = NEXT_TEST_DIR.fetch_add(1, Ordering::Relaxed);
            let path = env::temp_dir().join(format!(
                "cueback-desktop-{name}-{}-{id}",
                std::process::id()
            ));
            fs::create_dir_all(&path).unwrap();
            Self(path)
        }

        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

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

    #[test]
    fn service_args_add_only_the_saved_model_path() {
        let data = Path::new("/tmp/cueback data");
        let model = Path::new("/tmp/model files/embedding.litertlm");
        assert_eq!(
            service_args(data, None),
            vec![
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--data-dir",
                "/tmp/cueback data"
            ]
            .into_iter()
            .map(OsString::from)
            .collect::<Vec<_>>()
        );
        assert_eq!(
            service_args(data, Some(model)),
            vec![
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--data-dir",
                "/tmp/cueback data",
                "--model",
                "/tmp/model files/embedding.litertlm"
            ]
            .into_iter()
            .map(OsString::from)
            .collect::<Vec<_>>()
        );
    }

    #[test]
    fn model_binding_accepts_only_regular_litertlm_files() {
        let temporary = TempDir::new("model-validation");
        let model = temporary.path().join("Embedding.LITERTLM");
        fs::write(&model, b"LITERTLM-test").unwrap();
        assert_eq!(
            inspect_model_path(&model).unwrap(),
            fs::canonicalize(&model).unwrap()
        );

        let wrong_extension = temporary.path().join("embedding.bin");
        fs::write(&wrong_extension, b"not a model").unwrap();
        assert_eq!(
            inspect_model_path(&wrong_extension).unwrap_err().state,
            ModelState::Invalid
        );

        let wrong_header = temporary.path().join("fake.litertlm");
        fs::write(&wrong_header, b"not a LiteRT-LM model").unwrap();
        let status = inspect_model_path(&wrong_header).unwrap_err();
        assert_eq!(status.state, ModelState::Invalid);
        assert!(status.message.contains("文件头"));

        let directory = temporary.path().join("folder.litertlm");
        fs::create_dir(&directory).unwrap();
        assert_eq!(
            inspect_model_path(&directory).unwrap_err().state,
            ModelState::Invalid
        );

        let absent = temporary.path().join("absent.litertlm");
        assert_eq!(
            inspect_model_path(&absent).unwrap_err().state,
            ModelState::Missing
        );

        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            let link = temporary.path().join("linked.litertlm");
            symlink(&model, &link).unwrap();
            assert_eq!(
                inspect_model_path(&link).unwrap_err().state,
                ModelState::Invalid
            );
        }
    }

    #[test]
    fn model_binding_is_persisted_atomically_and_can_be_replaced() {
        let temporary = TempDir::new("model-persistence");
        let first = temporary.path().join("first.litertlm");
        let second = temporary.path().join("second.litertlm");
        fs::write(&first, b"LITERTLM-first").unwrap();
        fs::write(&second, b"LITERTLM-second").unwrap();

        let first_canonical = inspect_model_path(&first).unwrap();
        write_settings(temporary.path(), Some(&first_canonical)).unwrap();
        let saved: serde_json::Value =
            serde_json::from_slice(&fs::read(settings_path(temporary.path())).unwrap()).unwrap();
        assert_eq!(saved["version"], MODEL_SETTINGS_VERSION);
        assert_eq!(
            saved["model"].as_str().map(Path::new),
            Some(first_canonical.as_path())
        );
        assert_eq!(model_status_at(temporary.path()).state, ModelState::Ready);

        let second_canonical = inspect_model_path(&second).unwrap();
        write_settings(temporary.path(), Some(&second_canonical)).unwrap();
        assert_eq!(
            bound_model_for_launch_at(temporary.path()).unwrap(),
            Some(second_canonical)
        );
        assert!(fs::read_dir(temporary.path()).unwrap().all(|entry| !entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .ends_with(".tmp")));
    }

    #[test]
    fn missing_and_cleared_models_are_never_silently_ignored() {
        let temporary = TempDir::new("model-missing");
        let model = temporary.path().join("gone.litertlm");
        fs::write(&model, b"LITERTLM-test").unwrap();
        write_settings(temporary.path(), Some(&inspect_model_path(&model).unwrap())).unwrap();
        fs::remove_file(&model).unwrap();

        assert_eq!(model_status_at(temporary.path()).state, ModelState::Missing);
        let error = bound_model_for_launch_at(temporary.path()).unwrap_err();
        assert!(error.contains("不存在"));
        assert!(error.contains("重新选择或清除"));

        write_settings(temporary.path(), None).unwrap();
        assert_eq!(model_status_at(temporary.path()).state, ModelState::Unset);
        assert_eq!(bound_model_for_launch_at(temporary.path()).unwrap(), None);
    }

    #[test]
    fn malformed_or_relative_bindings_do_not_disable_the_model_by_accident() {
        let temporary = TempDir::new("model-invalid-config");
        fs::write(
            settings_path(temporary.path()),
            br#"{"version":1,"model":"relative/model.litertlm"}"#,
        )
        .unwrap();
        assert_eq!(model_status_at(temporary.path()).state, ModelState::Invalid);
        assert!(bound_model_for_launch_at(temporary.path()).is_err());

        fs::write(settings_path(temporary.path()), b"not json").unwrap();
        assert_eq!(model_status_at(temporary.path()).state, ModelState::Error);
        assert!(bound_model_for_launch_at(temporary.path()).is_err());
    }

    #[test]
    fn oversized_model_settings_are_rejected() {
        let temporary = TempDir::new("model-large-config");
        fs::write(
            settings_path(temporary.path()),
            vec![b'x'; MAX_MODEL_SETTINGS as usize + 1],
        )
        .unwrap();
        assert_eq!(model_status_at(temporary.path()).state, ModelState::Error);
        assert!(bound_model_for_launch_at(temporary.path()).is_err());
    }
}
