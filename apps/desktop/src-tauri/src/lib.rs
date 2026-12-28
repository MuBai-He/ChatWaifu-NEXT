//! Thin Tauri host for ChatWaifu's desktop-pet and control-center surfaces.

mod assistant_device;
mod client_connection;
mod google_oauth;
mod runtime_health;
mod sidecar;
mod voice_terminal;

use serde::{Deserialize, Serialize};
use std::{
    fs,
    path::{Path, PathBuf},
    sync::{Mutex, MutexGuard},
};
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, Position, RunEvent, Size, State,
    WebviewUrl, WebviewWindow, WebviewWindowBuilder, Window, WindowEvent,
    image::Image,
    menu::{Menu, MenuItem},
    tray::TrayIconBuilder,
};

use client_connection::ClientConnection;
use runtime_health::RuntimeStatus;
use sidecar::{RuntimeHost, WorkerPackInstallResult};

pub use sidecar::runtime_supervisor_exit_code;
#[cfg(target_os = "windows")]
#[doc(hidden)]
pub use sidecar::{windows_current_process_image_path, windows_physical_user_root_paths};

pub const HOST_ROLE: &str = "os-capabilities-and-sidecar-management";
pub const AVATAR_OVERLAY_LABEL: &str = "avatar-overlay";
pub const CONTROL_CENTER_LABEL: &str = "control-center";
pub const APP_ENTRY: &str = "index.html";
pub const PREFERENCES_CHANGED_EVENT: &str = "desktop-preferences-changed";
pub const CONTROL_CENTER_SURFACE: &str = "desktop-settings";
pub const NATIVE_SURFACE_QUERY: &str = "chatwaifu_surface";
pub const CONTROL_CENTER_INIT_SCRIPT: &str = r#"
Object.defineProperty(window, "__CHATWAIFU_NATIVE_SURFACE__", {
  value: "desktop-settings",
  writable: false,
  configurable: false
});
"#;

#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(default)]
pub struct DesktopPreferences {
    pub revision: u64,
    pub always_on_top: bool,
    pub click_through: bool,
    pub overlay_visible: bool,
    pub show_subtitles: bool,
    pub overlay_x: Option<i32>,
    pub overlay_y: Option<i32>,
    pub overlay_width: Option<u32>,
    pub overlay_height: Option<u32>,
}

impl Default for DesktopPreferences {
    fn default() -> Self {
        Self {
            revision: 0,
            always_on_top: true,
            click_through: false,
            overlay_visible: true,
            show_subtitles: true,
            overlay_x: None,
            overlay_y: None,
            overlay_width: None,
            overlay_height: None,
        }
    }
}

#[derive(Default)]
struct DesktopState {
    preferences: Mutex<DesktopPreferences>,
    interaction_region_active: Mutex<bool>,
    runtime: RuntimeHost,
    connection: Mutex<Option<ClientConnection>>,
}

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(rename_all = "lowercase")]
enum SettingsEntry {
    #[default]
    Overview,
    Voice,
}

impl SettingsEntry {
    fn script(self) -> &'static str {
        match self {
            Self::Overview => {
                "window.__CW_SETTINGS_ENTRY__='overview';window.dispatchEvent(new Event('cw-settings-open'));"
            }
            Self::Voice => {
                "window.__CW_SETTINGS_ENTRY__='voice';window.dispatchEvent(new Event('cw-settings-open'));"
            }
        }
    }
}

#[tauri::command]
async fn show_control_center(app: AppHandle, section: Option<SettingsEntry>) -> Result<(), String> {
    show_control_center_window(&app, section.unwrap_or_default())
}

fn show_control_center_window(app: &AppHandle, section: SettingsEntry) -> Result<(), String> {
    let window = match app.get_webview_window(CONTROL_CENTER_LABEL) {
        Some(window) => {
            open_settings_section(app, &window, section)?;
            window
        }
        None => WebviewWindowBuilder::new(app, CONTROL_CENTER_LABEL, control_center_entry(app))
            .initialization_script(CONTROL_CENTER_INIT_SCRIPT)
            .initialization_script(section.script())
            .title("ChatWaifu NEXT · 桌宠设置")
            .always_on_top(true)
            .inner_size(960.0, 700.0)
            .min_inner_size(720.0, 540.0)
            .center()
            .build()
            .map_err(window_error)?,
    };
    set_avatar_overlay_topmost(app, false)?;
    window.set_always_on_top(true).map_err(window_error)?;
    if let Err(error) = window.show().map_err(window_error) {
        restore_avatar_overlay_topmost(app);
        return Err(error);
    }
    if let Err(error) = window.set_focus().map_err(window_error) {
        restore_avatar_overlay_topmost(app);
        return Err(error);
    }
    Ok(())
}

