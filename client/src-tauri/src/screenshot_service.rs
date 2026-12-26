//! 后端统一截图服务（实例级所有权）
//!
//! 每个运行中的实例（`InstanceRuntime`）至多持有一个 `ScreenshotStream` 及其唯一的后台截图 worker。
//! 订阅、退订、stream 创建/移除和 worker 身份校验均受 `MaaState.instances` 锁保护：
//!
//! - 实例不存在或尚未绑定控制器时，订阅直接返回错误，不创建 stream/worker。
//! - 同一实例的多个订阅者共享单个 worker，按有效订阅者中的最短间隔（下限 100 ms）驱动 `post_screencap`。
//! - 每个 worker 持有独立的 `WorkerToken`，每次加锁后必须校验当前实例上的 stream 仍属于自己，
//!   防止同 ID 实例销毁并重建后旧 worker 误操作新实例。
//! - 实例销毁、控制器实际释放、所有订阅超时或最后一个订阅取消时，stream 被同步移除并中止 worker，
//!   绝不通过无条件退出分支自旋重启。
//! - 订阅更新通过 `Notify::notify_one` 唤醒休眠中的 worker；等待时长同时受下一次过期检查时间约束，
//!   避免超大 `interval_ms` 延迟 30 秒超时清理。

use std::collections::HashMap;
use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, MutexGuard, Weak};
use std::time::{Duration, Instant};

use tokio::sync::Notify;
use tokio::task::JoinHandle;

use crate::commands::types::{InstanceRuntime, MaaState};

/// 订阅者超时时长：超过此时间无任何活动的订阅者将被自动清理。
pub const SUBSCRIBER_TIMEOUT: Duration = Duration::from_secs(30);
/// 截图最小间隔，防止后端被过度请求。
pub const MIN_INTERVAL: Duration = Duration::from_millis(100);

static NEXT_WORKER_TOKEN: AtomicU64 = AtomicU64::new(1);

// ============================================================================
// 错误与身份类型
// ============================================================================

/// 截图订阅接口错误类型
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SubscribeError {
    /// 实例不存在
    InstanceNotFound,
    /// 实例存在，但当前未持有可用控制器（未连接或已释放）
    ControllerNotAvailable,
    /// 实例状态锁已损坏（poisoned）
    LockPoisoned,
    /// 当前上下文没有可用的 Tokio 运行时
    NoTokioRuntime,
}

impl fmt::Display for SubscribeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InstanceNotFound => f.write_str("Instance not found"),
            Self::ControllerNotAvailable => f.write_str("Controller not available"),
            Self::LockPoisoned => f.write_str("Instance state lock poisoned"),
            Self::NoTokioRuntime => f.write_str("Tokio runtime unavailable"),
        }
    }
}

impl std::error::Error for SubscribeError {}

/// 每个截图 worker 独享的全局唯一身份标识（独立于 `start_generation`）
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct WorkerToken(u64);

impl WorkerToken {
    pub(crate) fn next() -> Self {
        let id = NEXT_WORKER_TOKEN.fetch_add(1, Ordering::Relaxed);
        if id == 0 {
            Self(NEXT_WORKER_TOKEN.fetch_add(1, Ordering::Relaxed))
        } else {
            Self(id)
        }
    }
}

// ============================================================================
// 时钟与存储抽象（用于无 MaaFramework 依赖的确定性单元测试）
// ============================================================================

/// 可注入时钟，生产环境使用 `SystemClock`
pub trait Clock: Send + Sync + 'static {
    fn now(&self) -> Instant;
}

/// 生产环境单调时钟
#[derive(Debug, Clone, Copy, Default)]
pub struct SystemClock;

impl Clock for SystemClock {
    fn now(&self) -> Instant {
        Instant::now()
    }
}

/// 截图服务访问单个实例所需的最小接口
pub trait ScreenshotInstance {
    fn has_controller(&self) -> bool;
    fn is_task_running(&self) -> bool;
    fn trigger_screencap(&self);
    /// 准备可在释放 `instances` 锁后执行的截图触发器，避免持锁执行 FFI 调用。
    /// 返回 `None` 时回退到 `is_task_running` + `trigger_screencap`。
    fn prepare_screencap(&self) -> Option<Box<dyn FnOnce() + Send + 'static>> {
        None
    }
    fn screenshot_stream(&self) -> Option<&ScreenshotStream>;
    fn screenshot_stream_mut(&mut self) -> Option<&mut ScreenshotStream>;
    fn take_screenshot_stream(&mut self) -> Option<ScreenshotStream>;
    fn set_screenshot_stream(&mut self, stream: ScreenshotStream);
}

/// 截图服务访问实例表所需的最小接口
pub trait ScreenshotStore: Send + Sync + 'static {
    type Instance: ScreenshotInstance;

    fn lock_instances(
        &self,
    ) -> Result<MutexGuard<'_, HashMap<String, Self::Instance>>, SubscribeError>;
}

impl ScreenshotInstance for InstanceRuntime {
    fn has_controller(&self) -> bool {
        self.controller.is_some()
    }

    fn is_task_running(&self) -> bool {
        self.tasker.as_ref().is_some_and(|t| t.running())
    }

    fn trigger_screencap(&self) {
        if let Some(ctrl) = self.controller.as_ref() {
            let _ = ctrl.post_screencap();
        }
    }

    fn prepare_screencap(&self) -> Option<Box<dyn FnOnce() + Send + 'static>> {
        let ctrl = self.controller.as_ref()?.clone();
        let tasker = self.tasker.as_ref().cloned();
        Some(Box::new(move || {
            if !tasker.as_ref().is_some_and(|t| t.running()) {
                let _ = ctrl.post_screencap();
            }
        }))
    }

    fn screenshot_stream(&self) -> Option<&ScreenshotStream> {
        self.screenshot_stream.as_ref()
    }

    fn screenshot_stream_mut(&mut self) -> Option<&mut ScreenshotStream> {
        self.screenshot_stream.as_mut()
    }

    fn take_screenshot_stream(&mut self) -> Option<ScreenshotStream> {
        self.screenshot_stream.take()
    }

    fn set_screenshot_stream(&mut self, stream: ScreenshotStream) {
        self.screenshot_stream = Some(stream);
    }
}

impl ScreenshotStore for MaaState {
    type Instance = InstanceRuntime;

