//! Screenshots of one window that look the window up once instead of for every frame.
//!
//! MaaFramework's ScreenCaptureKit capture lists every window on the system before each
//! screenshot. That normally costs tens of milliseconds, but any program that leaves windows
//! behind slows every task down: with 4,200 windows left by macOS's own CursorUIViewService,
//! one screenshot took 1.2 s. Here the window is looked up once, among the windows on screen,
//! and its capture filter is kept until the window moves or changes size, or a capture fails.
//!
//! The capture settings are MaaFramework's, so that recognition sees the same image.

use std::sync::mpsc::{self, Receiver};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

use block2::RcBlock;
use objc2::rc::{autoreleasepool, Retained};
use objc2::AnyThread;
use objc2_core_graphics::kCGColorSpaceSRGB;
use objc2_core_media::CMSampleBuffer;
use objc2_core_video::{
    kCVPixelFormatType_32BGRA, kCVReturnSuccess, CVPixelBuffer, CVPixelBufferGetBaseAddress,
    CVPixelBufferGetBytesPerRow, CVPixelBufferGetHeight, CVPixelBufferGetPixelFormatType,
    CVPixelBufferGetWidth, CVPixelBufferLockBaseAddress, CVPixelBufferLockFlags,
    CVPixelBufferUnlockBaseAddress,
};
use objc2_foundation::NSError;
use objc2_screen_capture_kit::{
    SCContentFilter, SCScreenshotManager, SCShareableContent, SCStreamConfiguration,
};

/// Position and size of a window in global display points: x, y, width, height.
pub type Bounds = (f64, f64, f64, f64);

/// How long one screenshot may take, lookup included, before the caller has to do without.
const TIMEOUT: Duration = Duration::from_secs(3);

/// How long to leave screenshots to the caller after a failure.
const RETRY_PAUSE: Duration = Duration::from_secs(10);

/// A tightly packed BGRA image.
pub struct Frame {
    pub bgra: Vec<u8>,
    pub width: usize,
    pub height: usize,
}

struct WindowFilter(Retained<SCContentFilter>);

// SAFETY: the completion handler that creates the filter gives it away through a channel and
// keeps nothing; from then on it is only read, by one thread at a time (the mutex in
// `WindowCapture`), and retain and release are atomic.
unsafe impl Send for WindowFilter {}

/// Decides when to look the window up again and when to try at all.
struct Keeper<F> {
    /// The last lookup that worked, and where the window was then.
    kept: Option<(F, Bounds)>,
    retry_at: Option<Instant>,
}

impl<F> Keeper<F> {
    /// `shoot` with the kept lookup, or a new one from `find`. None after a failure, and for
    /// `RETRY_PAUSE` from then on.
    fn run<T>(
        &mut self,
        now: impl Fn() -> Instant,
        bounds: Bounds,
        find: impl FnOnce() -> Result<F, String>,
        shoot: impl FnOnce(&F) -> Result<T, String>,
    ) -> Option<T> {
        if self.retry_at.is_some_and(|at| now() < at) {
            return None;
        }
        let found = match self.kept.take() {
            Some((filter, at)) if at == bounds => Ok(filter),
            _ => find(),
        };
        match found.and_then(|filter| Ok((shoot(&filter)?, filter))) {
            Ok((image, filter)) => {
                self.kept = Some((filter, bounds));
                Some(image)
            }
            Err(e) => {
                self.retry_at = Some(now() + RETRY_PAUSE);
                log::warn!("[macos-capture] {e}; trying again in {RETRY_PAUSE:?}");
                None
            }
        }
    }
}

pub struct WindowCapture {
    window_id: u32,
    keeper: Mutex<Keeper<WindowFilter>>,
}

impl WindowCapture {
    pub fn new(window_id: u32) -> Self {
        let keeper = Mutex::new(Keeper {
            kept: None,
            retry_at: None,
        });
        Self { window_id, keeper }
    }

    /// Capture the window, one pixel per point. `bounds` is where the window is now.
    /// None when that failed now or a moment ago.
    pub fn capture(&self, bounds: Bounds) -> Option<Frame> {
        let deadline = Instant::now() + TIMEOUT;
        // MaaFramework's threads have no autorelease pool of their own.
        autoreleasepool(|_| {
            self.lock().run(
                Instant::now,
                bounds,
                || find_window(self.window_id, deadline),
                |filter| capture_filter(filter, bounds.2 as usize, bounds.3 as usize, deadline),
            )
        })
    }

    /// Let go of the window until the next screenshot.
    pub fn forget(&self) {
        self.lock().kept = None;
    }