fn open_settings_section(
    _app: &AppHandle,
    window: &WebviewWindow,
    section: SettingsEntry,
) -> Result<(), String> {
    // A healthy dev window owns unsaved forms. Only navigate to recover a stale WebView.
    #[cfg(debug_assertions)]
    if let Some(mut expected) = development_control_center_url(_app) {
        let current = window.url().map_err(window_error)?;
        let correct_surface = current
            .query_pairs()
            .any(|(key, value)| key == NATIVE_SURFACE_QUERY && value == CONTROL_CENTER_SURFACE);
        if current.origin() != expected.origin()
            || current.path() != expected.path()
            || !correct_surface
        {
            let destination = match section {
                SettingsEntry::Overview => "overview",
                SettingsEntry::Voice => "voice",
            };
            expected
                .query_pairs_mut()
                .append_pair("section", destination);
            return window.navigate(expected).map_err(window_error);
        }
    }
    window.eval(section.script()).map_err(window_error)
}

fn control_center_entry(_app: &AppHandle) -> WebviewUrl {
    #[cfg(debug_assertions)]
    if let Some(dev_url) = development_control_center_url(_app) {
        return WebviewUrl::External(dev_url);
    }
    WebviewUrl::App(APP_ENTRY.into())
}

#[cfg(debug_assertions)]
fn development_control_center_url(app: &AppHandle) -> Option<tauri::Url> {
    let mut dev_url = app.config().build.dev_url.clone()?;
    dev_url
        .query_pairs_mut()
        .append_pair(NATIVE_SURFACE_QUERY, CONTROL_CENTER_SURFACE);
    Some(dev_url)
}

#[derive(Serialize)]
struct DesktopPreferencesView {
    #[serde(flatten)]
    preferences: DesktopPreferences,
    voice_terminal_configured: bool,
}

#[tauri::command]
fn get_desktop_preferences(
    app: AppHandle,
    state: State<'_, DesktopState>,
) -> Result<DesktopPreferencesView, String> {
    Ok(DesktopPreferencesView {
        preferences: lock_preferences(&state)?.clone(),
        voice_terminal_configured: voice_terminal::configured(&app),
    })
}

// Serialize command mutations with native tray and window callbacks. Never hold a
// preference lock across a Tauri window operation or an event broadcast.
async fn on_overlay_thread<T: Send + 'static>(
    app: AppHandle,
    action: impl FnOnce(&AppHandle) -> Result<T, String> + Send + 'static,
) -> Result<T, String> {
    let (send, receive) = tokio::sync::oneshot::channel();
    let handle = app.clone();
    app.run_on_main_thread(move || {
        let _ = send.send(action(&handle));
    })
    .map_err(window_error)?;
    receive
        .await
        .map_err(|_| "desktop event loop stopped".to_owned())?
}

#[tauri::command]
async fn set_avatar_overlay_always_on_top(
    app: AppHandle,
    enabled: bool,
) -> Result<DesktopPreferences, String> {
    on_overlay_thread(app, move |app| set_always_on_top(app, enabled)).await
}

