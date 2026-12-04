#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[path = "../../../shared/windows.rs"]
mod shared_windows;

use std::sync::atomic::{AtomicUsize, Ordering};
use tauri::{AppHandle, RunEvent, WebviewWindow, WindowEvent};

static NEXT_WINDOW: AtomicUsize = AtomicUsize::new(1);

fn next_label(prefix: &str) -> String {
    format!("{prefix}-{}", NEXT_WINDOW.fetch_add(1, Ordering::Relaxed))
}

#[tauri::command]
fn connect_team(window: WebviewWindow, app: AppHandle, address: String) -> Result<(), String> {
    shared_windows::require_launcher(&window, "请从 CueBack 团队版启动器连接团队服务。")?;
    let url = shared_windows::team_url(&address)?;
    let builder = shared_windows::team_window(&app, next_label("team"), url);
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
            shared_windows::open_launcher(app, "CueBack 团队版", 560.0, 440.0)?;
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
