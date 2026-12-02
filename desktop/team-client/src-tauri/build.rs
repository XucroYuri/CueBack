fn main() {
    let attributes = tauri_build::Attributes::new()
        .app_manifest(tauri_build::AppManifest::new().commands(&["connect_team"]));
    tauri_build::try_build(attributes).expect("build CueBack team desktop context");
}
