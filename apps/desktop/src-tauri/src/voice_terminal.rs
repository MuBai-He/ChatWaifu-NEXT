//! Optional Linux voice service coordination from the desktop overlay.

use tauri::{AppHandle, WebviewWindow};

pub(crate) fn configured(app: &AppHandle) -> bool {
    cfg!(target_os = "linux")
        && crate::sidecar::desktop_config_dir(app)
            .is_ok_and(|path| path.join("voice.toml").is_file())
}

#[tauri::command]
pub(crate) fn sync_voice_terminal(
    app: AppHandle,
    window: WebviewWindow,
    session_id: Option<String>,
    muted: Option<bool>,
) -> Result<Option<String>, String> {
    if !cfg!(target_os = "linux") || window.label() != crate::AVATAR_OVERLAY_LABEL {
        return Ok(None);
    }
    let directory = crate::sidecar::desktop_config_dir(&app)?;
    if !directory.join("voice.toml").is_file() {
        return Ok(None);
    }
    let session_path = directory.join("voice-session");
    if let Some(id) = session_id {
        if id.len() != 36
            || !id.bytes().enumerate().all(|(index, byte)| {
                if matches!(index, 8 | 13 | 18 | 23) {
                    byte == b'-'
                } else {
                    byte.is_ascii_hexdigit()
                }
            })
        {
            return Err("语音终端需要有效的会话 ID".to_owned());
        }
        if std::fs::read_to_string(&session_path).ok().as_deref() != Some(&id) {
            let temporary = directory.join("voice-session.next");
            std::fs::write(&temporary, id).map_err(io_error)?;
            std::fs::rename(temporary, session_path).map_err(io_error)?;
        }
    }
    let mute_path = directory.join("voice-muted");
    if let Some(muted) = muted {
        if muted {
            std::fs::write(&mute_path, []).map_err(io_error)?;
        } else if let Err(error) = std::fs::remove_file(&mute_path)
            && error.kind() != std::io::ErrorKind::NotFound
        {
            return Err(io_error(error));
        }
        return Ok(Some(if muted { "muted" } else { "standby" }.to_owned()));
    }
    if mute_path.exists() {
        return Ok(Some("muted".to_owned()));
    }
    let status = std::fs::read_to_string(directory.join("voice-status.json"))
        .ok()
        .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok());
    Ok(Some(
        status
            .as_ref()
            .and_then(|value| value["state"].as_str())
            .unwrap_or("offline")
            .to_owned(),
    ))
}

fn io_error(error: std::io::Error) -> String {
    format!("语音终端配置不可用 ({:?})", error.kind())
}