#[tauri::command]
async fn set_avatar_overlay_click_through(
    app: AppHandle,
    enabled: bool,
) -> Result<DesktopPreferences, String> {
    on_overlay_thread(app, move |app| set_click_through(app, enabled)).await
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct HomeRequest {
    session_id: String,
    text: String,
}

#[tauri::command]
async fn review_home_request(
    app: AppHandle,
    window: WebviewWindow,
    request: HomeRequest,
) -> Result<(), String> {
    if window.label() != CONTROL_CENTER_LABEL
        || request.session_id.is_empty()
        || request.session_id.len() > 80
        || request.text.trim().is_empty()
        || request.text.chars().count() > 512
    {
        return Err("无效的家居请求".into());
    }
    let pet = required_window(&app, AVATAR_OVERLAY_LABEL)?;
    set_avatar_overlay_visible(app.clone(), true).await?;
    pet.set_focus().map_err(window_error)?;
    app.emit_to(AVATAR_OVERLAY_LABEL, "review-home-request", request)
        .map_err(window_error)
}

#[tauri::command]
async fn set_avatar_overlay_visible(
    app: AppHandle,
    enabled: bool,
) -> Result<DesktopPreferences, String> {
    on_overlay_thread(app, move |app| set_overlay_visible(app, enabled)).await
}

#[tauri::command]
async fn set_avatar_overlay_display(
    app: AppHandle,
    show_subtitles: bool,
) -> Result<DesktopPreferences, String> {
    on_overlay_thread(app, move |app| {
        commit_preferences(app, |preferences| {
            preferences.show_subtitles = show_subtitles
        })
    })
    .await
}

#[tauri::command]
async fn set_avatar_overlay_interaction_region_active(
    app: AppHandle,
    active: bool,
) -> Result<(), String> {
    on_overlay_thread(app, move |app| {
        let state = app.state::<DesktopState>();
        let click_through = lock_preferences(&state)?.click_through;
        required_window(app, AVATAR_OVERLAY_LABEL)?
            .set_ignore_cursor_events(should_ignore_cursor_events(click_through, active))
            .map_err(window_error)?;
        *lock_interaction_region_active(&state)? = active;
        Ok(())
    })
    .await
}

#[tauri::command]
fn get_client_connection(
    state: State<'_, DesktopState>,
) -> Result<Option<ClientConnection>, String> {
    Ok(state
        .connection
        .lock()
        .map_err(|_| "连接设置锁不可用")?
        .clone())
}

#[tauri::command]
fn set_client_connection(
    app: AppHandle,
    state: State<'_, DesktopState>,
    connection: ClientConnection,
) -> Result<(), String> {
    connection.validate()?;
    let mut current = state.connection.lock().map_err(|_| "连接设置锁不可用")?;
    client_connection::save(&app, &connection)?;
    state.runtime.shutdown_and_wait();
    *current = Some(connection);
    // Every surface reloads, releasing microphones, playback and old sessions.
    app.emit("client-connection-changed", ())
        .map_err(window_error)
}

fn require_local_connection(
    state: &DesktopState,
) -> Result<MutexGuard<'_, Option<ClientConnection>>, String> {
    let connection = state.connection.lock().map_err(|_| "连接设置锁不可用")?;
    if !matches!(*connection, Some(ClientConnection::Local)) {
        return Err("当前客户端未选择本地模式，不启动本地 Runtime 或 Worker。".into());
    }
    Ok(connection)
}

#[tauri::command]
fn start_runtime(app: AppHandle, state: State<'_, DesktopState>) -> Result<RuntimeStatus, String> {
    let _connection = require_local_connection(&state)?;
    state.runtime.ensure_started(app)
}

#[tauri::command]
fn stop_runtime(state: State<'_, DesktopState>) -> Result<RuntimeStatus, String> {
    state.runtime.stop()
}

#[tauri::command]
fn restart_runtime(state: State<'_, DesktopState>) -> Result<RuntimeStatus, String> {
    let _connection = require_local_connection(&state)?;
    state.runtime.restart()
}

#[tauri::command]
async fn install_worker_pack(
    app: AppHandle,
    archive_path: PathBuf,
) -> Result<WorkerPackInstallResult, String> {
    let worker_app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let state = worker_app.state::<DesktopState>();
        let _connection = require_local_connection(&state)?;
        state
            .runtime
            .install_worker_pack(worker_app.clone(), archive_path)
    })
    .await
    .map_err(|error| format!("Worker Pack 安装任务失败：{error}"))?
}

