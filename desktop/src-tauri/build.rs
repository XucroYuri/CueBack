fn main() {
    let attributes =
        tauri_build::Attributes::new().app_manifest(tauri_build::AppManifest::new().commands(&[
            "start_personal",
            "connect_team",
            "choose_library",
        ]));
    tauri_build::try_build(attributes).expect("build CueBack desktop context");
}
