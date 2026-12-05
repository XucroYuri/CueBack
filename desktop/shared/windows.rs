use std::net::IpAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use tauri::webview::NewWindowResponse;
use tauri::{App, AppHandle, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

pub(crate) fn next_label(prefix: &str) -> String {
    static NEXT_WINDOW: AtomicU64 = AtomicU64::new(1);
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

pub(crate) fn require_launcher(window: &WebviewWindow, message: &str) -> Result<(), String> {
    if window.label() == "launcher" && launcher_page(&window.url().map_err(|e| e.to_string())?) {
        Ok(())
    } else {
        Err(message.into())
    }
}

pub(crate) fn open_launcher(
    app: &App,
    title: &str,
    height: f64,
    min_height: f64,
) -> tauri::Result<()> {
    WebviewWindowBuilder::new(
        app,
        "launcher",
        WebviewUrl::App(PathBuf::from("index.html")),
    )
    .title(title)
    .inner_size(660.0, height)
    .min_inner_size(360.0, min_height)
    .on_navigation(launcher_page)
    .on_new_window(|_, _| NewWindowResponse::Deny)
    .build()?;
    Ok(())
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

fn team_navigation(url: &Url) -> impl Fn(&Url) -> bool + Send + 'static {
    let origin = url.origin();
    move |target| {
        matches!(target.scheme(), "http" | "https")
            && target.origin() == origin
            && target.username().is_empty()
            && target.password().is_none()
    }
}

pub(crate) fn open_team(
    app: &AppHandle,
    address: &str,
    _windows_drag_and_drop: bool,
) -> Result<(), String> {
    let url = team_url(address)?;
    let title = format!("CueBack · {}", url.origin().ascii_serialization());
    let permits = team_navigation(&url);
    // Team windows have their own cookie store and no IPC capability.
    let builder = WebviewWindowBuilder::new(app, next_label("team"), WebviewUrl::External(url))
        .title(title)
        .inner_size(1280.0, 800.0)
        .min_inner_size(620.0, 440.0)
        .incognito(true)
        .on_navigation(permits)
        .on_new_window(|_, _| NewWindowResponse::Deny);
    #[cfg(windows)]
    let builder = builder.drag_and_drop(_windows_drag_and_drop);
    builder
        .build()
        .map(|_| ())
        .map_err(|e| format!("无法打开团队媒体库。{e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn launcher_embeds_its_script_and_stylesheets() {
        let context: tauri::Context<tauri::Wry> = tauri::generate_context!();
        let assets = context.assets();
        let html = assets.get(&"/index.html".into()).unwrap();
        let html = std::str::from_utf8(&html).unwrap();
        for (attribute, file) in [
            ("href", "launcher-base.css"),
            ("href", "launcher.css"),
            ("src", "launcher.js"),
        ] {
            assert!(html.contains(&format!("{attribute}=\"{file}\"")));
            assert!(assets.get(&format!("/{file}").into()).is_some());
        }
    }

    #[test]
    fn window_labels_have_unique_sequence_numbers_across_concurrent_launches() {
        let numbers = std::thread::scope(|scope| {
            let workers: Vec<_> = (0..8)
                .map(|worker| {
                    scope.spawn(move || {
                        let prefix = if worker % 2 == 0 { "personal" } else { "team" };
                        (0..32)
                            .map(|_| {
                                let label = next_label(prefix);
                                let (kind, number) = label.split_once('-').unwrap();
                                assert_eq!(kind, prefix);
                                number.parse::<u64>().unwrap()
                            })
                            .collect::<Vec<_>>()
                    })
                })
                .collect();
            workers
                .into_iter()
                .flat_map(|worker| worker.join().unwrap())
                .collect::<std::collections::HashSet<_>>()
        });
        assert_eq!(numbers.len(), 8 * 32);
        assert!(!numbers.contains(&0));
    }

    #[test]
    fn team_address_keeps_credentials_out_of_urls() {
        for address in [
            "https://media.example/team/",
            "http://192.168.1.8:8080",
            "http://[::1]:8080",
        ] {
            assert!(team_url(address).is_ok(), "{address}");
        }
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
        let permits = team_navigation(&team_url("https://media.example/team/").unwrap());
        for target in [
            "https://media.example/",
            "https://media.example/team/player",
            "https://media.example/team/player#cue",
            "https://media.example/team/player?clip=1",
            "https://MEDIA.EXAMPLE:443/team/player",
        ] {
            assert!(permits(&Url::parse(target).unwrap()), "{target}");
        }
        for target in [
            "http://media.example/team/player",
            "https://other.example/",
            "https://media.example:8443/",
            "https://user@media.example/",
            "file:///etc/passwd",
            "javascript:void(0)",
        ] {
            assert!(!permits(&Url::parse(target).unwrap()), "{target}");
        }
    }

    #[test]
    fn only_the_bundled_launcher_entry_is_trusted() {
        let origin = if cfg!(windows) {
            "http://tauri.localhost"
        } else {
            "tauri://localhost"
        };
        assert!(launcher_page(
            &Url::parse(&format!("{origin}/index.html")).unwrap()
        ));
        for suffix in ["/other.html", "/index.html?next=1", ":9000/index.html"] {
            assert!(!launcher_page(
                &Url::parse(&format!("{origin}{suffix}")).unwrap()
            ));
        }
    }
}