#[tauri::command]
fn get_runtime_status(state: State<'_, DesktopState>) -> Result<RuntimeStatus, String> {
    state.runtime.status()
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window(AVATAR_OVERLAY_LABEL) {
                if let Err(error) = window.show() {
                    eprintln!("desktop single-instance show avatar failed: {error}");
                }
                if let Err(error) = window.set_focus() {
                    eprintln!("desktop single-instance focus avatar failed: {error}");
                }
            }
        }))
        .manage(DesktopState::default())
        .manage(google_oauth::OAuthState::default())
        .manage(assistant_device::AssistantDeviceState::default())
        .plugin(tauri_plugin_notification::init())
        .setup(|app| {
            restore_preferences(app.handle())?;
            build_tray(app)?;
            let state = app.state::<DesktopState>();
            // The UI chooses local or remote before any Runtime/Worker may start.
            *state
                .connection
                .lock()
                .map_err(|_| std::io::Error::other("连接设置锁不可用"))? =
                client_connection::load(app.handle()).unwrap_or_else(|error| {
                    eprintln!("{error}");
                    None
                });
            if state
                .connection
                .lock()
                .map_err(|_| std::io::Error::other("连接设置锁不可用"))?
                .is_none()
            {
                // A migrated click-through preference must not hide first-run connection controls.
                if let Some(window) = app.get_webview_window(AVATAR_OVERLAY_LABEL) {
                    window.set_ignore_cursor_events(false)?;
                    window.show()?;
                }
            }
            Ok(())
        })
        .on_window_event(handle_window_event)
        .invoke_handler(tauri::generate_handler![
            assistant_device::assistant_device,
            google_oauth::prepare_google_oauth,
            google_oauth::receive_google_oauth,
            google_oauth::cancel_google_oauth,
            show_control_center,
            review_home_request,
            get_desktop_preferences,
            voice_terminal::sync_voice_terminal,
            set_avatar_overlay_always_on_top,
            set_avatar_overlay_click_through,
            set_avatar_overlay_visible,
            set_avatar_overlay_display,
            set_avatar_overlay_interaction_region_active,
            start_runtime,
            stop_runtime,
            restart_runtime,
            install_worker_pack,
            get_runtime_status,
            get_client_connection,
            set_client_connection,
        ])
        .build(tauri::generate_context!())
        .expect("failed to build ChatWaifu desktop host");
    app.run(|handle, event| {
        if matches!(event, RunEvent::ExitRequested { .. } | RunEvent::Exit) {
            handle.state::<google_oauth::OAuthState>().cancel_all();
            handle.state::<DesktopState>().runtime.shutdown_and_wait();
        }
    });
}

fn build_tray(app: &mut tauri::App) -> tauri::Result<()> {
    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray-template.png"))?;
    let toggle_avatar =
        MenuItem::with_id(app, "toggle-avatar", "显示/隐藏角色", true, None::<&str>)?;
    let control_center = MenuItem::with_id(app, "control-center", "所有设置", true, None::<&str>)?;
    let click_through =
        MenuItem::with_id(app, "click-through", "切换透明区域穿透", true, None::<&str>)?;
    let restart_runtime =
        MenuItem::with_id(app, "restart-runtime", "重启本地服务", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出 ChatWaifu", true, None::<&str>)?;
    let menu = Menu::with_items(
        app,
        &[
            &toggle_avatar,
            &control_center,
            &click_through,
            &restart_runtime,
            &quit,
        ],
    )?;

    TrayIconBuilder::with_id("chatwaifu-desktop-pet")
        .icon(tray_icon)
        .icon_as_template(cfg!(target_os = "macos"))
        .tooltip("ChatWaifu NEXT · 绫地宁宁")
        .menu(&menu)
        .show_menu_on_left_click(true)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "toggle-avatar" => {
                if let Err(error) = toggle_avatar_visibility(app) {
                    eprintln!("desktop tray toggle-avatar failed: {error}");
                }
            }
            "control-center" => {
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    if let Err(error) = show_control_center(app, None).await {
                        eprintln!("desktop tray control-center failed: {error}");
                    }
                });
            }
            "click-through" => {
                let state = app.state::<DesktopState>();
                let enabled = match lock_preferences(&state) {
                    Ok(preferences) => !preferences.click_through,
                    Err(error) => {
                        eprintln!("desktop tray click-through state failed: {error}");
                        return;
                    }
                };
                if let Err(error) = set_click_through(app, enabled) {
                    eprintln!("desktop tray click-through failed: {error}");
                }
            }
            "restart-runtime" => {
                if let Err(error) = crate::restart_runtime(app.state::<DesktopState>()) {
                    eprintln!("desktop tray Runtime restart failed: {error}");
                }
            }
            "quit" => {
                app.state::<DesktopState>().runtime.shutdown_and_wait();
                app.exit(0);
            }
            _ => {}
        })
        .build(app)?;
    Ok(())
}