    fn lock(&self) -> MutexGuard<'_, Keeper<WindowFilter>> {
        self.keeper.lock().unwrap_or_else(|e| e.into_inner())
    }
}

/// Wait for a completion handler's answer, at most until `deadline`.
fn wait<T>(rx: Receiver<Result<T, String>>, deadline: Instant, what: &str) -> Result<T, String> {
    rx.recv_timeout(deadline.saturating_duration_since(Instant::now()))
        .unwrap_or_else(|_| Err(format!("{what} timed out")))
}

fn describe(error: *mut NSError) -> String {
    match unsafe { error.as_ref() } {
        Some(e) => format!("{} ({})", e.localizedDescription(), e.code()),
        None => "no result".to_string(),
    }
}

fn find_window(window_id: u32, deadline: Instant) -> Result<WindowFilter, String> {
    let (tx, rx) = mpsc::channel();
    let done = RcBlock::new(
        move |content: *mut SCShareableContent, error: *mut NSError| {
            let found = match unsafe { content.as_ref() } {
                None => Err(format!("cannot list windows: {}", describe(error))),
                Some(content) => unsafe { content.windows() }
                    .iter()
                    .find(|w| unsafe { w.windowID() } == window_id)
                    .map(|w| unsafe {
                        WindowFilter(SCContentFilter::initWithDesktopIndependentWindow(
                            SCContentFilter::alloc(),
                            &w,
                        ))
                    })
                    .ok_or_else(|| format!("window {window_id} is not on screen")),
            };
            let _ = tx.send(found);
        },
    );
    unsafe {
        SCShareableContent::getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler(
            false, true, &done,
        );
    }
    wait(rx, deadline, "listing windows")
}

fn capture_filter(
    filter: &WindowFilter,
    width: usize,
    height: usize,
    deadline: Instant,
) -> Result<Frame, String> {
    let (tx, rx) = mpsc::channel();
    let done = RcBlock::new(move |sample: *mut CMSampleBuffer, error: *mut NSError| {
        let frame = match unsafe { sample.as_ref() } {
            Some(sample) if error.is_null() => unsafe { sample.image_buffer() }
                .and_then(|buffer| copy_pixels(&buffer))
                .ok_or_else(|| "screenshot has no pixels".to_string()),
            _ => Err(format!("screenshot failed: {}", describe(error))),
        };
        let _ = tx.send(frame);
    });
    unsafe {
        let config = SCStreamConfiguration::new();
        config.setWidth(width);
        config.setHeight(height);
        config.setPixelFormat(kCVPixelFormatType_32BGRA);
        config.setColorSpaceName(kCGColorSpaceSRGB);
        config.setShowsCursor(false);
        SCScreenshotManager::captureSampleBufferWithFilter_configuration_completionHandler(
            &filter.0,
            &config,
            Some(&done),
        );
    }
    wait(rx, deadline, "screenshot")
}

fn copy_pixels(buffer: &CVPixelBuffer) -> Option<Frame> {
    if CVPixelBufferGetPixelFormatType(buffer) != kCVPixelFormatType_32BGRA {
        return None;
    }
    let flags = CVPixelBufferLockFlags::ReadOnly;
    if unsafe { CVPixelBufferLockBaseAddress(buffer, flags) } != kCVReturnSuccess {
        return None;
    }
    let base = CVPixelBufferGetBaseAddress(buffer) as *const u8;
    let (width, height) = (
        CVPixelBufferGetWidth(buffer),
        CVPixelBufferGetHeight(buffer),
    );
    let stride = CVPixelBufferGetBytesPerRow(buffer);
    let row = width * 4;
    let frame = (!base.is_null() && width > 0 && height > 0 && stride >= row).then(|| {
        let mut bgra = Vec::with_capacity(row * height);
        for y in 0..height {
            // SAFETY: the buffer is locked and holds `height` rows of `stride` >= `row` bytes.
            bgra.extend_from_slice(unsafe {
                std::slice::from_raw_parts(base.add(y * stride), row)
            });
        }
        Frame {
            bgra,
            width,
            height,
        }
    });
    unsafe { CVPixelBufferUnlockBaseAddress(buffer, flags) };
    frame
}

#[cfg(test)]
mod tests {
    use super::*;
    use objc2_core_video::CVPixelBufferCreate;
    use std::cell::Cell;

    const HERE: Bounds = (0.0, 0.0, 1280.0, 752.0);

