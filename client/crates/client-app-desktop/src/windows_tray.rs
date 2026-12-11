//! Windows-only system tray controller using raw Win32 `Shell_NotifyIconW` FFI.
//!
//! Strictly compiled under `#[cfg(target_os = "windows")]` with zero external crate
//! dependencies so non-Windows targets (Linux/macOS/Android/iOS/WASM) never pull in
//! Windows crates and `Cargo.lock` remains untouched.

#![allow(clippy::upper_case_acronyms, non_camel_case_types)]

use std::ffi::c_void;
use std::ptr::{null, null_mut};
use std::sync::atomic::{AtomicBool, AtomicIsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender, TryRecvError};
use std::sync::{Arc, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

/// Actions triggered by the user interacting with the Windows system tray icon/menu.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrayMenuAction {
    ShowUi,
    PauseAgent,
    EmergencyStop,
    ExitApp,
}

type HWND = isize;
type HINSTANCE = isize;
type HICON = isize;
type HCURSOR = isize;
type HBRUSH = isize;
type HMENU = isize;
type LRESULT = isize;
type WPARAM = usize;
type LPARAM = isize;
type UINT = u32;
type DWORD = u32;
type BOOL = i32;
type ATOM = u16;
type WNDPROC = unsafe extern "system" fn(HWND, UINT, WPARAM, LPARAM) -> LRESULT;

const WM_NULL: UINT = 0x0000;
const WM_DESTROY: UINT = 0x0002;
const WM_CLOSE: UINT = 0x0010;
const WM_COMMAND: UINT = 0x0111;
const WM_APP: UINT = 0x8000;
const WM_TRAY_CALLBACK: UINT = WM_APP + 1;
const WM_LBUTTONDBLCLK: usize = 0x0203;
const WM_RBUTTONUP: usize = 0x0205;
const WM_CONTEXTMENU: usize = 0x007B;

const NIM_ADD: DWORD = 0x0000_0000;
const NIM_DELETE: DWORD = 0x0000_0002;
const NIF_MESSAGE: UINT = 0x0000_0001;
const NIF_ICON: UINT = 0x0000_0002;
const NIF_TIP: UINT = 0x0000_0004;

const MF_STRING: UINT = 0x0000_0000;
const MF_SEPARATOR: UINT = 0x0000_0800;
const TPM_RIGHTBUTTON: UINT = 0x0002;
const TPM_RETURNCMD: UINT = 0x0100;
const TPM_NONOTIFY: UINT = 0x0080;

const IDI_APPLICATION: *const u16 = 32512usize as *const u16;

const CMD_SHOW_UI: usize = 1001;
const CMD_PAUSE_AGENT: usize = 1002;
const CMD_EMERGENCY_STOP: usize = 1003;
const CMD_EXIT_APP: usize = 1004;
const TRAY_ICON_UID: UINT = 1;

#[repr(C)]
struct GUID {
    data1: u32,
    data2: u16,
    data3: u16,
    data4: [u8; 8],
}

#[repr(C)]
struct POINT {
    x: i32,
    y: i32,
}

#[repr(C)]
struct MSG {
    hwnd: HWND,
    message: UINT,
    wparam: WPARAM,
    lparam: LPARAM,
    time: DWORD,
    pt: POINT,
}

#[repr(C)]
struct WNDCLASSEXW {
    cb_size: UINT,
    style: UINT,
    lpfn_wnd_proc: Option<WNDPROC>,
    cb_cls_extra: i32,
    cb_wnd_extra: i32,
    h_instance: HINSTANCE,
    h_icon: HICON,
    h_cursor: HCURSOR,
    hbr_background: HBRUSH,
    lpsz_menu_name: *const u16,
    lpsz_class_name: *const u16,
    h_icon_sm: HICON,
}

#[repr(C)]
struct NOTIFYICONDATAW {
    cb_size: DWORD,
    h_wnd: HWND,
    u_id: UINT,
    u_flags: UINT,
    u_callback_message: UINT,
    h_icon: HICON,
    sz_tip: [u16; 128],
    dw_state: DWORD,
    dw_state_mask: DWORD,
    sz_info: [u16; 256],
    u_timeout_or_version: UINT,
    sz_info_title: [u16; 64],
    dw_info_flags: DWORD,
    guid_item: GUID,
    h_balloon_icon: HICON,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetModuleHandleW(lp_module_name: *const u16) -> HINSTANCE;
}

