//! Keep a native progress window alive while the old toolkit is closed.
use std::{
    cell::Cell,
    mem::{size_of, zeroed},
    ptr::null_mut,
    sync::{
        mpsc::{self, Receiver, RecvTimeoutError, Sender},
        OnceLock,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
use windows_sys::{
    core::w,
    Win32::{
        Foundation::{CloseHandle, COLORREF, HANDLE, HWND, LPARAM, LRESULT, RECT, WPARAM},
        Graphics::Gdi::*,
        System::{
            LibraryLoader::GetModuleHandleW,
            Threading::{
                CreateEventW, OpenProcess, WaitForMultipleObjects, WaitForSingleObject,
                PROCESS_SYNCHRONIZE,
            },
        },
        UI::{
            Accessibility::{HCF_HIGHCONTRASTON, HIGHCONTRASTW},
            WindowsAndMessaging::*,
        },
    },
};

struct ReadyEvent {
    name: String,
    handle: HANDLE,
}

impl Drop for ReadyEvent {
    fn drop(&mut self) {
        unsafe { CloseHandle(self.handle); }
    }
}

pub(crate) struct Progress {
    sender: Option<Sender<&'static str>>,
    window: Option<JoinHandle<()>>,
    ready: Option<ReadyEvent>,
}

impl Progress {
    pub(crate) fn start(token: &str) -> Self {
        let name = format!(r"Local\ElectricityToolbox.UpdateReady.{token}");
        let handle = unsafe { CreateEventW(null_mut(), 1, 0, wide(&name).as_ptr()) };
        let ready = (!handle.is_null()).then(|| ReadyEvent { name, handle });
        let (sender, receiver) = mpsc::channel();
        // Drop joins the window thread before closing the event handle.
        let event = handle as usize;
        let window = thread::Builder::new().name("update-progress".into())
            .spawn(move || show_progress(receiver, event as HANDLE))
            .ok();
        Self { sender: Some(sender), window, ready }
    }

    pub(crate) fn set(&self, label: &'static str) {
        if let Some(sender) = &self.sender {
            let _ = sender.send(label);
        }
    }

    pub(crate) fn ready_name(&self) -> Option<&str> {
        self.ready.as_ref().map(|event| event.name.as_str())
    }

    pub(crate) fn wait_for_window(&self, pid: u32) -> Option<bool> {
        let event = self.ready.as_ref()?;
        // Leave restart and rollback policy to the installer. This timeout
        // only limits how long the status window can remain on screen.
        let timeout = 90_000;
        let process = if pid == 0 { null_mut() } else {
            unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) }
        };
        let result = unsafe {
            if process.is_null() {
                WaitForSingleObject(event.handle, if pid == 0 { timeout } else { 0 })
            } else {
                let handles = [event.handle, process];
                let result = WaitForMultipleObjects(handles.len() as u32, handles.as_ptr(), 0, timeout);
                CloseHandle(process);
                result
            }
        };
        Some(result == 0)
    }
}

impl Drop for Progress {
    fn drop(&mut self) {
        self.sender.take();
        if let Some(window) = self.window.take() {
            let _ = window.join();
        }
    }
}

fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(Some(0)).collect()
}

#[derive(Clone, Copy)]
struct Palette {
    background: COLORREF,
    text: COLORREF,
    track: COLORREF,
    border: COLORREF,
    accent: COLORREF,
}

// COLORREF stores red in the low byte. Match the Tk tokens in toolbox_ui_palette.py.
const fn color(rgb: u32) -> COLORREF {
    ((rgb & 0xff0000) >> 16) | (rgb & 0x00ff00) | ((rgb & 0x0000ff) << 16)
}

struct Appearance {
    palette: Palette,
    animate: bool,
}

