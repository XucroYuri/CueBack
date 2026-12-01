#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod service;

use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use tauri::ipc::CapabilityBuilder;
use tauri::webview::NewWindowResponse;
use tauri::{
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_dialog::DialogExt;

use service::{ModelStatus, PersonalService};

static NEXT_WINDOW: AtomicU64 = AtomicU64::new(1);

fn next_label(prefix: &str) -> String {
    format!("{prefix}-{}", NEXT_WINDOW.fetch_add(1, Ordering::Relaxed))
}

fn launcher_page(url: &Url) -> bool {
    let trusted = if cfg!(windows) {
        url.scheme() == "http" && url.host_str() == Some("tauri.localhost")
    } else {
        url.scheme() == "tauri" && url.host_str() == Some("localhost")
    };
    trusted
        && url.port().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && url.query().is_none()
        && url.fragment().is_none()
        && matches!(url.path(), "" | "/" | "/index.html")
}

fn require_launcher(window: &WebviewWindow) -> Result<(), String> {
    if window.label() == "launcher" && launcher_page(&window.url().map_err(|e| e.to_string())?) {
        Ok(())
    } else {
        Err("请从 CueBack 启动器打开媒体库。".into())
    }
}

#[derive(Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
enum LauncherAction {
    Start,
    ModelStatus,
    ChooseModel,
    ClearModel,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct LauncherResponse {
    launched: bool,
    canceled: bool,
    model: ModelStatus,
}

impl LauncherResponse {
    fn launched(model: ModelStatus) -> Self {
        Self {
            launched: true,
            canceled: false,
            model,
        }
    }

    fn configured(model: ModelStatus) -> Self {
        Self {
            launched: false,
            canceled: false,
            model,
        }
    }

    fn canceled(model: ModelStatus) -> Self {
        Self {
            launched: false,
            canceled: true,
            model,
        }
    }
}

fn open_personal_window(app: &AppHandle, label: &str, launch_url: Url) -> Result<(), String> {
    let origin = launch_url.origin();
    app.add_capability(
        CapabilityBuilder::new(format!("picker-{label}"))
            .webview(label)
            .local(false)
            .remote(format!("{}/*", origin.ascii_serialization()))
            .permission("allow-choose-library"),
    )
    .map_err(|e| e.to_string())?;

    // Only install the small documented UI bridge in the personal window.
    WebviewWindowBuilder::new(app, label, WebviewUrl::External(launch_url))
        .title("CueBack · 个人媒体库")
        .inner_size(1280.0, 800.0)
        .min_inner_size(620.0, 440.0)
        .initialization_script(
            r#"
            Object.defineProperty(window, '__TAURI__', {
                value: { core: { invoke(command) {
                    if (command !== 'choose_library') return Promise.reject('Unsupported command');
                    return window.__TAURI_INTERNALS__.invoke('choose_library');
                } } }
            });
        "#,
        )
        .on_navigation(move |url| {
            url.origin() == origin && matches!(url.path(), "/launch" | "/" | "/index.html")
        })
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()
        .map_err(|e| format!("无法打开个人媒体库窗口。{e}"))?;
    Ok(())
}

#[tauri::command]
async fn start_personal(
    window: WebviewWindow,
    app: AppHandle,
    action: Option<LauncherAction>,
) -> Result<LauncherResponse, String> {
    require_launcher(&window)?;
    match action.unwrap_or(LauncherAction::Start) {
        LauncherAction::ModelStatus => {
            return Ok(LauncherResponse::configured(PersonalService::model_status(
                &app,
            )));
        }
        LauncherAction::ChooseModel => {
            let service = app.state::<PersonalService>();
            let _starting = service.launch_gate.lock().await;
            require_launcher(&window)?;
            let chosen = app
                .dialog()
                .file()
                .set_parent(&window)
                .set_title("选择本地 .litertlm 模型")
                .add_filter("LiteRT-LM 模型", &["litertlm"])
                .blocking_pick_file();
            require_launcher(&window)?;
            let Some(path) = chosen else {
                return Ok(LauncherResponse::canceled(PersonalService::model_status(
                    &app,
                )));
            };
            let path = path.into_path().map_err(|error| error.to_string())?;
            let model = PersonalService::select_model(&app, &path)?;
            return Ok(LauncherResponse::configured(model));
        }
        LauncherAction::ClearModel => {
            let service = app.state::<PersonalService>();
            let _starting = service.launch_gate.lock().await;
            require_launcher(&window)?;
            let model = PersonalService::clear_model(&app)?;
            return Ok(LauncherResponse::configured(model));
        }
        LauncherAction::Start => {}
    }

    let service = app.state::<PersonalService>();
    // Concurrent clicks and a second invocation during startup share one helper.
    let _starting = service.launch_gate.lock().await;
    require_launcher(&window)?;
    if let Some((label, running)) = service.current() {
        if let Some(personal) = app.get_webview_window(&label) {
            if running {
                personal.set_focus().map_err(|e| e.to_string())?;
                return Ok(LauncherResponse::launched(PersonalService::model_status(
                    &app,
                )));
            }
            personal.destroy().map_err(|e| e.to_string())?;
        }
        service.close(&label);
    }
    let label = next_label("personal");
    let startup = service.start(&app, &label)?;
    let result = service
        .ready(&label, startup)
        .await
        .and_then(|url| open_personal_window(&app, &label, url));
    if result.is_err() {
        service.close(&label);
    }
    result?;
    Ok(LauncherResponse::launched(PersonalService::model_status(
        &app,
    )))
}

#[tauri::command]
async fn choose_library(window: WebviewWindow, app: AppHandle) -> Result<Option<String>, String> {
    let service = app.state::<PersonalService>();
    let check = || {
        let url = window.url().map_err(|e| e.to_string())?;
        if service.permits(window.label(), &url) {
            Ok(())
        } else {
            Err("请重新打开个人媒体库后选择目录。".to_owned())
        }
    };
    check()?;
    let chosen = app
        .dialog()
        .file()
        .set_parent(&window)
        .set_title("选择媒体库文件夹")
        .blocking_pick_folder();
    check()?;
    chosen
        .map(|path| {
            path.into_path()
                .map_err(|e| e.to_string())?
                .into_os_string()
                .into_string()
                .map_err(|_| "此目录名无法用 UTF-8 表示。".to_owned())
        })
        .transpose()
}

fn team_url(address: &str) -> Result<Url, String> {
    use std::net::IpAddr;

    let url = Url::parse(address.trim())
        .map_err(|_| "请填写完整服务地址，例如 https://media.example.org。")?;
    if !matches!(url.scheme(), "https" | "http")
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("请填写服务地址，并在团队窗口输入连接凭证。".into());
    }
    if url.scheme() == "http" {
        let ip = url
            .host_str()
            .unwrap_or_default()
            .trim_matches(['[', ']'])
            .parse::<IpAddr>();
        let local = match ip {
            Ok(IpAddr::V4(ip)) => ip.is_private() || ip.is_loopback() || ip.is_link_local(),
            Ok(IpAddr::V6(ip)) => {
                ip.is_unique_local() || ip.is_loopback() || ip.is_unicast_link_local()
            }
            Err(_) => url.host_str() == Some("localhost"),
        };
        if !local {
            return Err("请使用 HTTPS。局域网测试可以使用服务的内网 IP 地址。".into());
        }
    }
    Ok(url)
}

#[tauri::command]
async fn connect_team(
    window: WebviewWindow,
    app: AppHandle,
    address: String,
) -> Result<(), String> {
    require_launcher(&window)?;
    let url = team_url(&address)?;
    let origin = url.origin();
    // Team content has its own cookie store and no local or remote capability.
    WebviewWindowBuilder::new(&app, next_label("team"), WebviewUrl::External(url))
        .title(format!("CueBack · {}", origin.ascii_serialization()))
        .inner_size(1280.0, 800.0)
        .min_inner_size(620.0, 440.0)
        .incognito(true)
        .on_navigation(move |target| {
            matches!(target.scheme(), "http" | "https")
                && target.origin() == origin
                && target.username().is_empty()
                && target.password().is_none()
        })
        .on_new_window(|_, _| NewWindowResponse::Deny)
        .build()
        .map_err(|e| format!("无法打开团队媒体库。{e}"))?;
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .manage(PersonalService::default())
        .invoke_handler(tauri::generate_handler![
            start_personal,
            connect_team,
            choose_library
        ])
        .setup(|app| {
            WebviewWindowBuilder::new(
                app,
                "launcher",
                WebviewUrl::App(PathBuf::from("index.html")),
            )
            .title("CueBack 闪回")
            .inner_size(660.0, 720.0)
            .min_inner_size(360.0, 540.0)
            .on_navigation(launcher_page)
            .on_new_window(|_, _| NewWindowResponse::Deny)
            .build()?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("initialize CueBack desktop")
        .run(|app, event| match event {
            RunEvent::WindowEvent {
                label,
                event: WindowEvent::Destroyed,
                ..
            } => {
                if label == "launcher" {
                    app.state::<PersonalService>().shutdown();
                    app.exit(0);
                } else {
                    app.state::<PersonalService>().close(&label);
                }
            }
            RunEvent::Exit => app.state::<PersonalService>().shutdown(),
            _ => {}
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn team_address_keeps_credentials_out_of_urls() {
        assert!(team_url("https://media.example/team/").is_ok());
        assert!(team_url("http://192.168.1.8:8080").is_ok());
        for address in [
            "file:///etc",
            "javascript:void(0)",
            "tauri://localhost",
            "http://media.example",
            "http://1.1.1.1",
            "https://user:p@media.example",
            "https://media.example?token=x",
            "https://media.example/#x",
        ] {
            assert!(team_url(address).is_err());
        }
    }

    #[test]
    fn launcher_actions_are_fixed_and_cannot_carry_paths() {
        for (source, expected) in [
            ("\"start\"", LauncherAction::Start),
            ("\"modelStatus\"", LauncherAction::ModelStatus),
            ("\"chooseModel\"", LauncherAction::ChooseModel),
            ("\"clearModel\"", LauncherAction::ClearModel),
        ] {
            assert_eq!(
                serde_json::from_str::<LauncherAction>(source).unwrap(),
                expected
            );
        }
        for source in [
            "\"custom\"",
            "{\"path\":\"/etc/passwd\"}",
            "\"choose_model\"",
            "null",
        ] {
            assert!(serde_json::from_str::<LauncherAction>(source).is_err());
        }
    }

    #[test]
    fn only_the_bundled_launcher_entry_is_trusted() {
        let (entry, other_page, with_query, with_port) = if cfg!(windows) {
            (
                "http://tauri.localhost/index.html",
                "http://tauri.localhost/other.html",
                "http://tauri.localhost/index.html?next=1",
                "http://tauri.localhost:9000/index.html",
            )
        } else {
            (
                "tauri://localhost/index.html",
                "tauri://localhost/other.html",
                "tauri://localhost/index.html?next=1",
                "tauri://localhost:9000/index.html",
            )
        };
        assert!(launcher_page(&Url::parse(entry).unwrap()));
        for address in [other_page, with_query, with_port] {
            assert!(!launcher_page(&Url::parse(address).unwrap()));
        }
    }
}
