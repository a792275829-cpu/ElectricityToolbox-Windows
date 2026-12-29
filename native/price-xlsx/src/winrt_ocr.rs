//! Native Windows Runtime (WinRT) Simplified Chinese OCR for PDF image labels.
//! Uses combase.dll directly so Cargo.lock stays lean with zero extra WinRT crates.
use serde_json::{json, Value};

type Error = Box<dyn std::error::Error>;

#[cfg(windows)]
mod imp {
    use super::*;
    use std::ffi::c_void;
    use std::path::Path;
    use std::ptr;
    use std::sync::OnceLock;
    use std::thread;
    use std::time::{Duration, Instant};

    type HResult = i32;
    type HString = *mut c_void;

    const S_OK: HResult = 0;
    const S_FALSE: HResult = 1;
    const RO_INIT_MULTITHREADED: i32 = 1;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct Guid {
        data1: u32,
        data2: u16,
        data3: u16,
        data4: [u8; 8],
    }

    impl Guid {
        const fn from_u128(v: u128) -> Self {
            Self {
                data1: (v >> 96) as u32,
                data2: ((v >> 80) & 0xffff) as u16,
                data3: ((v >> 64) & 0xffff) as u16,
                data4: (v as u64).to_be_bytes(),
            }
        }
    }

    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct Rect {
        x: f32,
        y: f32,
        width: f32,
        height: f32,
    }

    const IID_IASYNC_INFO: Guid = Guid::from_u128(0x00000036_0000_0000_c000_000000000046);
    const IID_ICLOSABLE: Guid = Guid::from_u128(0x30d5a829_7fa4_4026_83bb_d75bae4ea99e);
    const IID_ISTORAGE_FILE_STATICS: Guid = Guid::from_u128(0x5984c710_daf2_43c8_8bb4_a4d3eacfd03f);
    const IID_IBITMAP_DECODER_STATICS: Guid = Guid::from_u128(0x438ccb26_bcef_4e95_bad6_23a822e58d01);
    const IID_IBITMAP_FRAME_WITH_SOFTWARE_BITMAP: Guid =
        Guid::from_u128(0xfe287c9a_420c_4963_87ad_691436e08383);
    const IID_ILANGUAGE_FACTORY: Guid = Guid::from_u128(0x9b0252ac_0c27_44f8_b792_9793fb66c63e);
    const IID_IOCR_ENGINE_STATICS: Guid = Guid::from_u128(0x5bffa85a_3384_3540_9940_699120d428a8);

    struct CombaseApi {
        ro_initialize: unsafe extern "system" fn(i32) -> HResult,
        ro_get_activation_factory:
            unsafe extern "system" fn(HString, *const Guid, *mut *mut c_void) -> HResult,
        windows_create_string:
            unsafe extern "system" fn(*const u16, u32, *mut HString) -> HResult,
        windows_delete_string: unsafe extern "system" fn(HString) -> HResult,
        windows_get_string_raw_buffer:
            unsafe extern "system" fn(HString, *mut u32) -> *const u16,
    }

