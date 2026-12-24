#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    io::{BufRead, BufReader, Write},
    path::PathBuf,
    process::{Command, Stdio},
};
use tauri::{ipc::Channel, AppHandle, Manager};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_updater::UpdaterExt;

fn legacy() -> Option<(PathBuf, PathBuf)> {
    let library = PathBuf::from(r"E:\Library");
    let data = PathBuf::from(r"E:\hl");
    (cfg!(windows) && library.is_dir() && data.is_dir()).then_some((library, data))
}

#[tauri::command]
fn default_library(app: AppHandle) -> Result<PathBuf, String> {
    if let Some((library, _)) = legacy() {
        return Ok(library);
    }
    let library = app.path().app_data_dir().map_err(|error| error.to_string())?.join("Library");
    std::fs::create_dir_all(&library).map_err(|error| error.to_string())?;
    Ok(library)
}

#[tauri::command]
async fn pick_path(app: AppHandle, mode: String, directory: PathBuf) -> Result<Option<PathBuf>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut picker = app.dialog().file();
        if let Some(window) = app.get_webview_window("main") {
            picker = picker.set_parent(&window);
        }
        if directory.is_dir() {
            picker = picker.set_directory(directory);
        }
        let choice = match mode.as_str() {
            "file" => picker.set_title("Выберите файл").blocking_pick_file(),
            "folder" => picker.set_title("Выберите папку библиотеки").blocking_pick_folder(),
            "library" => picker.set_title("Выберите корневую папку библиотеки").blocking_pick_folder(),
            "save" => picker.set_title("Сохранить результат")
                .set_file_name("hl-result.txt").add_filter("Текст", &["txt"]).blocking_save_file(),
            _ => return Err("Неизвестный тип диалога.".into()),
        };
        choice.map(|path| path.into_path().map_err(|error| error.to_string())).transpose()
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn engine(
    app: AppHandle, library: PathBuf, abbyy: bool, request: Value, events: Channel<Value>,
) -> Result<(), String> {
    if !library.is_absolute() || !library.is_dir() {
        return Err("Выберите существующую корневую папку библиотеки в настройках.".into());
    }
    let data = match legacy() {
        Some((original, data)) if original == library => data,
        _ => {
            let key: String = Sha256::digest(library.as_os_str().as_encoded_bytes())
                .iter().map(|byte| format!("{byte:02x}")).collect();
            app.path().app_data_dir().map_err(|error| error.to_string())?
                .join("libraries").join(key)
        }
    };
    let name = if cfg!(windows) { "hl-engine.exe" } else { "hl-engine" };
    let mut executable = app.path().resource_dir().map_err(|error| error.to_string())?.join("engine").join(name);
    if cfg!(debug_assertions) && !executable.is_file() {
        executable = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("engine").join(name);
    }
    tauri::async_runtime::spawn_blocking(move || {
        let mut command = Command::new(executable);
        command.env("HL_LIBRARY", library).env("HL_DATA", data)
            .env("HL_ABBYY", if abbyy { "1" } else { "0" })
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::inherit());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        let mut child = command.spawn().map_err(|error| format!("Не удалось запустить обработчик HL: {error}"))?;
        let mut input = child.stdin.take().ok_or("Нет входного канала обработчика.")?;
        let message = writeln!(input, "{request}").map_err(|error| error.to_string());
        drop(input);
        let output = child.stdout.take().ok_or("Нет выходного канала обработчика.")?;
        let mut failure_reported = false;
        let result = message.and_then(|()| {
            for line in BufReader::new(output).lines() {
                let line = line.map_err(|error| error.to_string())?;
                let packet: Value = serde_json::from_str(&line).map_err(|error| error.to_string())?;
                failure_reported |= packet["kind"] == "error";
                events.send(packet).map_err(|error| error.to_string())?;
            }
            Ok(())
        });
        if result.is_err() { let _ = child.kill(); }
        let status = child.wait().map_err(|error| error.to_string())?;
        result?;
        if !status.success() && !failure_reported {
            return Err(format!("Обработчик HL завершился: {status}"));
        }
        Ok(())
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn check_update(app: AppHandle) -> Result<Option<String>, String> {
    let updater = app.updater().map_err(|error| error.to_string())?;
    let update = updater.check().await.map_err(|error| error.to_string())?;
    Ok(update.map(|release| release.version))
}

#[tauri::command]
async fn install_update(app: AppHandle, version: String) -> Result<(), String> {
    let updater = app.updater().map_err(|error| error.to_string())?;
    let update = updater.check().await.map_err(|error| error.to_string())?
        .filter(|release| release.version == version)
        .ok_or("Доступная версия изменилась. Проверьте обновления ещё раз.")?;
    update.download_and_install(|_, _| {}, || {}).await.map_err(|error| error.to_string())?;
    app.restart();
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![default_library, pick_path, engine, check_update, install_update])
        .run(tauri::generate_context!())
        .expect("Не удалось запустить Home Library");
}