fn handle_window_event(window: &Window, event: &WindowEvent) {
    if window.label() == CONTROL_CENTER_LABEL {
        if matches!(
            event,
            WindowEvent::CloseRequested { .. } | WindowEvent::Destroyed
        ) {
            window.state::<google_oauth::OAuthState>().cancel_all();
        }
        match event {
            WindowEvent::Focused(true) => {
                if let Err(error) = window.set_always_on_top(true) {
                    eprintln!("desktop control-center promotion failed: {error}");
                }
                if let Err(error) = set_avatar_overlay_topmost(window.app_handle(), false) {
                    eprintln!("desktop overlay demotion failed: {error}");
                }
            }
            WindowEvent::Focused(false) | WindowEvent::Destroyed => {
                if let Err(error) = window.set_always_on_top(false) {
                    eprintln!("desktop control-center demotion failed: {error}");
                }
                restore_avatar_overlay_topmost(window.app_handle());
            }
            WindowEvent::CloseRequested { api, .. } => {
                api.prevent_close();
                if let Err(error) = window.hide() {
                    eprintln!("desktop control-center hide failed: {error}");
                }
                if let Err(error) = window.set_always_on_top(false) {
                    eprintln!("desktop control-center demotion failed: {error}");
                }
                restore_avatar_overlay_topmost(window.app_handle());
            }
            _ => {}
        }
        return;
    }
    if window.label() != AVATAR_OVERLAY_LABEL {
        return;
    }
    if !avatar_window_event_persists_preferences(event) {
        return;
    }

    let result = save_preferences(window.app_handle(), |preferences| match event {
        WindowEvent::Moved(position) => {
            preferences.overlay_x = Some(position.x);
            preferences.overlay_y = Some(position.y);
        }
        WindowEvent::Resized(size) => {
            preferences.overlay_width = Some(size.width);
            preferences.overlay_height = Some(size.height);
        }
        _ => unreachable!("filtered avatar window event changed before persistence"),
    });
    if let Err(error) = result {
        eprintln!("desktop preference persistence failed: {error}");
    }
}

fn avatar_window_event_persists_preferences(event: &WindowEvent) -> bool {
    matches!(event, WindowEvent::Moved(_) | WindowEvent::Resized(_))
}

fn restore_preferences(app: &AppHandle) -> tauri::Result<()> {
    let preferences = load_preferences(app);
    let state = app.state::<DesktopState>();
    if let Ok(mut current) = state.preferences.lock() {
        *current = preferences.clone();
    }
    let Some(window) = app.get_webview_window(AVATAR_OVERLAY_LABEL) else {
        return Ok(());
    };
    window.set_always_on_top(preferences.always_on_top)?;
    window.set_ignore_cursor_events(preferences.click_through)?;
    if let (Some(x), Some(y)) = (preferences.overlay_x, preferences.overlay_y) {
        window.set_position(Position::Physical(PhysicalPosition::new(x, y)))?;
    }
    if let (Some(width), Some(height)) = (preferences.overlay_width, preferences.overlay_height) {
        // Resize events are physical pixels; configured minimums are logical.
        // Old 1x display preferences must not create a half-size Retina viewport.
        let minimum =
            tauri::LogicalSize::new(320.0, 480.0).to_physical::<u32>(window.scale_factor()?);
        window.set_size(Size::Physical(PhysicalSize::new(
            width.max(minimum.width),
            height.max(minimum.height),
        )))?;
    }
    if preferences.overlay_visible {
        window.show()?;
    } else {
        window.hide()?;
    }
    Ok(())
}

fn toggle_avatar_visibility(app: &AppHandle) -> Result<DesktopPreferences, String> {
    let window = required_window(app, AVATAR_OVERLAY_LABEL)?;
    let visible = window.is_visible().map_err(window_error)?;
    set_overlay_visible(app, !visible)
}