impl Appearance {
    fn current() -> Self {
        let mut contrast = HIGHCONTRASTW {
            cbSize: size_of::<HIGHCONTRASTW>() as u32,
            ..Default::default()
        };
        let mut animate = 0;
        unsafe {
            let use_system_colors = SystemParametersInfoW(
                SPI_GETHIGHCONTRAST,
                contrast.cbSize,
                std::ptr::from_mut(&mut contrast).cast(),
                0,
            ) == 0
                || contrast.dwFlags & HCF_HIGHCONTRASTON != 0;
            SystemParametersInfoW(
                SPI_GETCLIENTAREAANIMATION,
                0,
                std::ptr::from_mut(&mut animate).cast(),
                0,
            );
            let palette = if use_system_colors {
                Palette {
                    background: GetSysColor(COLOR_WINDOW),
                    text: GetSysColor(COLOR_WINDOWTEXT),
                    track: GetSysColor(COLOR_WINDOW),
                    border: GetSysColor(COLOR_WINDOWTEXT),
                    accent: GetSysColor(COLOR_HIGHLIGHT),
                }
            } else {
                Palette {
                    background: color(0xF8F5EF),
                    text: color(0x2D2823),
                    track: color(0xF0EBE2),
                    border: color(0xDCD2C6),
                    accent: color(0x955438),
                }
            };
            Self {
                palette,
                animate: animate != 0,
            }
        }
    }
}

struct ProgressView {
    track: RECT,
    segment_width: i32,
    offset: Cell<i32>,
    palette: Cell<Palette>,
    animate: Cell<bool>,
}

unsafe fn fill(dc: HDC, rect: &RECT, color: COLORREF) {
    SetDCBrushColor(dc, color);
    FillRect(dc, rect, GetStockObject(DC_BRUSH));
}

unsafe extern "system" fn window_proc(
    window: HWND,
    message: u32,
    wparam: WPARAM,
    lparam: LPARAM,
) -> LRESULT {
    if message == WM_NCCREATE {
        let creation = &*(lparam as *const CREATESTRUCTW);
        SetWindowLongPtrW(window, GWLP_USERDATA, creation.lpCreateParams as isize);
    }
    // The window thread owns the view until after DestroyWindow returns.
    if let Some(view) = (GetWindowLongPtrW(window, GWLP_USERDATA) as *const ProgressView).as_ref() {
        let palette = view.palette.get();
        match message {
            WM_ERASEBKGND => return 1, // WM_PAINT fills the background and track together.
            WM_PAINT => {
                let mut paint = PAINTSTRUCT::default();
                let dc = BeginPaint(window, &mut paint);
                if EqualRect(&paint.rcPaint, &view.track) == 0 {
                    fill(dc, &paint.rcPaint, palette.background);
                }
                SetDCBrushColor(dc, palette.border);
                FrameRect(dc, &view.track, GetStockObject(DC_BRUSH));
                let interior = RECT {
                    left: view.track.left + 1,
                    top: view.track.top + 1,
                    right: view.track.right - 1,
                    bottom: view.track.bottom - 1,
                };
                let left = interior.left + view.offset.get();
                let right = left + view.segment_width;
                fill(dc, &RECT { right: left, ..interior }, palette.track);
                fill(dc, &RECT { left, right, ..interior }, palette.accent);
                fill(dc, &RECT { left: right, ..interior }, palette.track);
                EndPaint(window, &paint);
                return 0;
            }
            WM_CTLCOLORSTATIC => {
                let dc = wparam as HDC;
                SetTextColor(dc, palette.text);
                SetBkColor(dc, palette.background);
                SetDCBrushColor(dc, palette.background);
                return GetStockObject(DC_BRUSH) as LRESULT;
            }
            WM_SETTINGCHANGE | WM_SYSCOLORCHANGE | WM_THEMECHANGED => {
                let appearance = Appearance::current();
                view.palette.set(appearance.palette);
                view.animate.set(appearance.animate);
                RedrawWindow(
                    window,
                    std::ptr::null(),
                    null_mut(),
                    RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN,
                );
            }
            _ => {}
        }
    }
    DefWindowProcW(window, message, wparam, lparam)
}