    fn lock_instances(
        &self,
    ) -> Result<MutexGuard<'_, HashMap<String, InstanceRuntime>>, SubscribeError> {
        self.instances
            .lock()
            .map_err(|_| SubscribeError::LockPoisoned)
    }
}

// ============================================================================
// 实例级截图流
// ============================================================================

struct Subscriber {
    interval: Duration,
    last_active: Instant,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct SchedulePlan {
    pub(crate) min_interval: Duration,
    pub(crate) next_expiry: Duration,
}

/// 归属于单个 `InstanceRuntime` 的截图订阅流与后台 worker 句柄。
///
/// 当该结构被移除或随实例析构时，会自动请求中止其 worker（`JoinHandle::abort`）。
pub struct ScreenshotStream {
    token: WorkerToken,
    subscribers: HashMap<String, Subscriber>,
    notify: Arc<Notify>,
    worker: Option<JoinHandle<()>>,
    abort_on_drop: bool,
}

impl Drop for ScreenshotStream {
    fn drop(&mut self) {
        if self.abort_on_drop {
            if let Some(worker) = self.worker.take() {
                worker.abort();
            }
        }
        self.notify.notify_waiters();
    }
}

impl ScreenshotStream {
    pub(crate) fn new(token: WorkerToken, notify: Arc<Notify>, worker: JoinHandle<()>) -> Self {
        Self {
            token,
            subscribers: HashMap::new(),
            notify,
            worker: Some(worker),
            abort_on_drop: true,
        }
    }

    pub(crate) fn token(&self) -> WorkerToken {
        self.token
    }

    pub(crate) fn notify_handle(&self) -> Arc<Notify> {
        Arc::clone(&self.notify)
    }

    pub(crate) fn is_worker_finished(&self) -> bool {
        self.worker.as_ref().is_none_or(|w| w.is_finished())
    }

    /// 新增或续订订阅者（更新间隔与活跃时间，最小间隔 100 ms）。
    pub(crate) fn renew(&mut self, subscriber_id: String, interval_ms: u64, now: Instant) {
        self.subscribers.insert(
            subscriber_id,
            Subscriber {
                interval: Duration::from_millis(interval_ms).max(MIN_INTERVAL),
                last_active: now,
            },
        );
    }

    /// 取消订阅，返回取消后订阅者列表是否已为空。
    pub(crate) fn unsubscribe(&mut self, subscriber_id: &str) -> bool {
        self.subscribers.remove(subscriber_id);
        self.subscribers.is_empty()
    }

    /// 刷新已存在订阅者的活跃时间。
    pub(crate) fn touch(&mut self, subscriber_id: &str, now: Instant) -> bool {
        if let Some(sub) = self.subscribers.get_mut(subscriber_id) {
            sub.last_active = now;
            true
        } else {
            false
        }
    }

    /// 清理已过期订阅者，并计算当前最短截图间隔与距离最近一次过期的时间。
    pub(crate) fn purge_and_schedule(&mut self, now: Instant) -> Option<SchedulePlan> {
        self.subscribers
            .retain(|_, sub| now.saturating_duration_since(sub.last_active) < SUBSCRIBER_TIMEOUT);
        if self.subscribers.is_empty() {
            return None;
        }

        let mut min_interval = Duration::MAX;
        let mut next_expiry = SUBSCRIBER_TIMEOUT;
        for sub in self.subscribers.values() {
            if sub.interval < min_interval {
                min_interval = sub.interval;
            }
            let remaining_ttl =
                SUBSCRIBER_TIMEOUT.saturating_sub(now.saturating_duration_since(sub.last_active));
            if remaining_ttl < next_expiry {
                next_expiry = remaining_ttl;
            }
        }

        Some(SchedulePlan {
            min_interval: min_interval.max(MIN_INTERVAL),
            next_expiry,
        })
    }

    /// 仅当 worker 自身在锁内主动移除自己并准备退出时调用，避免对自身触发 abort。
    fn detach_for_self_exit(mut self) {
        self.abort_on_drop = false;
    }

    /// 将尚未过期的订阅者迁移到新 stream（用于异常退出 worker 的受控替换恢复）。
    fn drain_valid_subscribers(&mut self, now: Instant) -> HashMap<String, Subscriber> {
        self.subscribers
            .retain(|_, sub| now.saturating_duration_since(sub.last_active) < SUBSCRIBER_TIMEOUT);
        std::mem::take(&mut self.subscribers)
    }

    #[cfg(test)]
    pub(crate) fn subscriber_count(&self) -> usize {
        self.subscribers.len()
    }