fn set_overlay_visible(app: &AppHandle, enabled: bool) -> Result<DesktopPreferences, String> {
    let window = required_window(app, AVATAR_OVERLAY_LABEL)?;
    if enabled {
        window.show().map_err(window_error)?;
    } else {
        window.hide().map_err(window_error)?;
    }
    commit_preferences(app, |preferences| preferences.overlay_visible = enabled)
}

fn set_always_on_top(app: &AppHandle, enabled: bool) -> Result<DesktopPreferences, String> {
    set_avatar_overlay_topmost(
        app,
        effective_overlay_topmost(enabled, control_center_is_focused(app)),
    )?;
    commit_preferences(app, |preferences| preferences.always_on_top = enabled)
}

fn set_click_through(app: &AppHandle, enabled: bool) -> Result<DesktopPreferences, String> {
    let active = *lock_interaction_region_active(&app.state::<DesktopState>())?;
    required_window(app, AVATAR_OVERLAY_LABEL)?
        .set_ignore_cursor_events(should_ignore_cursor_events(enabled, active))
        .map_err(window_error)?;
    commit_preferences(app, |preferences| preferences.click_through = enabled)
}

fn should_ignore_cursor_events(click_through: bool, interaction_active: bool) -> bool {
    click_through && !interaction_active
}

fn control_center_is_focused(app: &AppHandle) -> bool {
    app.get_webview_window(CONTROL_CENTER_LABEL)
        .and_then(|window| window.is_focused().ok())
        .unwrap_or(false)
}

fn effective_overlay_topmost(preferred: bool, control_center_focused: bool) -> bool {
    preferred && !control_center_focused
}

fn set_avatar_overlay_topmost(app: &AppHandle, enabled: bool) -> Result<(), String> {
    required_window(app, AVATAR_OVERLAY_LABEL)?
        .set_always_on_top(enabled)
        .map_err(window_error)
}

fn restore_avatar_overlay_topmost(app: &AppHandle) {
    let enabled = app
        .state::<DesktopState>()
        .preferences
        .lock()
        .map(|preferences| preferences.always_on_top)
        .unwrap_or(true);
    if let Err(error) = set_avatar_overlay_topmost(app, enabled) {
        eprintln!("desktop overlay topmost restore failed: {error}");
    }
}

fn required_window(app: &AppHandle, label: &str) -> Result<WebviewWindow, String> {
    app.get_webview_window(label)
        .ok_or_else(|| format!("desktop window {label} is unavailable"))
}

fn save_preferences(
    app: &AppHandle,
    update: impl FnOnce(&mut DesktopPreferences),
) -> Result<DesktopPreferences, String> {
    let path = preferences_path(app)?;
    let state = app.state::<DesktopState>();
    let mut current = lock_preferences(&state)?;
    persist_change(&path, &mut current, update)
}

fn lock_preferences<'a>(
    state: &'a State<'_, DesktopState>,
) -> Result<MutexGuard<'a, DesktopPreferences>, String> {
    state
        .preferences
        .lock()
        .map_err(|_| "desktop preference lock was poisoned".to_owned())
}

fn lock_interaction_region_active<'a>(
    state: &'a State<'_, DesktopState>,
) -> Result<MutexGuard<'a, bool>, String> {
    state
        .interaction_region_active
        .lock()
        .map_err(|_| "desktop interaction-region lock was poisoned".to_owned())
}

fn preferences_path(app: &AppHandle) -> Result<PathBuf, String> {
    sidecar::desktop_config_dir(app).map(|directory| directory.join("desktop-preferences.json"))
}

fn load_preferences(app: &AppHandle) -> DesktopPreferences {
    let Ok(path) = preferences_path(app) else {
        return DesktopPreferences::default();
    };
    let Ok(raw) = fs::read_to_string(path) else {
        return DesktopPreferences::default();
    };
    serde_json::from_str(&raw).unwrap_or_else(|error| {
        eprintln!("desktop preference file ignored: {error}");
        DesktopPreferences::default()
    })
}

