#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    io::{BufRead, BufReader, Write},
    path::PathBuf,
    process::{Command, Stdio},
};
use tauri::{
    ipc::Channel,
    menu::{Menu, MenuBuilder, SubmenuBuilder},
    AppHandle, Emitter, Manager,
};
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
fn workspace_supported() -> bool {
    cfg!(windows)
}

fn legacy_data(app: &AppHandle, library: &PathBuf) -> Result<PathBuf, String> {
    if let Some((original, data)) = legacy() {
        if original == *library {
            return Ok(data);
        }
    }
    let key: String = Sha256::digest(library.as_os_str().as_encoded_bytes())
        .iter().map(|byte| format!("{byte:02x}")).collect();
    Ok(app.path().app_data_dir().map_err(|error| error.to_string())?.join("libraries").join(key))
}

#[tauri::command]
async fn pick_path(app: AppHandle, mode: String, directory: PathBuf) -> Result<Option<PathBuf>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let mut picker = app.dialog().file();
        let window = app.get_webview_window("main");
        if let Some(window) = &window {
            picker = picker.set_parent(window);
        }
        if directory.is_dir() {
            picker = picker.set_directory(directory);
        }
        let choice = match mode.as_str() {
            "file" => picker.set_title("Выберите файл").blocking_pick_file(),
            "folder" => picker.set_title("Выберите папку библиотеки").blocking_pick_folder(),
            "library" => picker.set_title("Выберите корневую папку библиотеки").blocking_pick_folder(),
            "workspace" => picker.set_title("Выберите рабочую папку HL").blocking_pick_folder(),
            "workspace-target" => picker.set_title("Выберите или создайте пустую рабочую папку HL").blocking_pick_folder(),
            "save" => picker.set_title("Сохранить результат")
                .set_file_name("hl-result.txt").add_filter("Текст", &["txt"]).blocking_save_file(),
            "save-csv" => picker.set_title("Выгрузить историю")
                .set_file_name("hl-history.csv").add_filter("CSV", &["csv"]).blocking_save_file(),
            _ => return Err("Неизвестный тип диалога.".into()),
        };
        #[cfg(windows)]
        if let Some(window) = window {
            let (focused, completion) = std::sync::mpsc::sync_channel(1);
            if window.with_webview(move |webview| {
                // WebView2's default focus reason is PROGRAMMATIC.
                let _ = unsafe { webview.controller().MoveFocus(Default::default()) };
                let _ = focused.send(());
            }).is_ok() {
                let _ = completion.recv_timeout(std::time::Duration::from_secs(1));
            }
        }
        choice.map(|path| path.into_path().map_err(|error| error.to_string())).transpose()
    }).await.map_err(|error| error.to_string())?
}

#[tauri::command]
async fn engine(
    app: AppHandle, library: PathBuf, abbyy: bool, portable: Option<bool>, request: Value, events: Channel<Value>,
) -> Result<(), String> {
    let models_only = matches!(request["operation"].as_str(),
        Some("connect" | "model-catalog" | "model-diagnose" | "model-test" | "model-pull"));
    let has_library = library.is_absolute() && library.is_dir();
    if !models_only && !has_library {
        return Err("Выберите существующую корневую папку библиотеки в настройках.".into());
    }
    let portable = portable.unwrap_or(false) && cfg!(windows);
    let data = if !has_library {
        app.path().app_data_dir().map_err(|error| error.to_string())?.join("ollama")
    } else if portable {
        library.join("Данные HL")
    } else {
        legacy_data(&app, &library)?
    };
    let previous_data = if request["operation"] == "workspace" && request["action"] == "migrate" {
        let previous = request["previousLibrary"].as_str().map(PathBuf::from)
            .filter(|path| path.is_absolute())
            .ok_or("Не указана папка библиотеки версии 1.0.0.")?;
        Some(legacy_data(&app, &previous)?)
    } else {
        None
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
            .env("HL_WORKSPACE", if portable { "1" } else { "0" })
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::inherit());
        if let Some(previous_data) = previous_data {
            command.env("HL_PREVIOUS_DATA", previous_data);
        }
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

fn main_menu(app: &AppHandle) -> tauri::Result<Menu<tauri::Wry>> {
    let label = |text: &str| if cfg!(target_os = "macos") { text.replace('&', "") } else { text.to_owned() };
    let file = SubmenuBuilder::new(app, label("&Файл"))
        .text("open-file", label("Открыть &файл…"))
        .text("open-folder", label("Открыть &папку…"));
    #[cfg(windows)]
    let file = file.separator()
        .text("create-workspace", label("&Создать рабочую папку…"))
        .text("attach-workspace", label("П&одключить существующую рабочую папку…"))
        .text("migrate-workspace", label("П&еренести библиотеку версии 1.0.0…"));
    let file = file
        .separator()
        .text("close-app", label("&Закрыть программу"))
        .build()?;
    let edit = SubmenuBuilder::new(app, label("&Правка"))
        .cut_with_text(label("&Вырезать"))
        .copy_with_text(label("&Копировать"))
        .paste_with_text(label("В&ставить"))
        .separator()
        .select_all_with_text(label("Выделить &всё"))
        .build()?;
    let settings = SubmenuBuilder::new(app, label("&Настройки"))
        .text("choose-model", label("Выбрать &модель…"))
        .text("check-ollama", label("Н&айти модели Ollama"))
        .text("model-catalog", label("&Загрузить модель…"))
        .text("library-settings", label("&Папка библиотеки…"))
        .text("other-settings", label("&Звуки и OCR…"))
        .build()?;
    let help = SubmenuBuilder::new(app, label("&Справка"))
        .text("check-updates", label("Проверить &обновления…"))
        .build()?;
    let menu = MenuBuilder::new(app);
    #[cfg(target_os = "macos")]
    let menu = menu.item(&SubmenuBuilder::new(app, "Home Library")
        .quit_with_text("Закрыть Home Library")
        .build()?);
    menu.items(&[&file, &edit, &settings, &help]).build()
}

fn main() {
    tauri::Builder::default()
        .menu(main_menu)
        .setup(|app| {
            #[cfg(target_os = "macos")]
            {
                app.set_activation_policy(tauri::ActivationPolicy::Regular);
                app.set_menu(main_menu(app.handle())?)?;
            }
            #[cfg(not(target_os = "macos"))]
            let _ = app;
            Ok(())
        })
        .on_menu_event(|app, event| match event.id().as_ref() {
            "close-app" => {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.close();
                }
            }
            command @ ("open-file" | "open-folder" | "choose-model" | "check-ollama"
            | "library-settings" | "other-settings" | "check-updates" | "model-catalog"
            | "create-workspace" | "attach-workspace" | "migrate-workspace") => {
                let _ = app.emit_to("main", "hl-menu-command", command);
            }
            _ => {}
        })
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![default_library, workspace_supported, pick_path, engine, check_update, install_update])
        .run(tauri::generate_context!())
        .expect("Не удалось запустить Home Library");
}
