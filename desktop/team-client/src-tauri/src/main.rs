#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use tauri::webview::NewWindowResponse;
use tauri::{
    AppHandle, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};

static NEXT_WINDOW: AtomicUsize = AtomicUsize::new(1);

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
        Err("请从 CueBack 团队版启动器连接团队服务。".into())
    }
}

fn team_url(address: &str) -> Result<Url, String> {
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

fn permitted_team_navigation(target: &Url, origin: &str) -> bool {
    matches!(target.scheme(), "http" | "https")
        && target.origin().ascii_serialization() == origin
        && target.username().is_empty()
        && target.password().is_none()
}

#[tauri::command]
fn connect_team(window: WebviewWindow, app: AppHandle, address: String) -> Result<(), String> {
    require_launcher(&window)?;
    let url = team_url(&address)?;
    let origin = url.origin().ascii_serialization();
    // The team webview has no capability and therefore no IPC or file picker access.
    let builder = WebviewWindowBuilder::new(&app, next_label("team"), WebviewUrl::External(url))
        .title(format!("CueBack · {origin}"))
        .inner_size(1280.0, 800.0)
        .min_inner_size(620.0, 440.0)
        .incognito(true)
        .on_navigation(move |target| permitted_team_navigation(target, &origin))
        .on_new_window(|_, _| NewWindowResponse::Deny);
    #[cfg(windows)]
    let builder = builder.drag_and_drop(false);
    builder
        .build()
        .map_err(|e| format!("无法打开团队媒体库。{e}"))?;
    Ok(())
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![connect_team])
        .setup(|app| {
            WebviewWindowBuilder::new(
                app,
                "launcher",
                WebviewUrl::App(PathBuf::from("index.html")),
            )
            .title("CueBack 团队版")
            .inner_size(660.0, 560.0)
            .min_inner_size(360.0, 440.0)
            .on_navigation(launcher_page)
            .on_new_window(|_, _| NewWindowResponse::Deny)
            .build()?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("initialize CueBack team desktop")
        .run(|app, event| match event {
            RunEvent::WindowEvent {
                label,
                event: WindowEvent::Destroyed,
                ..
            } if label == "launcher" => app.exit(0),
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
        assert!(team_url("http://[::1]:8080").is_ok());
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
            assert!(team_url(address).is_err(), "{address}");
        }
    }

    #[test]
    fn team_navigation_stays_on_the_selected_origin() {
        let origin = Url::parse("https://media.example/team/")
            .unwrap()
            .origin()
            .ascii_serialization();
        for target in [
            "https://media.example/",
            "https://media.example/team/player",
            "https://media.example/team/player#cue",
            "https://media.example/team/player?clip=1",
        ] {
            assert!(permitted_team_navigation(
                &Url::parse(target).unwrap(),
                &origin
            ));
        }
        for target in [
            "http://media.example/team/player",
            "https://other.example/",
            "https://media.example:8443/",
            "https://user@media.example/",
            "file:///etc/passwd",
            "javascript:void(0)",
        ] {
            assert!(!permitted_team_navigation(
                &Url::parse(target).unwrap(),
                &origin
            ));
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
