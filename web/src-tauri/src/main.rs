#![cfg_attr(windows, windows_subsystem = "windows")]

use std::{
    env,
    io::{self, BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};
use tauri::{Manager, WebviewUrl, WebviewWindowBuilder};

struct Backend(Mutex<Option<Child>>);

fn directory() -> PathBuf {
    if let Some(path) = env::var_os("AGENT_DESK_INSTALL") {
        return PathBuf::from(path);
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(project) = exe.parent().and_then(Path::parent) {
            if project.join("web_backend.py").is_file() {
                return project.to_path_buf();
            }
        }
    }
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn start_backend() -> Result<(Child, String), Box<dyn std::error::Error>> {
    let root = directory();
    let python = env::var_os("AGENT_DESK_PYTHON").unwrap_or_else(|| "python.exe".into());
    let mut cmd = Command::new(python);
    cmd.current_dir(&root)
        .arg("-B")
        .arg(root.join("web_backend.py"))
        .arg("--parent-pipe")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit());
    if let Some(data) = env::var_os("AGENT_DESK_DATA") {
        cmd.arg("--data-dir").arg(data);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    let mut child = cmd.spawn()?;
    let mut address = String::new();
    let reader = child
        .stdout
        .take()
        .ok_or_else(|| io::Error::other("missing service output"))?;
    let read = BufReader::new(reader).read_line(&mut address);
    if read.is_err() || !address.starts_with("http://127.0.0.1:") || !address.contains("/#") {
        let _ = child.kill();
        let _ = child.wait();
        return Err(io::Error::other("Agent Desk local service did not start").into());
    }
    Ok((child, address.trim().to_owned()))
}

fn stop_backend(mut child: Child) {
    if let Some(mut signal) = child.stdin.take() {
        let _ = signal.write_all(b"1");
    }
    let timeout = Instant::now() + Duration::from_secs(5);
    while Instant::now() < timeout {
        if matches!(child.try_wait(), Ok(Some(_))) {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    let _ = child.wait();
}

impl Drop for Backend {
    fn drop(&mut self) {
        if let Ok(guard) = self.0.get_mut() {
            if let Some(child) = guard.take() {
                stop_backend(child);
            }
        }
    }
}

fn main() {
    let app = tauri::Builder::default()
        .setup(|app| {
            let (child, address) = start_backend()?;
            app.manage(Backend(Mutex::new(Some(child))));
            WebviewWindowBuilder::new(app, "main", WebviewUrl::External(address.parse()?))
                .title("Agent Desk")
                .inner_size(1180.0, 780.0)
                .min_inner_size(780.0, 550.0)
                .build()?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build Agent Desk");
    app.run(|handle, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            if let Ok(mut guard) = handle.state::<Backend>().0.lock() {
                if let Some(child) = guard.take() {
                    stop_backend(child);
                }
            }
        }
    });
}
