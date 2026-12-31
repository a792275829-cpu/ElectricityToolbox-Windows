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
        Graphics::{
            Dwm::{
                DwmSetWindowAttribute, DWMWA_CAPTION_COLOR, DWMWA_TEXT_COLOR,
                DWMWA_USE_IMMERSIVE_DARK_MODE,
            },
            Gdi::*,
        },
        System::{
            LibraryLoader::GetModuleHandleW,
            Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_DWORD},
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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WindowWait {
    Ready,
    Exited,
    TimedOut,
    Unavailable,
}

pub(crate) const WINDOW_READY_TIMEOUT_MS: u32 = 180_000;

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

    pub(crate) fn wait_for_window(&self, pid: u32) -> WindowWait {
        let Some(event) = self.ready.as_ref() else {
            return WindowWait::Unavailable;
        };
        // The transaction must roll back if the window fails to become ready.
        let timeout = WINDOW_READY_TIMEOUT_MS;
        let process = if pid == 0 {
            null_mut()
        } else {
            unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, pid) }
        };
        if process.is_null() {
            let wait_ms = if pid == 0 { timeout } else { 0 };
            let result = unsafe { WaitForSingleObject(event.handle, wait_ms) };
            return match result {
                0 => WindowWait::Ready,
                258 if pid == 0 => WindowWait::TimedOut,
                258 => WindowWait::Exited,
                _ => WindowWait::Unavailable,
            };
        }
        let handles = [event.handle, process];
        let result = unsafe {
            let result = WaitForMultipleObjects(handles.len() as u32, handles.as_ptr(), 0, timeout);
            CloseHandle(process);
            result
        };
        match result {
            0 => WindowWait::Ready,
            1 => WindowWait::Exited,
            258 => WindowWait::TimedOut,
            _ => WindowWait::Unavailable,
        }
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
    high_contrast: bool,
    dark: bool,
}

// COLORREF stores red in the low byte. Synced with `desktop/gpui/src/theme.rs`.
const fn color(rgb: u32) -> COLORREF {
    ((rgb & 0xff0000) >> 16) | (rgb & 0x00ff00) | ((rgb & 0x0000ff) << 16)
}