    #[cfg(test)]
    pub(crate) fn worker_abort_handle(&self) -> Option<tokio::task::AbortHandle> {
        self.worker.as_ref().map(|w| w.abort_handle())
    }
}

// ============================================================================
// 公开接口（生产入口）
// ============================================================================

/// 注册或续订实例的截图订阅。
///
/// 前置条件：
/// - 实例必须已创建，否则返回 `SubscribeError::InstanceNotFound`。
/// - 实例当前必须持有控制器（`controller.is_some()`），否则返回 `SubscribeError::ControllerNotAvailable`。
/// - 控制器释放/断连后旧订阅会被清除，不会在重连后自动恢复；调用方应在重连后重新订阅。
pub fn screenshot_subscribe(
    state: Arc<MaaState>,
    instance_id: String,
    subscriber_id: String,
    interval_ms: u64,
) -> Result<(), SubscribeError> {
    let handle = tokio::runtime::Handle::try_current().map_err(|_| SubscribeError::NoTokioRuntime)?;
    subscribe_with_clock(
        state,
        instance_id,
        subscriber_id,
        interval_ms,
        handle,
        Arc::new(SystemClock),
    )
}

/// 取消实例的截图订阅（幂等；实例或订阅者不存在时不报错）。
/// 若取消的是最后一个订阅者，将同步移除该实例的截图 stream 并中止 worker。
pub fn screenshot_unsubscribe(
    state: &MaaState,
    instance_id: &str,
    subscriber_id: &str,
) -> Result<(), SubscribeError> {
    unsubscribe_in_store(state, instance_id, subscriber_id)
}

/// 刷新订阅者的活跃时间戳，防止被 30s 超时清理。
#[allow(dead_code)]
pub fn screenshot_touch(
    state: &MaaState,
    instance_id: &str,
    subscriber_id: &str,
) -> Result<(), SubscribeError> {
    touch_with_clock(state, instance_id, subscriber_id, &SystemClock)
}

// ============================================================================
// 泛型核心实现（生产与测试共用）
// ============================================================================

pub(crate) fn subscribe_with_clock<S, C>(
    state: Arc<S>,
    instance_id: String,
    subscriber_id: String,
    interval_ms: u64,
    handle: tokio::runtime::Handle,
    clock: Arc<C>,
) -> Result<(), SubscribeError>
where
    S: ScreenshotStore,
    C: Clock,
{
    let now = clock.now();
    let mut instances = state.lock_instances()?;
    let instance = instances
        .get_mut(&instance_id)
        .ok_or(SubscribeError::InstanceNotFound)?;

    if !instance.has_controller() {
        return Err(SubscribeError::ControllerNotAvailable);
    }

    if let Some(stream) = instance.screenshot_stream_mut() {
        if !stream.is_worker_finished() {
            stream.renew(subscriber_id, interval_ms, now);
            // notify_one() 在无等待者时会保存一个 permit，避免与即将进入等待的 worker 丢唤醒
            stream.notify_handle().notify_one();
            return Ok(());
        }

        // 若既有 worker 意外退出（例如 panic），在显式新订阅到达时受控替换，不自旋重启
        log::warn!(
            "[screenshot] worker {:?} for instance {} ended unexpectedly; replacing stream on subscribe",
            stream.token(),
            instance_id
        );
        let mut stale_stream = instance.take_screenshot_stream();
        let preserved = stale_stream
            .as_mut()
            .map(|s| s.drain_valid_subscribers(now))
            .unwrap_or_default();
        drop(stale_stream);

        let token = WorkerToken::next();
        let notify = Arc::new(Notify::new());
        let worker = handle.spawn(capture_loop_with_clock(
            Arc::downgrade(&state),
            instance_id,
            token,
            clock,
        ));
        let mut new_stream = ScreenshotStream::new(token, notify, worker);
        new_stream.subscribers = preserved;
        new_stream.renew(subscriber_id, interval_ms, now);
        instance.set_screenshot_stream(new_stream);
        return Ok(());
    }

    let token = WorkerToken::next();
    let notify = Arc::new(Notify::new());
    let worker = handle.spawn(capture_loop_with_clock(
        Arc::downgrade(&state),
        instance_id,
        token,
        clock,
    ));
    let mut stream = ScreenshotStream::new(token, notify, worker);
    stream.renew(subscriber_id, interval_ms, now);
    instance.set_screenshot_stream(stream);
    Ok(())
}

pub(crate) fn unsubscribe_in_store<S>(
    state: &S,
    instance_id: &str,
    subscriber_id: &str,
) -> Result<(), SubscribeError>
where
    S: ScreenshotStore,
{
    let mut instances = state.lock_instances()?;
    if let Some(instance) = instances.get_mut(instance_id) {
        let should_remove = instance
            .screenshot_stream_mut()
            .is_some_and(|stream| stream.unsubscribe(subscriber_id));
        if should_remove {
            // 同步移除并在 Drop 中请求中止 worker，不在锁内等待 worker 结束
            drop(instance.take_screenshot_stream());
        }
    }
    Ok(())
}

pub(crate) fn touch_with_clock<S, C>(
    state: &S,
    instance_id: &str,
    subscriber_id: &str,
    clock: &C,
) -> Result<(), SubscribeError>
where
    S: ScreenshotStore,
    C: Clock,
{
    let now = clock.now();
    let mut instances = state.lock_instances()?;
    if let Some(instance) = instances.get_mut(instance_id) {
        if let Some(stream) = instance.screenshot_stream_mut() {
            let _ = stream.touch(subscriber_id, now);
        }
    }
    Ok(())
}

// ============================================================================
// 截图循环（每实例至多一个有效 worker）
// ============================================================================

pub(crate) enum TickOutcome {
    Sleep {
        delay: Duration,
        notify: Arc<Notify>,
    },
    Exit,
}

enum TickStep {
    Sleep {
        delay: Duration,
        notify: Arc<Notify>,
        trigger: Option<Box<dyn FnOnce() + Send + 'static>>,
    },
    Exit,
}

fn tick_once_step<S, C>(
    state: &Weak<S>,
    instance_id: &str,
    token: WorkerToken,
    clock: &C,
    last_capture: &mut Option<Instant>,
) -> TickStep
where
    S: ScreenshotStore,
    C: Clock,
{
    let Some(state) = state.upgrade() else {
        return TickStep::Exit;
    };

    let mut instances = match state.lock_instances() {
        Ok(guard) => guard,
        Err(_) => {
            log::warn!(
                "[screenshot] instances lock poisoned for {}, stopping worker {:?}",
                instance_id,
                token
            );
            return TickStep::Exit;
        }
    };

    let Some(instance) = instances.get_mut(instance_id) else {
        log::debug!(
            "[screenshot] instance {} not found, stopping worker {:?}",
            instance_id,
            token
        );
        return TickStep::Exit;
    };

    let Some(current_token) = instance.screenshot_stream().map(ScreenshotStream::token) else {
        return TickStep::Exit;
    };

    // 身份校验：同 ID 重建或 stream 替换后，旧 worker 不得截图也不得移除新 stream
    if current_token != token {
        return TickStep::Exit;
    }

    if !instance.has_controller() {
        log::debug!(
            "[screenshot] controller unavailable for {}, clearing stream and stopping worker {:?}",
            instance_id,
            token
        );
        if let Some(old_stream) = instance.take_screenshot_stream() {
            old_stream.detach_for_self_exit();
        }
        return TickStep::Exit;
    }

    let now = clock.now();
    let schedule = {
        let Some(stream) = instance.screenshot_stream_mut() else {
            return TickStep::Exit;
        };
        stream
            .purge_and_schedule(now)
            .map(|plan| (plan, stream.notify_handle()))
    };
    let Some((plan, notify)) = schedule else {
        log::debug!(
            "[screenshot] all subscribers expired for {}, clearing stream and stopping worker {:?}",
            instance_id,
            token
        );
        if let Some(old_stream) = instance.take_screenshot_stream() {
            old_stream.detach_for_self_exit();
        }
        return TickStep::Exit;
    };

    if let Some(prev) = *last_capture {
        let elapsed = now.saturating_duration_since(prev);
        if let Some(remaining) = plan.min_interval.checked_sub(elapsed) {
            if !remaining.is_zero() {
                return TickStep::Sleep {
                    delay: remaining.min(plan.next_expiry),
                    notify,
                    trigger: None,
                };
            }
        }
    }

    // 优先提取锁外触发器（克隆 Controller/Tasker 句柄后立即释锁），避免持锁执行 FFI
    let trigger = if let Some(prepared) = instance.prepare_screencap() {
        Some(prepared)
    } else {
        // 任务运行中由任务管线更新缓存，跳过主动 post_screencap
        if !instance.is_task_running() {
            instance.trigger_screencap();
        }
        None
    };
    *last_capture = Some(now);
    drop(instances);

    TickStep::Sleep {
        delay: plan.min_interval.min(plan.next_expiry),
        notify,
        trigger,
    }
}

/// 执行单步截图循环决策：
/// - 在 `instances` 锁内完成身份核验、过期清理、句柄提取与下次等待时长计算；
/// - 绝不在持锁期间 `.await` 或执行生产环境 FFI `post_screencap`；
/// - 任何失效场景（状态释放、锁损坏、实例不存在、token 不匹配、无控制器、无有效订阅）均返回 `Exit`，不重启。
pub(crate) fn tick_once<S, C>(
    state: &Weak<S>,
    instance_id: &str,
    token: WorkerToken,
    clock: &C,
    last_capture: &mut Option<Instant>,
) -> TickOutcome
where
    S: ScreenshotStore,
    C: Clock,
{
    match tick_once_step(state, instance_id, token, clock, last_capture) {
        TickStep::Sleep {
            delay,
            notify,
            trigger,
        } => {
            if let Some(trigger) = trigger {
                trigger();
            }
            TickOutcome::Sleep { delay, notify }
        }
        TickStep::Exit => TickOutcome::Exit,
    }
}

fn capture_loop_with_clock<S, C>(
    state: Weak<S>,
    instance_id: String,
    token: WorkerToken,
    clock: Arc<C>,
) -> impl std::future::Future<Output = ()> + Send + 'static
where
    S: ScreenshotStore,
    C: Clock,
{
    async move {
        log::debug!(
            "[screenshot] capture_loop started: {} ({:?})",
            instance_id,
            token
        );
        let mut last_capture: Option<Instant> = None;

        loop {
            match tick_once_step(
                &state,
                &instance_id,
                token,
                clock.as_ref(),
                &mut last_capture,
            ) {
                TickStep::Sleep {
                    delay,
                    notify,
                    trigger,
                } => {
                    if let Some(trigger) = trigger {
                        let _ = tokio::task::spawn_blocking(move || trigger()).await;
                    }
                    // 等待下一帧或被新订阅唤醒（使用 timeout 避免依赖 tokio macros 特性）
                    let _ = tokio::time::timeout(delay, notify.notified()).await;
                }
                TickStep::Exit => break,
            }
        }

        log::debug!(
            "[screenshot] capture_loop ended: {} ({:?})",
            instance_id,
            token
        );
    }
}

// ============================================================================
// 单元测试
// ============================================================================

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;
    use std::sync::Mutex;