#[link(name = "user32")]
unsafe extern "system" {
    fn RegisterClassExW(lpwcx: *const WNDCLASSEXW) -> ATOM;
    fn CreateWindowExW(
        dw_ex_style: DWORD,
        lp_class_name: *const u16,
        lp_window_name: *const u16,
        dw_style: DWORD,
        x: i32,
        y: i32,
        n_width: i32,
        n_height: i32,
        h_wnd_parent: HWND,
        h_menu: HMENU,
        h_instance: HINSTANCE,
        lp_param: *mut c_void,
    ) -> HWND;
    fn DefWindowProcW(h_wnd: HWND, msg: UINT, wparam: WPARAM, lparam: LPARAM) -> LRESULT;
    fn DestroyWindow(h_wnd: HWND) -> BOOL;
    fn PostQuitMessage(n_exit_code: i32);
    fn PostMessageW(h_wnd: HWND, msg: UINT, wparam: WPARAM, lparam: LPARAM) -> BOOL;
    fn GetMessageW(
        lp_msg: *mut MSG,
        h_wnd: HWND,
        w_msg_filter_min: UINT,
        w_msg_filter_max: UINT,
    ) -> BOOL;
    fn TranslateMessage(lp_msg: *const MSG) -> BOOL;
    fn DispatchMessageW(lp_msg: *const MSG) -> LRESULT;
    fn LoadIconW(h_instance: HINSTANCE, lp_icon_name: *const u16) -> HICON;
    fn CreatePopupMenu() -> HMENU;
    fn AppendMenuW(
        h_menu: HMENU,
        u_flags: UINT,
        u_id_new_item: usize,
        lp_new_item: *const u16,
    ) -> BOOL;
    fn TrackPopupMenu(
        h_menu: HMENU,
        u_flags: UINT,
        x: i32,
        y: i32,
        n_reserved: i32,
        h_wnd: HWND,
        prc_rect: *const c_void,
    ) -> BOOL;
    fn DestroyMenu(h_menu: HMENU) -> BOOL;
    fn GetCursorPos(lp_point: *mut POINT) -> BOOL;
    fn SetForegroundWindow(h_wnd: HWND) -> BOOL;
}

#[link(name = "shell32")]
unsafe extern "system" {
    fn Shell_NotifyIconW(dw_message: DWORD, lp_data: *const NOTIFYICONDATAW) -> BOOL;
}

struct TrayCallbackChannel {
    tx: Sender<TrayMenuAction>,
    repaint_ctx: egui::Context,
}

static TRAY_ACTION_TX: OnceLock<std::sync::Mutex<Option<TrayCallbackChannel>>> = OnceLock::new();

fn clear_tray_action_channel() {
    if let Some(lock) = TRAY_ACTION_TX.get()
        && let Ok(mut guard) = lock.lock()
    {
        *guard = None;
    }
}

fn send_tray_action(action: TrayMenuAction) {
    if let Some(lock) = TRAY_ACTION_TX.get()
        && let Ok(guard) = lock.lock()
        && let Some(channel) = guard.as_ref()
    {
        let _ = channel.tx.send(action);
        // Wake hidden/idle eframe event loop immediately on tray interaction (P1-1 Rev-B).
        channel.repaint_ctx.request_repaint();
    }
}

