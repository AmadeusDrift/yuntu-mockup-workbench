pub mod artwork;
pub mod blend;
pub mod codec;
pub mod ffi;
pub mod fit;
pub mod render;
pub mod template;
pub mod transform;

use std::cell::Cell;

thread_local! {
    static SCENE_PARALLEL: Cell<bool> = const { Cell::new(true) };
}

/// Returns whether inner pixel loops may dispatch to Rayon on the current thread.
/// In `balanced` mode this is `false` so low-priority batch workers stay strictly
/// on their own `THREAD_PRIORITY_BELOW_NORMAL` threads without waking normal-priority
/// Rayon workers across all cores. In `turbo` mode it is `true`.
#[inline]
pub fn use_rayon() -> bool {
    SCENE_PARALLEL.with(|c| c.get())
}

/// RAII scope guard for `SCENE_PARALLEL` (restored automatically even on unwind).
pub struct ParallelGuard {
    prev: bool,
}

impl ParallelGuard {
    pub fn new(enabled: bool) -> Self {
        let prev = SCENE_PARALLEL.with(|c| c.replace(enabled));
        Self { prev }
    }
}

impl Drop for ParallelGuard {
    fn drop(&mut self) {
        SCENE_PARALLEL.with(|c| c.set(self.prev));
    }
}