unsafe fn is_dark_theme() -> bool {
    let mut value: u32 = 1;
    let mut size = size_of::<u32>() as u32;
    let status = RegGetValueW(
        HKEY_CURRENT_USER,
        w!(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"),
        w!("AppsUseLightTheme"),
        RRF_RT_REG_DWORD,
        null_mut(),
        std::ptr::from_mut(&mut value).cast(),
        &mut size,
    );
    status == 0 && value == 0
}

unsafe fn apply_window_theme(window: HWND, palette: Palette) {
    if palette.high_contrast {
        return;
    }
    let dark: i32 = i32::from(palette.dark);
    let _ = DwmSetWindowAttribute(
        window,
        DWMWA_USE_IMMERSIVE_DARK_MODE as u32,
        std::ptr::from_ref(&dark).cast(),
        size_of::<i32>() as u32,
    );
    let _ = DwmSetWindowAttribute(
        window,
        DWMWA_CAPTION_COLOR as u32,
        std::ptr::from_ref(&palette.background).cast(),
        size_of::<COLORREF>() as u32,
    );
    let _ = DwmSetWindowAttribute(
        window,
        DWMWA_TEXT_COLOR as u32,
        std::ptr::from_ref(&palette.text).cast(),
        size_of::<COLORREF>() as u32,
    );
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
                    high_contrast: true,
                    dark: false,
                }
            } else if is_dark_theme() {
                Palette {
                    background: color(0x1B222A),
                    text: color(0xE6EEF5),
                    track: color(0x2A3644),
                    border: color(0x2A3644),
                    accent: color(0x68B0E8),
                    high_contrast: false,
                    dark: true,
                }
            } else {
                Palette {
                    background: color(0xFFFFFF),
                    text: color(0x16202A),
                    track: color(0xE1E7EE),
                    border: color(0xE1E7EE),
                    accent: color(0x1D567E),
                    high_contrast: false,
                    dark: false,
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

unsafe fn paint_track(dc: HDC, view: &ProgressView, palette: Palette) {
    let width = view.track.right - view.track.left;
    let height = view.track.bottom - view.track.top;
    if width <= 0 || height <= 0 {
        return;
    }
    let mem_dc = CreateCompatibleDC(dc);
    let bitmap = if mem_dc.is_null() {
        null_mut()
    } else {
        CreateCompatibleBitmap(dc, width, height)
    };
    let (target_dc, origin_x, origin_y, old_bitmap) = if !mem_dc.is_null() && !bitmap.is_null() {
        let prev = SelectObject(mem_dc, bitmap);
        (mem_dc, 0, 0, prev)
    } else {
        (dc, view.track.left, view.track.top, null_mut())
    };

    let local = RECT {
        left: origin_x,
        top: origin_y,
        right: origin_x + width,
        bottom: origin_y + height,
    };
    fill(target_dc, &local, palette.background);

    let prev_brush = SelectObject(target_dc, GetStockObject(DC_BRUSH));
    let prev_pen = SelectObject(
        target_dc,
        GetStockObject(if palette.high_contrast { DC_PEN } else { NULL_PEN }),
    );
    let radius = height;
    SetDCBrushColor(target_dc, palette.track);
    if palette.high_contrast {
        SetDCPenColor(target_dc, palette.border);
    }
    RoundRect(
        target_dc,
        local.left,
        local.top,
        local.right + i32::from(!palette.high_contrast),
        local.bottom + i32::from(!palette.high_contrast),
        radius,
        radius,
    );

    let pad = i32::from(palette.high_contrast);
    let seg_left = local.left + pad + view.offset.get();
    let seg_right = (seg_left + view.segment_width).min(local.right - pad);
    SelectObject(target_dc, GetStockObject(NULL_PEN));
    SetDCBrushColor(target_dc, palette.accent);
    RoundRect(
        target_dc,
        seg_left,
        local.top + pad,
        seg_right + 1,
        local.bottom - pad + 1,
        (height - 2 * pad).max(2),
        (height - 2 * pad).max(2),
    );

    SelectObject(target_dc, prev_pen);
    SelectObject(target_dc, prev_brush);

    if !mem_dc.is_null() && !bitmap.is_null() {
        BitBlt(
            dc,
            view.track.left,
            view.track.top,
            width,
            height,
            mem_dc,
            0,
            0,
            SRCCOPY,
        );
        SelectObject(mem_dc, old_bitmap);
    }
    if !bitmap.is_null() {
        DeleteObject(bitmap);
    }
    if !mem_dc.is_null() {
        DeleteDC(mem_dc);
    }
}

unsafe fn create_ui_font(dpi: i32) -> HFONT {
    let mut lf: LOGFONTW = zeroed();
    lf.lfHeight = -(14 * dpi + 48) / 96;
    lf.lfWeight = FW_NORMAL as i32;
    lf.lfQuality = CLEARTYPE_QUALITY as u8;
    let face = wide("Microsoft YaHei UI");
    let count = face.len().min(lf.lfFaceName.len());
    lf.lfFaceName[..count].copy_from_slice(&face[..count]);
    let font = CreateFontIndirectW(&lf);
    if !font.is_null() {
        return font;
    }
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
        return CreateFontIndirectW(&metrics.lfMessageFont);
    }
    null_mut()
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
                paint_track(dc, view, palette);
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
                apply_window_theme(window, appearance.palette);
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
        let client_width = px(384);
        let inset = px(24);
        let appearance = Appearance::current();
        let view = ProgressView {
            track: RECT {
                left: inset,
                top: px(58),
                right: client_width - inset,
                bottom: px(66),
            },
            segment_width: px(84),
            offset: Cell::new(0),
            palette: Cell::new(appearance.palette),
            animate: Cell::new(appearance.animate),
        };
        let travel = view.track.right
            - view.track.left
            - 2 * i32::from(appearance.palette.high_contrast)
            - view.segment_width;
        if !view.animate.get() {
            view.offset.set(travel / 2);
        }

        let style = WS_CAPTION | WS_CLIPCHILDREN;
        let mut rect = RECT { left: 0, top: 0, right: client_width, bottom: px(92) };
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
        apply_window_theme(window, appearance.palette);
        let label = CreateWindowExW(
            0, w!("STATIC"), w!("正在等待旧版退出…"), WS_CHILD | WS_VISIBLE,
            inset, px(22), client_width - 2 * inset, px(24),
            window, null_mut(), instance, null_mut(),
        );
        let mut font = null_mut();
        if !label.is_null() {
            font = create_ui_font(dpi);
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