fn to_wide_null(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn fill_tip(buf: &mut [u16; 128], text: &str) {
    for (slot, ch) in buf.iter_mut().zip(text.encode_utf16().take(127)) {
        *slot = ch;
    }
    buf[127] = 0;
}

fn make_notify_data(hwnd: HWND, h_icon: HICON, tooltip: &str) -> NOTIFYICONDATAW {
    let mut data = NOTIFYICONDATAW {
        cb_size: std::mem::size_of::<NOTIFYICONDATAW>() as DWORD,
        h_wnd: hwnd,
        u_id: TRAY_ICON_UID,
        u_flags: NIF_MESSAGE | NIF_ICON | NIF_TIP,
        u_callback_message: WM_TRAY_CALLBACK,
        h_icon,
        sz_tip: [0u16; 128],
        dw_state: 0,
        dw_state_mask: 0,
        sz_info: [0u16; 256],
        u_timeout_or_version: 0,
        sz_info_title: [0u16; 64],
        dw_info_flags: 0,
        guid_item: GUID {
            data1: 0,
            data2: 0,
            data3: 0,
            data4: [0; 8],
        },
        h_balloon_icon: 0,
    };
    fill_tip(&mut data.sz_tip, tooltip);
    data
}

unsafe fn show_context_menu(hwnd: HWND) {
    let hmenu = unsafe { CreatePopupMenu() };
    if hmenu == 0 {
        return;
    }
    let show_label = to_wide_null("Show UI");
    let pause_label = to_wide_null("Pause Local Agent");
    let stop_label = to_wide_null("Emergency Stop");
    let exit_label = to_wide_null("Exit");

    unsafe {
        AppendMenuW(hmenu, MF_STRING, CMD_SHOW_UI, show_label.as_ptr());
        AppendMenuW(hmenu, MF_STRING, CMD_PAUSE_AGENT, pause_label.as_ptr());
        AppendMenuW(hmenu, MF_STRING, CMD_EMERGENCY_STOP, stop_label.as_ptr());
        AppendMenuW(hmenu, MF_SEPARATOR, 0, null());
        AppendMenuW(hmenu, MF_STRING, CMD_EXIT_APP, exit_label.as_ptr());

        let mut pt = POINT { x: 0, y: 0 };
        GetCursorPos(&mut pt);
        SetForegroundWindow(hwnd);
        let selected = TrackPopupMenu(
            hmenu,
            TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
            pt.x,
            pt.y,
            0,
            hwnd,
            null(),
        ) as usize;
        // Win32 KB135788: force task switch so clicking outside properly dismisses popup menu.
        PostMessageW(hwnd, WM_NULL, 0, 0);
        DestroyMenu(hmenu);

        match selected {
            CMD_SHOW_UI => send_tray_action(TrayMenuAction::ShowUi),
            CMD_PAUSE_AGENT => send_tray_action(TrayMenuAction::PauseAgent),
            CMD_EMERGENCY_STOP => send_tray_action(TrayMenuAction::EmergencyStop),
            CMD_EXIT_APP => send_tray_action(TrayMenuAction::ExitApp),
            _ => {}
        }
    }
}

unsafe extern "system" fn tray_wnd_proc(
    hwnd: HWND,
    msg: UINT,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    match msg {
        WM_TRAY_CALLBACK => {
            let event = (lparam as usize) & 0xFFFF;
            if event == WM_LBUTTONDBLCLK {
                send_tray_action(TrayMenuAction::ShowUi);
            } else if event == WM_RBUTTONUP || event == WM_CONTEXTMENU {
                unsafe { show_context_menu(hwnd) };
            }
            0
        }
        WM_COMMAND => {
            match wparam & 0xFFFF {
                CMD_SHOW_UI => send_tray_action(TrayMenuAction::ShowUi),
                CMD_PAUSE_AGENT => send_tray_action(TrayMenuAction::PauseAgent),
                CMD_EMERGENCY_STOP => send_tray_action(TrayMenuAction::EmergencyStop),
                CMD_EXIT_APP => send_tray_action(TrayMenuAction::ExitApp),
                _ => {}
            }
            0
        }
        WM_CLOSE => {
            unsafe {
                DestroyWindow(hwnd);
            }
            0
        }
        WM_DESTROY => {
            let nid = make_notify_data(hwnd, 0, "");
            unsafe {
                Shell_NotifyIconW(NIM_DELETE, &nid);
                PostQuitMessage(0);
            }
            0
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

/// Non-blocking handle to the Windows system tray icon thread.
pub struct WindowsTrayController {
    hwnd: Arc<AtomicIsize>,
    exited: Arc<AtomicBool>,
    action_rx: Receiver<TrayMenuAction>,
    join_handle: Option<JoinHandle<()>>,
}

impl WindowsTrayController {
    /// Starts the hidden Win32 tray message-loop thread and installs the system tray icon.
    ///
    /// Takes a cloned `egui::Context` so tray menu clicks immediately call `ctx.request_repaint()`
    /// and wake a hidden/idle `eframe` window (P1-1 Rev-B).
    pub fn start(repaint_ctx: egui::Context) -> Result<Self, String> {
        let (action_tx, action_rx) = mpsc::channel();
        let slot = TRAY_ACTION_TX.get_or_init(|| std::sync::Mutex::new(None));
        if let Ok(mut guard) = slot.lock() {
            *guard = Some(TrayCallbackChannel {
                tx: action_tx,
                repaint_ctx,
            });
        }

        let hwnd_shared = Arc::new(AtomicIsize::new(0));
        let hwnd_bg = Arc::clone(&hwnd_shared);
        let exited = Arc::new(AtomicBool::new(false));
        let exited_bg = Arc::clone(&exited);
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();

        let join_handle = thread::Builder::new()
            .name("windows-system-tray".to_string())
            .spawn(move || {
                run_tray_message_loop(hwnd_bg, ready_tx);
                clear_tray_action_channel();
                exited_bg.store(true, Ordering::Release);
            })
            .map_err(|err| {
                clear_tray_action_channel();
                format!("failed to spawn Windows tray thread: {err}")
            })?;

        match ready_rx.recv_timeout(Duration::from_millis(1_000)) {
            Ok(Ok(())) => Ok(Self {
                hwnd: hwnd_shared,
                exited,
                action_rx,
                join_handle: Some(join_handle),
            }),
            Ok(Err(err)) => {
                clear_tray_action_channel();
                Err(err)
            }
            Err(_) => {
                clear_tray_action_channel();
                Err("Windows tray initialization timed out".to_string())
            }
        }
    }

    /// Non-blocking drain of pending tray context menu actions for the egui render loop.
    pub fn try_drain_actions(&self) -> Vec<TrayMenuAction> {
        let mut out = Vec::new();
        loop {
            match self.action_rx.try_recv() {
                Ok(act) => out.push(act),
                Err(TryRecvError::Empty | TryRecvError::Disconnected) => break,
            }
        }
        out
    }

    /// Removes the tray icon and stops the hidden Win32 message loop with a bounded wait.
    pub fn shutdown(&mut self) {
        clear_tray_action_channel();
        let hwnd = self.hwnd.swap(0, Ordering::AcqRel);
        if hwnd != 0 {
            unsafe {
                PostMessageW(hwnd, WM_CLOSE, 0, 0);
            }
        }
        let deadline = Instant::now() + Duration::from_millis(250);
        while !self.exited.load(Ordering::Acquire) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        if let Some(handle) = self.join_handle.take()
            && self.exited.load(Ordering::Acquire)
        {
            let _ = handle.join();
        }
    }
}

impl Drop for WindowsTrayController {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn run_tray_message_loop(hwnd_shared: Arc<AtomicIsize>, ready_tx: Sender<Result<(), String>>) {
    let class_name = to_wide_null("AiAgentDesktopTrayWindowClass");
    let window_name = to_wide_null("aiagent-md Tray");

    let h_instance = unsafe { GetModuleHandleW(null()) };
    let h_icon = unsafe { LoadIconW(0, IDI_APPLICATION) };

    let wc = WNDCLASSEXW {
        cb_size: std::mem::size_of::<WNDCLASSEXW>() as UINT,
        style: 0,
        lpfn_wnd_proc: Some(tray_wnd_proc),
        cb_cls_extra: 0,
        cb_wnd_extra: 0,
        h_instance,
        h_icon,
        h_cursor: 0,
        hbr_background: 0,
        lpsz_menu_name: null(),
        lpsz_class_name: class_name.as_ptr(),
        h_icon_sm: h_icon,
    };

    unsafe {
        // Ignore already-registered error when tray is toggled off/on in the same process.
        let _ = RegisterClassExW(&wc);
        let hwnd = CreateWindowExW(
            0,
            class_name.as_ptr(),
            window_name.as_ptr(),
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            h_instance,
            null_mut(),
        );
        if hwnd == 0 {
            let _ = ready_tx.send(Err("CreateWindowExW failed for tray window".to_string()));
            return;
        }

        let nid = make_notify_data(hwnd, h_icon, "aiagent-md Local Device Agent");
        if Shell_NotifyIconW(NIM_ADD, &nid) == 0 {
            DestroyWindow(hwnd);
            let _ = ready_tx.send(Err("Shell_NotifyIconW(NIM_ADD) failed".to_string()));
            return;
        }

        hwnd_shared.store(hwnd, Ordering::Release);
        let _ = ready_tx.send(Ok(()));

        let mut msg = MSG {
            hwnd: 0,
            message: 0,
            wparam: 0,
            lparam: 0,
            time: 0,
            pt: POINT { x: 0, y: 0 },
        };
        while GetMessageW(&mut msg, 0, 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}