    fn combase() -> Result<&'static CombaseApi, String> {
        use windows_sys::Win32::System::LibraryLoader::{GetProcAddress, LoadLibraryW};
        static API: OnceLock<Result<CombaseApi, String>> = OnceLock::new();
        API.get_or_init(|| {
            let dll: Vec<u16> = "combase.dll\0".encode_utf16().collect();
            let module = unsafe { LoadLibraryW(dll.as_ptr()) };
            if module.is_null() {
                return Err("无法加载 combase.dll".into());
            }
            unsafe fn sym<T>(
                module: *mut c_void,
                name: &[u8],
            ) -> Result<T, String> {
                let proc = unsafe { GetProcAddress(module, name.as_ptr()) };
                let Some(f) = proc else {
                    return Err(format!(
                        "combase.dll 缺少导出函数 {}",
                        String::from_utf8_lossy(name).trim_end_matches('\0')
                    ));
                };
                Ok(unsafe { std::mem::transmute_copy(&f) })
            }
            unsafe {
                Ok(CombaseApi {
                    ro_initialize: sym(module, b"RoInitialize\0")?,
                    ro_get_activation_factory: sym(module, b"RoGetActivationFactory\0")?,
                    windows_create_string: sym(module, b"WindowsCreateString\0")?,
                    windows_delete_string: sym(module, b"WindowsDeleteString\0")?,
                    windows_get_string_raw_buffer: sym(module, b"WindowsGetStringRawBuffer\0")?,
                })
            }
        })
        .as_ref()
        .map_err(Clone::clone)
    }

    #[repr(C)]
    struct IUnknownVtbl {
        query_interface:
            unsafe extern "system" fn(*mut c_void, *const Guid, *mut *mut c_void) -> HResult,
        add_ref: unsafe extern "system" fn(*mut c_void) -> u32,
        release: unsafe extern "system" fn(*mut c_void) -> u32,
    }

    #[repr(C)]
    struct IInspectableVtbl {
        base: IUnknownVtbl,
        _get_iids: usize,
        _get_runtime_class_name: usize,
        _get_trust_level: usize,
    }

    #[repr(C)]
    struct IClosableVtbl {
        base: IInspectableVtbl,
        close: unsafe extern "system" fn(*mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IAsyncInfoVtbl {
        base: IInspectableVtbl,
        _id: usize,
        status: unsafe extern "system" fn(*mut c_void, *mut i32) -> HResult,
        error_code: unsafe extern "system" fn(*mut c_void, *mut HResult) -> HResult,
        cancel: unsafe extern "system" fn(*mut c_void) -> HResult,
        close: unsafe extern "system" fn(*mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IAsyncOperationVtbl {
        base: IInspectableVtbl,
        _set_completed: usize,
        _completed: usize,
        get_results: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IStorageFileStaticsVtbl {
        base: IInspectableVtbl,
        get_file_from_path_async:
            unsafe extern "system" fn(*mut c_void, HString, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IStorageFileVtbl {
        base: IInspectableVtbl,
        _file_type: usize,
        _content_type: usize,
        open_async: unsafe extern "system" fn(*mut c_void, i32, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IBitmapDecoderStaticsVtbl {
        base: IInspectableVtbl,
        _bmp_decoder_id: usize,
        _jpeg_decoder_id: usize,
        _png_decoder_id: usize,
        _tiff_decoder_id: usize,
        _gif_decoder_id: usize,
        _jpeg_xr_decoder_id: usize,
        _ico_decoder_id: usize,
        _get_decoder_information_enumerator: usize,
        create_async:
            unsafe extern "system" fn(*mut c_void, *mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IBitmapFrameWithSoftwareBitmapVtbl {
        base: IInspectableVtbl,
        get_software_bitmap_async:
            unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct ISoftwareBitmapVtbl {
        base: IInspectableVtbl,
        _bitmap_pixel_format: usize,
        _bitmap_alpha_mode: usize,
        pixel_width: unsafe extern "system" fn(*mut c_void, *mut i32) -> HResult,
        pixel_height: unsafe extern "system" fn(*mut c_void, *mut i32) -> HResult,
    }

    #[repr(C)]
    struct ILanguageFactoryVtbl {
        base: IInspectableVtbl,
        create_language:
            unsafe extern "system" fn(*mut c_void, HString, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IOcrEngineStaticsVtbl {
        base: IInspectableVtbl,
        _max_image_dimension: usize,
        _available_recognizer_languages: usize,
        _is_language_supported: usize,
        try_create_from_language:
            unsafe extern "system" fn(*mut c_void, *mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IOcrEngineVtbl {
        base: IInspectableVtbl,
        recognize_async:
            unsafe extern "system" fn(*mut c_void, *mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IOcrResultVtbl {
        base: IInspectableVtbl,
        lines: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HResult,
    }

    #[repr(C)]
    struct IVectorViewVtbl {
        base: IInspectableVtbl,
        get_at: unsafe extern "system" fn(*mut c_void, u32, *mut *mut c_void) -> HResult,
        size: unsafe extern "system" fn(*mut c_void, *mut u32) -> HResult,
    }

    #[repr(C)]
    struct IOcrLineVtbl {
        base: IInspectableVtbl,
        words: unsafe extern "system" fn(*mut c_void, *mut *mut c_void) -> HResult,
        text: unsafe extern "system" fn(*mut c_void, *mut HString) -> HResult,
    }

    #[repr(C)]
    struct IOcrWordVtbl {
        base: IInspectableVtbl,
        bounding_rect: unsafe extern "system" fn(*mut c_void, *mut Rect) -> HResult,
    }

    struct ComPtr {
        ptr: *mut c_void,
        close_on_drop: bool,
    }

    impl ComPtr {
        fn new(ptr: *mut c_void) -> Result<Self, String> {
            if ptr.is_null() {
                Err("WinRT returned null interface pointer".into())
            } else {
                Ok(Self {
                    ptr,
                    close_on_drop: false,
                })
            }
        }

        fn closable(ptr: *mut c_void) -> Result<Self, String> {
            let mut this = Self::new(ptr)?;
            this.close_on_drop = true;
            Ok(this)
        }

        unsafe fn vtbl<T>(&self) -> &T {
            unsafe { &*(*(self.ptr as *const *const T)) }
        }

        fn query(&self, iid: &Guid) -> Result<ComPtr, String> {
            let mut out = ptr::null_mut();
            let hr = unsafe {
                let vtbl = self.vtbl::<IUnknownVtbl>();
                (vtbl.query_interface)(self.ptr, iid, &mut out)
            };
            check_hr(hr, "QueryInterface")?;
            ComPtr::new(out)
        }
    }

    impl Drop for ComPtr {
        fn drop(&mut self) {
            if self.ptr.is_null() {
                return;
            }
            if self.close_on_drop {
                if let Ok(closable) = self.query(&IID_ICLOSABLE) {
                    unsafe {
                        let _ = (closable.vtbl::<IClosableVtbl>().close)(closable.ptr);
                    }
                }
            }
            unsafe {
                let vtbl = self.vtbl::<IUnknownVtbl>();
                (vtbl.release)(self.ptr);
            }
        }
    }

    struct WinRtString(HString);

    impl WinRtString {
        fn new(text: &str) -> Result<Self, String> {
            let api = combase()?;
            let wide: Vec<u16> = text.encode_utf16().collect();
            let mut raw = ptr::null_mut();
            let hr = unsafe { (api.windows_create_string)(wide.as_ptr(), wide.len() as u32, &mut raw) };
            check_hr(hr, "WindowsCreateString")?;
            Ok(Self(raw))
        }

        fn to_rust_string(&self) -> String {
            if self.0.is_null() {
                return String::new();
            }
            let Ok(api) = combase() else {
                return String::new();
            };
            let mut len = 0u32;
            let buf = unsafe { (api.windows_get_string_raw_buffer)(self.0, &mut len) };
            if buf.is_null() || len == 0 {
                return String::new();
            }
            let slice = unsafe { std::slice::from_raw_parts(buf, len as usize) };
            String::from_utf16_lossy(slice)
        }
    }

    impl Drop for WinRtString {
        fn drop(&mut self) {
            if !self.0.is_null() {
                if let Ok(api) = combase() {
                    unsafe {
                        let _ = (api.windows_delete_string)(self.0);
                    }
                }
            }
        }
    }

    fn check_hr(hr: HResult, step: &str) -> Result<(), String> {
        if hr >= 0 {
            Ok(())
        } else {
            Err(format!("{step} failed (HRESULT 0x{:08X})", hr as u32))
        }
    }

    fn ensure_winrt_mta() -> Result<(), String> {
        let api = combase()?;
        let hr = unsafe { (api.ro_initialize)(RO_INIT_MULTITHREADED) };
        if hr == S_OK || hr == S_FALSE {
            Ok(())
        } else {
            Err(format!("RoInitialize failed (HRESULT 0x{:08X})", hr as u32))
        }
    }

    fn activation_factory(class_name: &str, iid: &Guid) -> Result<ComPtr, String> {
        let api = combase()?;
        let hclass = WinRtString::new(class_name)?;
        let mut out = ptr::null_mut();
        let hr = unsafe { (api.ro_get_activation_factory)(hclass.0, iid, &mut out) };
        check_hr(hr, class_name)?;
        ComPtr::new(out)
    }

    fn await_operation(op: ComPtr, step: &str) -> Result<*mut c_void, String> {
        let info = op.query(&IID_IASYNC_INFO)?;
        let deadline = Instant::now() + Duration::from_secs(90);
        let mut spins = 0u32;
        loop {
            let mut status = 0i32;
            let hr = unsafe { (info.vtbl::<IAsyncInfoVtbl>().status)(info.ptr, &mut status) };
            check_hr(hr, step)?;
            match status {
                0 => {
                    if Instant::now() >= deadline {
                        unsafe {
                            let _ = (info.vtbl::<IAsyncInfoVtbl>().cancel)(info.ptr);
                            let _ = (info.vtbl::<IAsyncInfoVtbl>().close)(info.ptr);
                        }
                        return Err(format!("{step} timed out"));
                    }
                    if spins < 20 {
                        spins += 1;
                        thread::yield_now();
                    } else {
                        thread::sleep(Duration::from_millis(1));
                    }
                }
                1 => {
                    let mut result = ptr::null_mut();
                    let hr = unsafe {
                        (op.vtbl::<IAsyncOperationVtbl>().get_results)(op.ptr, &mut result)
                    };
                    unsafe {
                        let _ = (info.vtbl::<IAsyncInfoVtbl>().close)(info.ptr);
                    }
                    check_hr(hr, step)?;
                    return Ok(result);
                }
                2 => {
                    unsafe {
                        let _ = (info.vtbl::<IAsyncInfoVtbl>().close)(info.ptr);
                    }
                    return Err(format!("{step} was canceled"));
                }
                _ => {
                    let mut code = 0i32;
                    unsafe {
                        let _ = (info.vtbl::<IAsyncInfoVtbl>().error_code)(info.ptr, &mut code);
                        let _ = (info.vtbl::<IAsyncInfoVtbl>().close)(info.ptr);
                    }
                    return Err(format!("{step} failed (HRESULT 0x{:08X})", code as u32));
                }
            }
        }
    }

    fn zh_hans_engine() -> Result<*mut c_void, String> {
        static ENGINE: std::sync::Mutex<Option<usize>> = std::sync::Mutex::new(None);
        let mut guard = ENGINE.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(addr) = *guard {
            return Ok(addr as *mut c_void);
        }
        ensure_winrt_mta()?;
        let lang_factory =
            activation_factory("Windows.Globalization.Language", &IID_ILANGUAGE_FACTORY)?;
        let tag = WinRtString::new("zh-Hans")?;
        let mut lang_raw = ptr::null_mut();
        let hr = unsafe {
            (lang_factory.vtbl::<ILanguageFactoryVtbl>().create_language)(
                lang_factory.ptr,
                tag.0,
                &mut lang_raw,
            )
        };
        check_hr(hr, "Language.CreateLanguage")?;
        let lang = ComPtr::new(lang_raw)?;

        let ocr_statics =
            activation_factory("Windows.Media.Ocr.OcrEngine", &IID_IOCR_ENGINE_STATICS)?;
        let mut engine_raw = ptr::null_mut();
        let hr = unsafe {
            (ocr_statics
                .vtbl::<IOcrEngineStaticsVtbl>()
                .try_create_from_language)(ocr_statics.ptr, lang.ptr, &mut engine_raw)
        };
        check_hr(hr, "OcrEngine.TryCreateFromLanguage")?;
        if engine_raw.is_null() {
            return Err(
                "Install the Windows Simplified Chinese OCR language feature to recognize report image labels."
                    .into(),
            );
        }
        *guard = Some(engine_raw as usize);
        Ok(engine_raw)
    }

    fn normalize_win32_path(raw: &str) -> Result<String, String> {
        let path = Path::new(raw);
        let resolved = std::fs::canonicalize(path)
            .map_err(|e| format!("无法访问图片文件 {raw}: {e}"))?;
        let text = resolved.to_string_lossy();
        let plain = if let Some(unc) = text.strip_prefix(r"\\?\UNC\") {
            format!(r"\\{unc}")
        } else {
            text.trim_start_matches(r"\\?\").to_owned()
        };
        Ok(plain.replace('/', "\\"))
    }

    fn has_cjk(text: &str) -> bool {
        text.chars().any(|c| ('\u{4e00}'..='\u{9fff}').contains(&c))
    }

    pub fn recognize(path: &str) -> Result<Vec<Value>, String> {
        let owned = path.to_owned();
        // Run WinRT OCR on a dedicated MTA worker thread so STA callers never
        // deadlock during async polling or violate COM apartment marshaling.
        use std::sync::mpsc;
        type Job = (String, mpsc::SyncSender<Result<Vec<Value>, String>>);
        static WORKER: OnceLock<mpsc::Sender<Job>> = OnceLock::new();
        let tx = WORKER.get_or_init(|| {
            let (tx, rx) = mpsc::channel::<Job>();
            let _ = thread::Builder::new()
                .name("winrt-ocr-mta".into())
                .spawn(move || {
                    let init = ensure_winrt_mta();
                    for (img_path, reply) in rx {
                        let out = match &init {
                            Ok(()) => recognize_on_mta(&img_path),
                            Err(err) => Err(err.clone()),
                        };
                        let _ = reply.send(out);
                    }
                });
            tx
        });
        let (reply_tx, reply_rx) = mpsc::sync_channel(1);
        tx.send((owned, reply_tx))
            .map_err(|_| "WinRT OCR 工作线程不可用".to_owned())?;
        reply_rx
            .recv()
            .map_err(|_| "WinRT OCR 工作线程意外中止".to_owned())?
    }

    fn recognize_on_mta(path: &str) -> Result<Vec<Value>, String> {
        let engine_ptr = zh_hans_engine()?;
        let normalized = normalize_win32_path(path)?;
        let hpath = WinRtString::new(&normalized)?;

        let sf_statics =
            activation_factory("Windows.Storage.StorageFile", &IID_ISTORAGE_FILE_STATICS)?;
        let mut op_raw = ptr::null_mut();
        let hr = unsafe {
            (sf_statics
                .vtbl::<IStorageFileStaticsVtbl>()
                .get_file_from_path_async)(sf_statics.ptr, hpath.0, &mut op_raw)
        };
        check_hr(hr, "StorageFile.GetFileFromPathAsync")?;
        let file = ComPtr::new(await_operation(
            ComPtr::new(op_raw)?,
            "StorageFile.GetFileFromPathAsync",
        )?)?;

        let mut open_op = ptr::null_mut();
        let hr = unsafe {
            (file.vtbl::<IStorageFileVtbl>().open_async)(file.ptr, 0 /* Read */, &mut open_op)
        };
        check_hr(hr, "StorageFile.OpenAsync")?;
        let stream = ComPtr::closable(await_operation(
            ComPtr::new(open_op)?,
            "StorageFile.OpenAsync",
        )?)?;

        let dec_statics = activation_factory(
            "Windows.Graphics.Imaging.BitmapDecoder",
            &IID_IBITMAP_DECODER_STATICS,
        )?;
        let mut dec_op = ptr::null_mut();
        let hr = unsafe {
            (dec_statics.vtbl::<IBitmapDecoderStaticsVtbl>().create_async)(
                dec_statics.ptr,
                stream.ptr,
                &mut dec_op,
            )
        };
        check_hr(hr, "BitmapDecoder.CreateAsync")?;
        let decoder = ComPtr::new(await_operation(
            ComPtr::new(dec_op)?,
            "BitmapDecoder.CreateAsync",
        )?)?;

        let frame = decoder.query(&IID_IBITMAP_FRAME_WITH_SOFTWARE_BITMAP)?;
        let mut bmp_op = ptr::null_mut();
        let hr = unsafe {
            (frame
                .vtbl::<IBitmapFrameWithSoftwareBitmapVtbl>()
                .get_software_bitmap_async)(frame.ptr, &mut bmp_op)
        };
        check_hr(hr, "BitmapDecoder.GetSoftwareBitmapAsync")?;
        let bitmap = ComPtr::closable(await_operation(
            ComPtr::new(bmp_op)?,
            "BitmapDecoder.GetSoftwareBitmapAsync",
        )?)?;

        let mut pixel_width = 0i32;
        let mut pixel_height = 0i32;
        let hr = unsafe {
            (bitmap.vtbl::<ISoftwareBitmapVtbl>().pixel_width)(bitmap.ptr, &mut pixel_width)
        };
        check_hr(hr, "SoftwareBitmap.PixelWidth")?;
        let hr = unsafe {
            (bitmap.vtbl::<ISoftwareBitmapVtbl>().pixel_height)(bitmap.ptr, &mut pixel_height)
        };
        check_hr(hr, "SoftwareBitmap.PixelHeight")?;
        if pixel_width <= 0 || pixel_height <= 0 {
            return Err("图片尺寸无效".into());
        }
        let pw = f64::from(pixel_width);
        let ph = f64::from(pixel_height);

        let mut rec_op = ptr::null_mut();
        let hr = unsafe {
            let vtbl = &*(*(engine_ptr as *const *const IOcrEngineVtbl));
            (vtbl.recognize_async)(engine_ptr, bitmap.ptr, &mut rec_op)
        };
        check_hr(hr, "OcrEngine.RecognizeAsync")?;
        let result = ComPtr::new(await_operation(
            ComPtr::new(rec_op)?,
            "OcrEngine.RecognizeAsync",
        )?)?;

        let mut lines_raw = ptr::null_mut();
        let hr = unsafe { (result.vtbl::<IOcrResultVtbl>().lines)(result.ptr, &mut lines_raw) };
        check_hr(hr, "OcrResult.Lines")?;
        let lines = ComPtr::new(lines_raw)?;

        let mut line_count = 0u32;
        let hr = unsafe { (lines.vtbl::<IVectorViewVtbl>().size)(lines.ptr, &mut line_count) };
        check_hr(hr, "Lines.Size")?;

        let mut labels = Vec::new();
        for i in 0..line_count {
            let mut line_raw = ptr::null_mut();
            let hr = unsafe {
                (lines.vtbl::<IVectorViewVtbl>().get_at)(lines.ptr, i, &mut line_raw)
            };
            check_hr(hr, "Lines.GetAt")?;
            let line = ComPtr::new(line_raw)?;

            let mut text_raw = ptr::null_mut();
            let hr = unsafe { (line.vtbl::<IOcrLineVtbl>().text)(line.ptr, &mut text_raw) };
            check_hr(hr, "OcrLine.Text")?;
            let text = WinRtString(text_raw).to_rust_string();
            if !has_cjk(&text) {
                continue;
            }

            let mut words_raw = ptr::null_mut();
            let hr = unsafe { (line.vtbl::<IOcrLineVtbl>().words)(line.ptr, &mut words_raw) };
            check_hr(hr, "OcrLine.Words")?;
            let words = ComPtr::new(words_raw)?;

            let mut word_count = 0u32;
            let hr =
                unsafe { (words.vtbl::<IVectorViewVtbl>().size)(words.ptr, &mut word_count) };
            check_hr(hr, "Words.Size")?;

            let mut left = f64::INFINITY;
            let mut top = f64::INFINITY;
            let mut right = 0.0_f64;
            let mut bottom = 0.0_f64;
            for j in 0..word_count {
                let mut word_raw = ptr::null_mut();
                let hr = unsafe {
                    (words.vtbl::<IVectorViewVtbl>().get_at)(words.ptr, j, &mut word_raw)
                };
                check_hr(hr, "Words.GetAt")?;
                let word = ComPtr::new(word_raw)?;

                let mut rect = Rect::default();
                let hr = unsafe {
                    (word.vtbl::<IOcrWordVtbl>().bounding_rect)(word.ptr, &mut rect)
                };
                check_hr(hr, "OcrWord.BoundingRect")?;
                let x = f64::from(rect.x);
                let y = f64::from(rect.y);
                let w = f64::from(rect.width);
                let h = f64::from(rect.height);
                left = left.min(x);
                top = top.min(y);
                right = right.max(x + w);
                bottom = bottom.max(y + h);
            }
            if !left.is_finite() || !top.is_finite() {
                continue;
            }
            labels.push(json!({
                "text": text,
                "box": {
                    "origin": { "x": left / pw, "y": 1.0 - bottom / ph },
                    "size": { "width": (right - left) / pw, "height": (bottom - top) / ph },
                }
            }));
        }
        Ok(labels)
    }
}

pub fn recognize_image_labels(p: &Value) -> Result<Value, Error> {
    let path = p["path"].as_str().ok_or("missing image path")?;
    #[cfg(windows)]
    {
        match imp::recognize(path) {
            Ok(labels) => Ok(json!({"labels": labels})),
            Err(message) => Ok(json!({"error": message})),
        }
    }
    #[cfg(not(windows))]
    {
        let _ = path;
        Ok(json!({"error": "Windows OCR is only supported on Windows"}))
    }
}
