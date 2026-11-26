#[tauri::command]
async fn pick_workspace_folder() -> Result<Option<String>, String> {
    // Run the blocking native dialog outside the UI thread.
    tauri::async_runtime::spawn_blocking(|| {
        rfd::FileDialog::new()
            .set_title("选择工作区")
            .pick_folder()
            .map(|path| path.to_string_lossy().to_string())
    })
    .await
    .map_err(|error| error.to_string())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let data = app.path().app_local_data_dir()?;
            #[cfg(debug_assertions)]
            let source = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../..")
                .canonicalize()?;
            #[cfg(not(debug_assertions))]
            let source = app.path().resource_dir()?.join("desktop-runtime");
            #[cfg(debug_assertions)]
            let python = source.join(".runtime/python/python.exe");
            #[cfg(not(debug_assertions))]
            let python = source.join("python/python.exe");
            app.manage(Backend::new(python, source, data));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            pick_workspace_folder,
            workspace_backend
        ])
        .build(tauri::generate_context!())
        .expect("failed to start workspace application");
    let stopping = AtomicBool::new(false);
    app.run(move |handle, event| {
        if let tauri::RunEvent::ExitRequested { api, code, .. } = event {
            if code.is_none() {
                api.prevent_exit();
                if !stopping.swap(true, Ordering::SeqCst) {
                    let handle = handle.clone();
                    std::thread::spawn(move || {
                        handle.state::<Backend>().stop();
                        handle.exit(0);
                    });
                }
            }
        }
    });
}
mod backend;
use backend::Backend;
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::Manager;

#[tauri::command]
async fn workspace_backend(app: tauri::AppHandle) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || app.state::<Backend>().endpoint())
        .await
        .map_err(|error| error.to_string())?
}