fn persist_change(
    path: &Path,
    current: &mut DesktopPreferences,
    update: impl FnOnce(&mut DesktopPreferences),
) -> Result<DesktopPreferences, String> {
    let mut next = current.clone();
    update(&mut next);
    next.revision = current.revision.saturating_add(1);
    let directory = path
        .parent()
        .ok_or_else(|| "desktop preference path has no parent".to_owned())?;
    fs::create_dir_all(directory)
        .map_err(|error| format!("desktop config directory creation failed: {error}"))?;
    let temporary = path.with_extension("json.tmp");
    let payload = serde_json::to_vec_pretty(&next)
        .map_err(|error| format!("desktop preference serialization failed: {error}"))?;
    fs::write(&temporary, payload)
        .map_err(|error| format!("desktop preference write failed: {error}"))?;
    fs::rename(&temporary, path)
        .map_err(|error| format!("desktop preference commit failed: {error}"))?;
    *current = next.clone();
    Ok(next)
}

fn commit_preferences(
    app: &AppHandle,
    update: impl FnOnce(&mut DesktopPreferences),
) -> Result<DesktopPreferences, String> {
    let saved = save_preferences(app, update)?;
    app.emit(PREFERENCES_CHANGED_EVENT, &saved)
        .map_err(window_error)?;
    Ok(saved)
}

fn window_error(error: tauri::Error) -> String {
    format!("desktop window operation failed: {error}")
}

#[cfg(test)]
mod tests {
    use super::{
        APP_ENTRY, CONTROL_CENTER_INIT_SCRIPT, CONTROL_CENTER_SURFACE, DesktopPreferences,
        HOST_ROLE, NATIVE_SURFACE_QUERY, avatar_window_event_persists_preferences,
        effective_overlay_topmost, set_avatar_overlay_always_on_top,
        set_avatar_overlay_click_through, set_avatar_overlay_interaction_region_active,
        set_avatar_overlay_visible, should_ignore_cursor_events, show_control_center,
    };
    use std::future::Future;
    use tauri::{PhysicalPosition, PhysicalSize, WindowEvent};

    #[test]
    fn host_role_does_not_claim_character_logic() {
        assert_eq!(HOST_ROLE, "os-capabilities-and-sidecar-management");
    }

    #[test]
    fn packaged_control_center_uses_the_stable_application_entry() {
        assert_eq!(APP_ENTRY, "index.html");
    }

    #[test]
    fn control_center_declares_an_explicit_frontend_surface_contract() {
        assert_eq!(CONTROL_CENTER_SURFACE, "desktop-settings");
        assert_eq!(NATIVE_SURFACE_QUERY, "chatwaifu_surface");
        assert!(CONTROL_CENTER_INIT_SCRIPT.contains("__CHATWAIFU_NATIVE_SURFACE__"));
        assert!(CONTROL_CENTER_INIT_SCRIPT.contains(CONTROL_CENTER_SURFACE));
    }

    #[test]
    fn control_center_command_is_async_for_windows_webview_creation() {
        fn assert_async_command<F, Fut>(_command: F)
        where
            F: Fn(tauri::AppHandle, Option<super::SettingsEntry>) -> Fut,
            Fut: Future<Output = Result<(), String>>,
        {
        }

        assert_async_command(show_control_center);
    }

    #[test]
    fn native_window_mutation_commands_are_async_on_windows() {
        fn assert_async_preference_command<F, Fut>(_command: F)
        where
            F: Fn(tauri::AppHandle, bool) -> Fut,
            Fut: Future<Output = Result<DesktopPreferences, String>>,
        {
        }

        fn assert_async_interaction_command<F, Fut>(_command: F)
        where
            F: Fn(tauri::AppHandle, bool) -> Fut,
            Fut: Future<Output = Result<(), String>>,
        {
        }

        assert_async_preference_command(set_avatar_overlay_always_on_top);
        assert_async_preference_command(set_avatar_overlay_click_through);
        assert_async_preference_command(set_avatar_overlay_visible);
        assert_async_interaction_command(set_avatar_overlay_interaction_region_active);
    }

    #[test]
    fn desktop_preferences_default_to_an_interactive_visible_pet() {
        let preferences = DesktopPreferences::default();
        assert!(preferences.always_on_top);
        assert!(!preferences.click_through);
        assert!(preferences.overlay_visible);
        assert!(preferences.show_subtitles);
        assert_eq!(preferences.overlay_x, None);
    }