fn show_progress(receiver: Receiver<&'static str>, ready: HANDLE) {
    unsafe {
        static CLASS: OnceLock<u16> = OnceLock::new();
        let instance = GetModuleHandleW(std::ptr::null());
        let class_name = w!("ElectricityToolbox.UpdateProgress");
        let atom = *CLASS.get_or_init(|| {
            RegisterClassW(&WNDCLASSW {
                lpfnWndProc: Some(window_proc),
                hInstance: instance,
                hCursor: LoadCursorW(null_mut(), IDC_ARROW),
                lpszClassName: class_name,
                ..Default::default()
            })
        });
        if atom == 0 {
            return;
        }

        let screen = GetDC(null_mut());
        let dpi = if screen.is_null() {
            96
        } else {
            let dpi = GetDeviceCaps(screen, LOGPIXELSY as i32);
            ReleaseDC(null_mut(), screen);
            dpi.max(96)
        };
        let px = |value| (value * dpi + 48) / 96;
        let client_width = px(366);
        let inset = px(24);
        let appearance = Appearance::current();
        let view = ProgressView {
            track: RECT {
                left: inset,
                top: px(54),
                right: client_width - inset,
                bottom: px(64),
            },
            segment_width: px(64),
            offset: Cell::new(0),
            palette: Cell::new(appearance.palette),
            animate: Cell::new(appearance.animate),
        };
        let travel = view.track.right - view.track.left - 2 - view.segment_width;
        if !view.animate.get() {
            view.offset.set(travel / 2);
        }

        let style = WS_CAPTION | WS_CLIPCHILDREN;
        let mut rect = RECT { left: 0, top: 0, right: client_width, bottom: px(88) };
        AdjustWindowRect(&mut rect, style, 0);
        let width = rect.right - rect.left;
        let height = rect.bottom - rect.top;
        let window = CreateWindowExW(
            WS_EX_TOOLWINDOW, class_name, w!("电力工具箱 · 软件更新"), style,
            (GetSystemMetrics(SM_CXSCREEN) - width) / 2,
            (GetSystemMetrics(SM_CYSCREEN) - height) / 2,
            width, height, null_mut(), null_mut(), instance, std::ptr::from_ref(&view).cast(),
        );
        if window.is_null() {
            return;
        }
        let label = CreateWindowExW(
            0, w!("STATIC"), w!("正在等待旧版退出…"), WS_CHILD | WS_VISIBLE,
            inset, px(20), client_width - 2 * inset, px(28),
            window, null_mut(), instance, null_mut(),
        );
        let mut font = null_mut();
        if !label.is_null() {
            let mut metrics = NONCLIENTMETRICSW {
                cbSize: size_of::<NONCLIENTMETRICSW>() as u32,
                ..Default::default()
            };
            if SystemParametersInfoW(
                SPI_GETNONCLIENTMETRICS,
                metrics.cbSize,
                std::ptr::from_mut(&mut metrics).cast(),
                0,
            ) != 0
            {
                metrics.lfMessageFont.lfHeight = metrics.lfMessageFont.lfHeight.min(-(11 * dpi + 36) / 72);
                font = CreateFontIndirectW(&metrics.lfMessageFont);
            }
            let label_font = if font.is_null() {
                GetStockObject(DEFAULT_GUI_FONT)
            } else {
                font
            };
            SendMessageW(label, WM_SETFONT, label_font as usize, 1);
        }
        ShowWindow(window, SW_SHOWNOACTIVATE);
        let mut message: MSG = zeroed();
        let start = Instant::now();
        loop {
            if !ready.is_null() && WaitForSingleObject(ready, 0) == 0 {
                break;
            }
            match receiver.recv_timeout(Duration::from_millis(30)) {
                Ok(text) if !label.is_null() => { SetWindowTextW(label, wide(text).as_ptr()); }
                Ok(_) | Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => break,
            }
            let offset = if view.animate.get() {
                let distance = start.elapsed().as_millis() * px(250) as u128 / 1000;
                let step = (distance % (2 * travel as u128)) as i32;
                travel - (travel - step).abs()
            } else {
                travel / 2
            };
            if view.offset.replace(offset) != offset {
                InvalidateRect(window, &view.track, 0);
            }
            while PeekMessageW(&mut message, null_mut(), 0, 0, PM_REMOVE) != 0 {
                TranslateMessage(&message);
                DispatchMessageW(&message);
            }
        }
        DestroyWindow(window);
        if !font.is_null() {
            DeleteObject(font);
        }
    }
}