    struct ManualClock {
        now: Mutex<Instant>,
    }

    impl ManualClock {
        fn new() -> Arc<Self> {
            Arc::new(Self {
                now: Mutex::new(Instant::now()),
            })
        }

        fn advance(&self, delta: Duration) {
            let mut guard = self.now.lock().unwrap();
            *guard += delta;
        }
    }

    impl Clock for ManualClock {
        fn now(&self) -> Instant {
            *self.now.lock().unwrap()
        }
    }

    struct MockInstance {
        has_controller: bool,
        controller_gen: u64,
        is_running: bool,
        captures: Arc<AtomicUsize>,
        captured_gens: Arc<Mutex<Vec<u64>>>,
        on_capture: Option<Arc<dyn Fn() + Send + Sync>>,
        screenshot_stream: Option<ScreenshotStream>,
    }

    impl Drop for MockInstance {
        fn drop(&mut self) {
            // 与 InstanceRuntime::drop 保持一致：先使截图流失效，再释放控制器
            drop(self.screenshot_stream.take());
            self.has_controller = false;
        }
    }

    impl MockInstance {
        fn new(has_controller: bool) -> (Self, Arc<AtomicUsize>) {
            let captures = Arc::new(AtomicUsize::new(0));
            let inst = Self {
                has_controller,
                controller_gen: 1,
                is_running: false,
                captures: Arc::clone(&captures),
                captured_gens: Arc::new(Mutex::new(Vec::new())),
                on_capture: None,
                screenshot_stream: None,
            };
            (inst, captures)
        }
    }

    impl ScreenshotInstance for MockInstance {
        fn has_controller(&self) -> bool {
            self.has_controller
        }

        fn is_task_running(&self) -> bool {
            self.is_running
        }

        fn trigger_screencap(&self) {
            self.captures.fetch_add(1, Ordering::SeqCst);
            self.captured_gens.lock().unwrap().push(self.controller_gen);
            if let Some(cb) = &self.on_capture {
                cb();
            }
        }

        fn screenshot_stream(&self) -> Option<&ScreenshotStream> {
            self.screenshot_stream.as_ref()
        }

        fn screenshot_stream_mut(&mut self) -> Option<&mut ScreenshotStream> {
            self.screenshot_stream.as_mut()
        }

        fn take_screenshot_stream(&mut self) -> Option<ScreenshotStream> {
            self.screenshot_stream.take()
        }

        fn set_screenshot_stream(&mut self, stream: ScreenshotStream) {
            self.screenshot_stream = Some(stream);
        }
    }

    #[derive(Default)]
    struct MockStore {
        instances: Mutex<HashMap<String, MockInstance>>,
    }

    impl ScreenshotStore for MockStore {
        type Instance = MockInstance;

