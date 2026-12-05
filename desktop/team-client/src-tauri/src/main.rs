#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[path = "../../../shared/windows.rs"]
mod shared_windows;

use tauri::{AppHandle, RunEvent, WebviewWindow, WindowEvent};

// Tauri cannot create a WebView2 window from a synchronous IPC command.
#[tauri::command]
async fn connect_team(
    window: WebviewWindow,
    app: AppHandle,
    address: String,
) -> Result<(), String> {
    shared_windows::require_launcher(&window, "请从 CueBack 团队版启动器连接团队服务。")?;
    shared_windows::open_team(&app, &address, false)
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