    /// A keeper whose lookups are numbered, and screenshots that take a second and report the
    /// lookup they used.
    struct Fake {
        keeper: Keeper<u32>,
        lookups: Cell<u32>,
        now: Cell<Instant>,
    }

    impl Fake {
        fn new() -> Self {
            let keeper = Keeper {
                kept: None,
                retry_at: None,
            };
            Self {
                keeper,
                lookups: Cell::new(0),
                now: Cell::new(Instant::now()),
            }
        }

        fn pass(&self, seconds: u64) {
            self.now.set(self.now.get() + Duration::from_secs(seconds));
        }

        fn shoot(&mut self, bounds: Bounds, works: bool) -> Option<u32> {
            let Self { keeper, lookups, now } = self;
            let find = || {
                lookups.set(lookups.get() + 1);
                Ok(lookups.get())
            };
            let shoot = |n: &u32| {
                now.set(now.get() + Duration::from_secs(1));
                works.then_some(*n).ok_or_else(|| "failed".to_string())
            };
            keeper.run(|| now.get(), bounds, find, shoot)
        }
    }

    #[test]
    fn window_is_looked_up_again_only_after_it_changed() {
        let mut fake = Fake::new();
        assert_eq!(fake.shoot(HERE, true), Some(1));
        assert_eq!(fake.shoot(HERE, true), Some(1));
        let moved = (50.0, 0.0, 1280.0, 752.0);
        assert_eq!(fake.shoot(moved, true), Some(2));
        let resized = (50.0, 0.0, 1920.0, 1112.0);
        assert_eq!(fake.shoot(resized, true), Some(3));
        // Back at a place it was before: the old lookup is gone.
        assert_eq!(fake.shoot(moved, true), Some(4));
        assert_eq!(fake.shoot(moved, true), Some(4));
    }

    #[test]
    fn failure_pauses_and_then_starts_with_a_new_lookup() {
        let mut fake = Fake::new();
        assert_eq!(fake.shoot(HERE, true), Some(1));
        assert_eq!(fake.shoot(HERE, false), None);
        // Counted from when it failed, not from when it began.
        fake.pass(RETRY_PAUSE.as_secs() - 1);
        assert_eq!(fake.shoot(HERE, true), None);
        assert_eq!(fake.lookups.get(), 1, "nothing is tried during the pause");
        fake.pass(1);
        assert_eq!(fake.shoot(HERE, true), Some(2));
        assert_eq!(fake.shoot(HERE, true), Some(2));
    }

    #[test]
    fn waiting_ends_at_the_deadline_and_a_late_answer_is_harmless() {
        let (tx, rx) = mpsc::channel::<Result<u32, String>>();
        let start = Instant::now();
        let answer = wait(rx, start + Duration::from_millis(30), "screenshot");
        assert_eq!(answer, Err("screenshot timed out".to_string()));
        assert!(start.elapsed() < Duration::from_secs(2));
        assert!(tx.send(Ok(1)).is_err());

        let (tx, rx) = mpsc::channel();
        tx.send(Ok(1)).unwrap();
        assert_eq!(wait(rx, start, "screenshot"), Ok(1), "already there");
    }

    #[test]
    fn padding_at_the_end_of_rows_is_dropped() {
        let (width, height) = (5, 3);
        let mut buffer = std::ptr::null_mut();
        let created = unsafe {
            CVPixelBufferCreate(
                None,
                width,
                height,
                kCVPixelFormatType_32BGRA,
                None,
                std::ptr::NonNull::from(&mut buffer),
            )
        };
        assert_eq!(created, kCVReturnSuccess);
        let buffer: &CVPixelBuffer = unsafe { &*buffer }; // never freed, test only
        let stride = CVPixelBufferGetBytesPerRow(buffer);
        assert!(stride > width * 4, "this size is padded");
        let flags = CVPixelBufferLockFlags(0);
        unsafe {
            assert_eq!(CVPixelBufferLockBaseAddress(buffer, flags), kCVReturnSuccess);
            let base = CVPixelBufferGetBaseAddress(buffer) as *mut u8;
            for i in 0..stride * height {
                // Row number in the image, 255 in the padding.
                let value = if i % stride < width * 4 {
                    i / stride
                } else {
                    255
                };
                *base.add(i) = value as u8;
            }
            CVPixelBufferUnlockBaseAddress(buffer, flags);
        }
        let frame = copy_pixels(buffer).unwrap();
        assert_eq!((frame.width, frame.height), (width, height));
        let expected: Vec<u8> = (0..height).flat_map(|y| vec![y as u8; width * 4]).collect();
        assert_eq!(frame.bgra, expected);
    }
}