        fn lock_instances(
            &self,
        ) -> Result<MutexGuard<'_, HashMap<String, MockInstance>>, SubscribeError> {
            self.instances
                .lock()
                .map_err(|_| SubscribeError::LockPoisoned)
        }
    }

    async fn wait_until_finished(abort_handle: &tokio::task::AbortHandle) {
        let deadline = Instant::now() + Duration::from_secs(2);
        while !abort_handle.is_finished() {
            assert!(
                Instant::now() < deadline,
                "worker task did not finish within 2s"
            );
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    }

    fn build_rt() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_time()
            .build()
            .unwrap()
    }

    #[test]
    fn subscribe_missing_instance_returns_error_and_creates_no_stream() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let clock = ManualClock::new();

            let err = subscribe_with_clock(
                Arc::clone(&store),
                "missing".into(),
                "sub-1".into(),
                200,
                tokio::runtime::Handle::current(),
                clock,
            )
            .unwrap_err();

            assert_eq!(err, SubscribeError::InstanceNotFound);
            assert!(store.instances.lock().unwrap().is_empty());
        });
    }

    #[test]
    fn subscribe_without_controller_returns_error_and_spawns_nothing() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (inst, captures) = MockInstance::new(false);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);
            let clock = ManualClock::new();

            let err = subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-1".into(),
                100,
                tokio::runtime::Handle::current(),
                clock,
            )
            .unwrap_err();

            assert_eq!(err, SubscribeError::ControllerNotAvailable);
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());
            assert_eq!(captures.load(Ordering::SeqCst), 0);
        });
    }

    #[test]
    fn multiple_subscribers_share_one_worker_and_use_min_interval_clamped_to_100ms() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (inst, _captures) = MockInstance::new(true);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);
            let clock = ManualClock::new();

            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "slow".into(),
                5000,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let token1 = store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .as_ref()
                .unwrap()
                .token();

            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "fast".into(),
                20, // 应钳制到 100ms
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let mut guard = store.instances.lock().unwrap();
            let stream = guard.get_mut("inst-1").unwrap().screenshot_stream.as_mut().unwrap();
            assert_eq!(stream.token(), token1);
            assert_eq!(stream.subscriber_count(), 2);
            let plan = stream.purge_and_schedule(clock.now()).unwrap();
            assert_eq!(plan.min_interval, MIN_INTERVAL);
        });
    }

    #[test]
    fn same_subscriber_renewal_updates_interval_and_ttl_without_new_worker() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (inst, _captures) = MockInstance::new(true);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);
            let clock = ManualClock::new();

            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-1".into(),
                2000,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();
            let token1 = store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .as_ref()
                .unwrap()
                .token();

            clock.advance(Duration::from_secs(20));
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-1".into(),
                300,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            // 再前进 20 秒（总计 40 秒），因为已续订所以仍有效
            clock.advance(Duration::from_secs(20));
            let mut guard = store.instances.lock().unwrap();
            let stream = guard.get_mut("inst-1").unwrap().screenshot_stream.as_mut().unwrap();
            assert_eq!(stream.token(), token1);
            assert_eq!(stream.subscriber_count(), 1);
            let plan = stream.purge_and_schedule(clock.now()).unwrap();
            assert_eq!(plan.min_interval, Duration::from_millis(300));
            assert_eq!(plan.next_expiry, Duration::from_secs(10));
        });
    }

    #[test]
    fn unsubscribe_partial_keeps_remaining_and_last_stops_worker_idempotently() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (inst, _captures) = MockInstance::new(true);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);
            let clock = ManualClock::new();

            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-1".into(),
                1000,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-2".into(),
                500,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let abort_handle = store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .as_ref()
                .unwrap()
                .worker_abort_handle()
                .unwrap();

            // 取消其中一个订阅者，另一个仍有效
            unsubscribe_in_store(store.as_ref(), "inst-1", "sub-2").unwrap();
            assert_eq!(
                store.instances.lock().unwrap()["inst-1"]
                    .screenshot_stream
                    .as_ref()
                    .unwrap()
                    .subscriber_count(),
                1
            );
            assert!(!abort_handle.is_finished());

            // 取消最后一个订阅者：移除 stream 并中止 worker
            unsubscribe_in_store(store.as_ref(), "inst-1", "sub-1").unwrap();
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());

            // 幂等退订与不存在退订不报错
            unsubscribe_in_store(store.as_ref(), "inst-1", "sub-1").unwrap();
            unsubscribe_in_store(store.as_ref(), "missing", "sub-1").unwrap();

            // 等待 worker 任务响应 abort 退出，确认不自重启
            wait_until_finished(&abort_handle).await;
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());
        });
    }

    #[test]
    fn expired_subscribers_clear_stream_and_huge_interval_does_not_delay_expiry() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, captures) = MockInstance::new(true);
            let clock = ManualClock::new();

            let token = WorkerToken::next();
            let notify = Arc::new(Notify::new());
            let worker = tokio::spawn(std::future::pending::<()>());
            let mut stream = ScreenshotStream::new(token, notify, worker);
            // 客户端传入超大间隔
            stream.renew("sub-huge".into(), u64::MAX, clock.now());
            inst.screenshot_stream = Some(stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            let weak = Arc::downgrade(&store);
            let mut last_capture = None;

            // 首次 tick 触发截图，但返回等待时长不得超过 30 秒超时检查时间
            match tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture) {
                TickOutcome::Sleep { delay, .. } => {
                    assert_eq!(delay, SUBSCRIBER_TIMEOUT);
                }
                TickOutcome::Exit => panic!("expected sleep"),
            }
            assert_eq!(captures.load(Ordering::SeqCst), 1);

            // 推进 15 秒：仍未到下次截图时间，也不应再次截图，且下次等待不超过剩余 15 秒 TTL
            clock.advance(Duration::from_secs(15));
            match tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture) {
                TickOutcome::Sleep { delay, .. } => {
                    assert_eq!(delay, Duration::from_secs(15));
                }
                TickOutcome::Exit => panic!("expected sleep"),
            }
            assert_eq!(captures.load(Ordering::SeqCst), 1);

            // 再推进 15 秒达到 30 秒超时：清理 stream 并退出，无自旋
            clock.advance(Duration::from_secs(15));
            assert!(matches!(
                tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture),
                TickOutcome::Exit
            ));
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());
            assert_eq!(captures.load(Ordering::SeqCst), 1);
        });
    }

    #[test]
    fn faster_subscriber_wakes_sleeping_worker_without_lost_wakeup() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, captures) = MockInstance::new(true);
            let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<usize>();
            let captures_for_cb = Arc::clone(&captures);
            inst.on_capture = Some(Arc::new(move || {
                let _ = tx.send(captures_for_cb.load(Ordering::SeqCst));
            }));
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            let clock = Arc::new(SystemClock);
            // 1. 先注册一个很长间隔（20 秒）的订阅者
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "slow".into(),
                20_000,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            // 等待首次截图完成，worker 进入 20 秒休眠
            let first = tokio::time::timeout(Duration::from_secs(2), rx.recv())
                .await
                .expect("first capture timed out")
                .unwrap();
            assert_eq!(first, 1);

            // 2. 在休眠期间加入 100ms 订阅者，应立即唤醒并按新间隔截图，远早于 20 秒
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "fast".into(),
                100,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let second = tokio::time::timeout(Duration::from_secs(1), rx.recv())
                .await
                .expect("worker was not woken by faster subscriber")
                .unwrap();
            assert_eq!(second, 2);

            unsubscribe_in_store(store.as_ref(), "inst-1", "slow").unwrap();
            unsubscribe_in_store(store.as_ref(), "inst-1", "fast").unwrap();
        });
    }

    #[test]
    fn notify_one_preserves_permit_when_subscribe_happens_before_notified_await() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, _captures) = MockInstance::new(true);
            let clock = ManualClock::new();

            let token = WorkerToken::next();
            let notify = Arc::new(Notify::new());
            let worker = tokio::spawn(std::future::pending::<()>());
            let mut stream = ScreenshotStream::new(token, Arc::clone(&notify), worker);
            stream.renew("slow".into(), 10_000, clock.now());
            inst.screenshot_stream = Some(stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            // 1. worker 完成 tick_once 拿到 (delay=10s, notify)，尚未进入 timeout/notified().await
            let weak = Arc::downgrade(&store);
            let mut last_capture = None;
            let (delay, sleep_notify) =
                match tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture) {
                    TickOutcome::Sleep { delay, notify } => (delay, notify),
                    TickOutcome::Exit => panic!("expected sleep"),
                };
            assert_eq!(delay, Duration::from_secs(10));

            // 2. 在 worker 即将休眠的瞬间到达新订阅
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "fast".into(),
                100,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            // 3. worker 随后进入等待，应立即消费已保存 permit 唤醒（不丢唤醒）
            let woken = tokio::time::timeout(Duration::from_millis(50), sleep_notify.notified()).await;
            assert!(woken.is_ok(), "wakeup was lost before worker entered await");
        });
    }

    #[test]
    fn destroy_and_recreate_same_id_prevents_stale_worker_from_capturing_or_clearing_new_stream() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let clock = ManualClock::new();

            // 实例第一代
            let (mut old_inst, old_captures) = MockInstance::new(true);
            let old_token = WorkerToken::next();
            let old_worker = tokio::spawn(std::future::pending::<()>());
            let old_abort = old_worker.abort_handle();
            let mut old_stream = ScreenshotStream::new(old_token, Arc::new(Notify::new()), old_worker);
            old_stream.renew("sub-old".into(), 100, clock.now());
            old_inst.screenshot_stream = Some(old_stream);
            store.instances.lock().unwrap().insert("same-id".into(), old_inst);

            // 销毁旧实例：触发 Drop 中止旧 worker
            let removed = store.instances.lock().unwrap().remove("same-id");
            drop(removed);
            wait_until_finished(&old_abort).await;

            // 同 ID 重建新实例并建立新 stream
            let (mut new_inst, new_captures) = MockInstance::new(true);
            let new_token = WorkerToken::next();
            let new_worker = tokio::spawn(std::future::pending::<()>());
            let mut new_stream = ScreenshotStream::new(new_token, Arc::new(Notify::new()), new_worker);
            new_stream.renew("sub-new".into(), 200, clock.now());
            new_inst.screenshot_stream = Some(new_stream);
            store.instances.lock().unwrap().insert("same-id".into(), new_inst);

            // 模拟旧 worker 迟到执行 tick_once：必须直接退出，不能触发新实例截图，也不能删除新 stream
            let weak = Arc::downgrade(&store);
            let mut old_last = None;
            assert!(matches!(
                tick_once(&weak, "same-id", old_token, clock.as_ref(), &mut old_last),
                TickOutcome::Exit
            ));

            assert_eq!(old_captures.load(Ordering::SeqCst), 0);
            assert_eq!(new_captures.load(Ordering::SeqCst), 0);
            let guard = store.instances.lock().unwrap();
            let current_stream = guard["same-id"].screenshot_stream.as_ref().unwrap();
            assert_eq!(current_stream.token(), new_token);
            assert_eq!(current_stream.subscriber_count(), 1);
        });
    }

    #[test]
    fn concurrent_old_worker_exit_and_new_subscribe_keeps_new_subscription_with_single_worker() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let clock = ManualClock::new();

            // 场景 A：旧 worker 先于新订阅拿到锁并因超时清理退出，随后新订阅创建新 worker
            let (mut inst, _captures) = MockInstance::new(true);
            let token1 = WorkerToken::next();
            let worker1 = tokio::spawn(std::future::pending::<()>());
            let mut stream1 = ScreenshotStream::new(token1, Arc::new(Notify::new()), worker1);
            stream1.renew("expired-sub".into(), 100, clock.now());
            inst.screenshot_stream = Some(stream1);
            store.instances.lock().unwrap().insert("inst-a".into(), inst);

            clock.advance(SUBSCRIBER_TIMEOUT);
            let weak = Arc::downgrade(&store);
            let mut last1 = None;
            assert!(matches!(
                tick_once(&weak, "inst-a", token1, clock.as_ref(), &mut last1),
                TickOutcome::Exit
            ));
            assert!(store.instances.lock().unwrap()["inst-a"]
                .screenshot_stream
                .is_none());

            // 紧随其后的新订阅不会被丢失，且生成新 token
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-a".into(),
                "fresh-sub".into(),
                200,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();
            let token2 = store.instances.lock().unwrap()["inst-a"]
                .screenshot_stream
                .as_ref()
                .unwrap()
                .token();
            assert_ne!(token1, token2);

            // 旧 worker 即使再次尝试 tick 也无法干扰新 worker
            assert!(matches!(
                tick_once(&weak, "inst-a", token1, clock.as_ref(), &mut last1),
                TickOutcome::Exit
            ));
            assert_eq!(
                store.instances.lock().unwrap()["inst-a"]
                    .screenshot_stream
                    .as_ref()
                    .unwrap()
                    .token(),
                token2
            );

            // 场景 B：新订阅先于旧 worker 拿到锁，旧 worker 复用并看到新订阅，不产生双 worker
            let (mut inst_b, captures_b) = MockInstance::new(true);
            let token_b = WorkerToken::next();
            let worker_b = tokio::spawn(std::future::pending::<()>());
            let mut stream_b = ScreenshotStream::new(token_b, Arc::new(Notify::new()), worker_b);
            stream_b.renew("expired-b".into(), 100, clock.now());
            inst_b.screenshot_stream = Some(stream_b);
            store.instances.lock().unwrap().insert("inst-b".into(), inst_b);

            clock.advance(SUBSCRIBER_TIMEOUT);
            subscribe_with_clock(
                Arc::clone(&store),
                "inst-b".into(),
                "fresh-b".into(),
                150,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let mut last_b = None;
            match tick_once(&weak, "inst-b", token_b, clock.as_ref(), &mut last_b) {
                TickOutcome::Sleep { delay, .. } => assert_eq!(delay, Duration::from_millis(150)),
                TickOutcome::Exit => panic!("existing worker should keep serving fresh subscriber"),
            }
            assert_eq!(captures_b.load(Ordering::SeqCst), 1);
            assert_eq!(
                store.instances.lock().unwrap()["inst-b"]
                    .screenshot_stream
                    .as_ref()
                    .unwrap()
                    .token(),
                token_b
            );
            assert_eq!(
                store.instances.lock().unwrap()["inst-b"]
                    .screenshot_stream
                    .as_ref()
                    .unwrap()
                    .subscriber_count(),
                1
            );

            unsubscribe_in_store(store.as_ref(), "inst-a", "fresh-sub").unwrap();
            unsubscribe_in_store(store.as_ref(), "inst-b", "fresh-b").unwrap();
        });
    }

    #[test]
    fn barrier_synchronized_race_between_expiring_worker_and_new_subscribe() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let clock = ManualClock::new();
            let (mut inst, captures) = MockInstance::new(true);
            let (cap_tx, mut cap_rx) = tokio::sync::mpsc::unbounded_channel::<usize>();
            let captures_for_cb = Arc::clone(&captures);
            inst.on_capture = Some(Arc::new(move || {
                let _ = cap_tx.send(captures_for_cb.load(Ordering::SeqCst));
            }));
            store.instances.lock().unwrap().insert("race-id".into(), inst);

            // 启动真实 capture_loop_with_clock worker
            subscribe_with_clock(
                Arc::clone(&store),
                "race-id".into(),
                "sub-1".into(),
                100,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let first = tokio::time::timeout(Duration::from_secs(2), cap_rx.recv())
                .await
                .expect("initial capture timed out")
                .unwrap();
            assert_eq!(first, 1);

            // 推进时钟至过期，利用 Barrier 同时触发旧 worker 唤醒退出与并发新订阅
            let notify = store.instances.lock().unwrap()["race-id"]
                .screenshot_stream
                .as_ref()
                .unwrap()
                .notify_handle();
            clock.advance(SUBSCRIBER_TIMEOUT);

            let barrier = Arc::new(tokio::sync::Barrier::new(2));
            let b_wake = Arc::clone(&barrier);
            let wake_task = tokio::spawn(async move {
                b_wake.wait().await;
                notify.notify_one();
            });

            let b_sub = Arc::clone(&barrier);
            let store_sub = Arc::clone(&store);
            let clock_sub = Arc::clone(&clock);
            let handle = tokio::runtime::Handle::current();
            let sub_task = tokio::spawn(async move {
                b_sub.wait().await;
                subscribe_with_clock(
                    store_sub,
                    "race-id".into(),
                    "sub-2".into(),
                    100,
                    handle,
                    clock_sub,
                )
            });

            wake_task.await.unwrap();
            sub_task.await.unwrap().unwrap();

            // 无论旧 worker 还是新 worker 负责服务，sub-2 都会驱动至少一次新的截图并完成 sub-1 清理
            let second = tokio::time::timeout(Duration::from_secs(2), cap_rx.recv())
                .await
                .expect("post-race capture for sub-2 timed out")
                .unwrap();
            assert!(second >= 2);

            // 无论哪一方先拿到锁，最终都必须仅保留 sub-2 且仅存在一个活跃 stream/worker
            let (sub_count, finished) = {
                let guard = store.instances.lock().unwrap();
                let stream = guard["race-id"]
                    .screenshot_stream
                    .as_ref()
                    .expect("new subscription must not be lost");
                (stream.subscriber_count(), stream.is_worker_finished())
            };
            assert_eq!(sub_count, 1);
            assert!(!finished);

            unsubscribe_in_store(store.as_ref(), "race-id", "sub-2").unwrap();
        });
    }

    #[test]
    fn unexpected_worker_exit_does_not_spin_and_recovers_on_next_subscribe() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let clock = ManualClock::new();
            let (mut inst, _captures) = MockInstance::new(true);

            // 模拟既有 worker 意外退出（任务已完成，但 stream 尚未被移除）
            let dead_token = WorkerToken::next();
            let dead_worker = tokio::spawn(async {});
            let dead_abort = dead_worker.abort_handle();
            wait_until_finished(&dead_abort).await;

            let mut stale_stream =
                ScreenshotStream::new(dead_token, Arc::new(Notify::new()), dead_worker);
            stale_stream.renew("expired-sub".into(), 200, clock.now());
            clock.advance(Duration::from_secs(10));
            stale_stream.renew("alive-sub".into(), 500, clock.now());
            inst.screenshot_stream = Some(stale_stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            // 推进 25 秒：expired-sub 已满 35s 过期，alive-sub 仅 25s 仍有效
            clock.advance(Duration::from_secs(25));

            subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "new-sub".into(),
                300,
                tokio::runtime::Handle::current(),
                Arc::clone(&clock),
            )
            .unwrap();

            let guard = store.instances.lock().unwrap();
            let stream = guard["inst-1"].screenshot_stream.as_ref().unwrap();
            assert_ne!(stream.token(), dead_token);
            assert!(!stream.is_worker_finished());
            // expired-sub 被丢弃，alive-sub 与 new-sub 均保留
            assert_eq!(stream.subscriber_count(), 2);
            drop(guard);

            unsubscribe_in_store(store.as_ref(), "inst-1", "alive-sub").unwrap();
            unsubscribe_in_store(store.as_ref(), "inst-1", "new-sub").unwrap();
        });
    }

    #[test]
    fn poisoned_lock_exits_worker_without_spin_and_fails_subscribe() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let store_for_panic = Arc::clone(&store);
            let _ = std::thread::spawn(move || {
                let _guard = store_for_panic.instances.lock().unwrap();
                panic!("intentional poison");
            })
            .join();

            let clock = ManualClock::new();
            let weak = Arc::downgrade(&store);
            let mut last_capture = None;

            // worker 遇到锁异常直接退出，不自旋
            assert!(matches!(
                tick_once(&weak, "inst-1", WorkerToken::next(), clock.as_ref(), &mut last_capture),
                TickOutcome::Exit
            ));

            // 订阅返回明确错误
            let err = subscribe_with_clock(
                Arc::clone(&store),
                "inst-1".into(),
                "sub-1".into(),
                200,
                tokio::runtime::Handle::current(),
                clock,
            )
            .unwrap_err();
            assert_eq!(err, SubscribeError::LockPoisoned);
        });
    }

    #[test]
    fn direct_controller_replacement_targets_new_controller_and_preserves_subscribers() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, captures) = MockInstance::new(true);
            let captured_gens = Arc::clone(&inst.captured_gens);
            let clock = ManualClock::new();

            let token = WorkerToken::next();
            let worker = tokio::spawn(std::future::pending::<()>());
            let mut stream = ScreenshotStream::new(token, Arc::new(Notify::new()), worker);
            stream.renew("sub-1".into(), 100, clock.now());
            inst.screenshot_stream = Some(stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            let weak = Arc::downgrade(&store);
            let mut last_capture = None;

            assert!(matches!(
                tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture),
                TickOutcome::Sleep { .. }
            ));

            // 直接替换控制器（实例仍有效）：不丢弃有效订阅，下次截图使用新控制器
            store.instances.lock().unwrap().get_mut("inst-1").unwrap().controller_gen = 2;
            clock.advance(Duration::from_millis(100));

            assert!(matches!(
                tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture),
                TickOutcome::Sleep { .. }
            ));

            assert_eq!(captures.load(Ordering::SeqCst), 2);
            assert_eq!(*captured_gens.lock().unwrap(), vec![1, 2]);
            assert_eq!(
                store.instances.lock().unwrap()["inst-1"]
                    .screenshot_stream
                    .as_ref()
                    .unwrap()
                    .subscriber_count(),
                1
            );
        });
    }

    #[test]
    fn skips_active_screencap_while_task_running_and_resumes_after_stop() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, captures) = MockInstance::new(true);
            inst.is_running = true;
            let clock = ManualClock::new();

            let token = WorkerToken::next();
            let worker = tokio::spawn(std::future::pending::<()>());
            let mut stream = ScreenshotStream::new(token, Arc::new(Notify::new()), worker);
            stream.renew("sub-1".into(), 200, clock.now());
            inst.screenshot_stream = Some(stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            let weak = Arc::downgrade(&store);
            let mut last_capture = None;

            // 运行中：跳过主动截图，但保持 stream 有效
            match tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture) {
                TickOutcome::Sleep { delay, .. } => assert_eq!(delay, Duration::from_millis(200)),
                TickOutcome::Exit => panic!("stream should stay alive while task is running"),
            }
            assert_eq!(captures.load(Ordering::SeqCst), 0);
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_some());

            // 任务停止后推进间隔，恢复主动截图
            store.instances.lock().unwrap().get_mut("inst-1").unwrap().is_running = false;
            clock.advance(Duration::from_millis(200));
            match tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture) {
                TickOutcome::Sleep { delay, .. } => assert_eq!(delay, Duration::from_millis(200)),
                TickOutcome::Exit => panic!("stream should resume capturing after task stop"),
            }
            assert_eq!(captures.load(Ordering::SeqCst), 1);
        });
    }

    #[test]
    fn controller_removal_stops_worker_and_prevents_further_captures() {
        let rt = build_rt();
        rt.block_on(async {
            let store = Arc::new(MockStore::default());
            let (mut inst, captures) = MockInstance::new(true);
            let clock = ManualClock::new();

            let token = WorkerToken::next();
            let worker = tokio::spawn(std::future::pending::<()>());
            let mut stream = ScreenshotStream::new(token, Arc::new(Notify::new()), worker);
            stream.renew("sub-1".into(), 100, clock.now());
            inst.screenshot_stream = Some(stream);
            store.instances.lock().unwrap().insert("inst-1".into(), inst);

            // 模拟控制器被释放
            store
                .instances
                .lock()
                .unwrap()
                .get_mut("inst-1")
                .unwrap()
                .has_controller = false;

            let weak = Arc::downgrade(&store);
            let mut last_capture = None;
            assert!(matches!(
                tick_once(&weak, "inst-1", token, clock.as_ref(), &mut last_capture),
                TickOutcome::Exit
            ));
            assert_eq!(captures.load(Ordering::SeqCst), 0);
            assert!(store.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());
        });
    }

    #[test]
    fn real_maa_state_rejects_subscribe_without_instance_or_controller() {
        let rt = build_rt();
        rt.block_on(async {
            let state = Arc::new(MaaState::default());

            // 无实例
            let err = screenshot_subscribe(
                Arc::clone(&state),
                "inst-1".into(),
                "sub-1".into(),
                200,
            )
            .unwrap_err();
            assert_eq!(err, SubscribeError::InstanceNotFound);
            assert_eq!(err.to_string(), "Instance not found");

            // 有实例但无控制器
            state
                .instances
                .lock()
                .unwrap()
                .insert("inst-1".into(), InstanceRuntime::default());
            let err = screenshot_subscribe(
                Arc::clone(&state),
                "inst-1".into(),
                "sub-1".into(),
                200,
            )
            .unwrap_err();
            assert_eq!(err, SubscribeError::ControllerNotAvailable);
            assert_eq!(err.to_string(), "Controller not available");
            assert!(state.instances.lock().unwrap()["inst-1"]
                .screenshot_stream
                .is_none());
        });
    }
}