    #[test]
    fn older_preference_files_receive_safe_defaults() {
        let preferences: DesktopPreferences = serde_json::from_str("{}").unwrap();
        assert_eq!(preferences, DesktopPreferences::default());
    }

    #[test]
    fn window_and_setting_changes_share_the_last_successful_snapshot() {
        let folder = std::env::temp_dir().join(format!("cw2-preferences-{}", std::process::id()));
        let path = folder.join("preferences.json");
        let mut current = DesktopPreferences::default();
        super::persist_change(&path, &mut current, |p| p.overlay_x = Some(42)).unwrap();
        let saved =
            super::persist_change(&path, &mut current, |p| p.overlay_visible = false).unwrap();
        assert_eq!(saved.overlay_x, Some(42));
        assert!(!saved.overlay_visible);
        assert_eq!(saved.revision, 2);
        assert!(
            super::persist_change(&path.join("blocked"), &mut current, |p| p.overlay_x = None)
                .is_err()
        );
        assert_eq!(current, saved);
        let restored: DesktopPreferences =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!(restored, saved);
        std::fs::remove_file(path).unwrap();
        std::fs::remove_dir(folder).unwrap();
    }

    #[test]
    fn application_exit_does_not_persist_the_avatar_as_hidden() {
        assert!(!avatar_window_event_persists_preferences(
            &WindowEvent::Destroyed
        ));
        assert!(avatar_window_event_persists_preferences(
            &WindowEvent::Moved(PhysicalPosition::new(40, 60))
        ));
        assert!(avatar_window_event_persists_preferences(
            &WindowEvent::Resized(PhysicalSize::new(430, 650))
        ));
    }

    #[test]
    fn only_interactive_regions_override_transparent_click_through() {
        assert!(should_ignore_cursor_events(true, false));
        assert!(!should_ignore_cursor_events(true, true));
        assert!(!should_ignore_cursor_events(false, false));
        assert!(!should_ignore_cursor_events(false, true));
    }

    #[test]
    fn focused_control_center_temporarily_demotes_the_avatar_overlay() {
        assert!(effective_overlay_topmost(true, false));
        assert!(!effective_overlay_topmost(true, true));
        assert!(!effective_overlay_topmost(false, false));
        assert!(!effective_overlay_topmost(false, true));
    }

    #[test]
    fn avatar_overlay_keeps_realtime_tasks_running_while_inactive() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = config["app"]["windows"].as_array().unwrap();
        let overlay = windows
            .iter()
            .find(|window| window["label"] == "avatar-overlay")
            .unwrap();

        assert_eq!(overlay["backgroundThrottling"], "disabled");
    }
}

#[cfg(test)]
mod connection_tests {
    use super::*;

    #[test]
    fn only_explicit_local_choice_allows_sidecar_operations() {
        let state = DesktopState::default();
        assert!(require_local_connection(&state).is_err());
        *state.connection.lock().unwrap() = Some(ClientConnection::Remote {
            base_url: "https://runtime.example".into(),
            token: "x".repeat(32),
        });
        assert!(require_local_connection(&state).is_err());
        *state.connection.lock().unwrap() = Some(ClientConnection::Local);
        assert!(require_local_connection(&state).is_ok());
    }

    #[test]
    fn remote_endpoint_accepts_tls_and_lan_but_rejects_public_http_and_embedded_credentials() {
        for address in [
            "https://runtime.example",
            "http://127.0.0.1:8765",
            "http://192.168.1.103:18780",
            "http://10.0.0.2:8765",
            "http://172.16.0.1:8765",
            "http://172.31.255.254:8765",
        ] {
            assert!(
                ClientConnection::Remote {
                    base_url: address.into(),
                    token: "x".repeat(32)
                }
                .validate()
                .is_ok()
            );
        }
        for address in [
            "http://runtime.example",
            "http://8.8.8.8",
            "http://172.15.255.254",
            "http://172.32.0.1",
            "http://192.169.0.1",
            "http://192.168.1.103.example",
            "https://user:pass@runtime.example",
            "https://runtime.example/v1",
            "https://runtime.example?token=x",
        ] {
            assert!(
                ClientConnection::Remote {
                    base_url: address.into(),
                    token: "x".repeat(32)
                }
                .validate()
                .is_err()
            );
        }
    }
}
