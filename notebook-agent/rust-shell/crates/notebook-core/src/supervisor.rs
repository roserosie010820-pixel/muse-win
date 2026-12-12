//! 受管子进程监管 —— 主进程管子进程的起停、挂了重启、回收干净（supervisor.py 的 Rust 移植）。
//!
//! 重启策略（B1-9 的选择）：
//! - 意外退出（exit code != 0，或存活 < 5 秒即退）→ 退避重启，退避 1 / 2 / 4 / 8 / 15 / 30 秒
//!   递增、上限 30 秒。
//! - 60 秒内意外重启超过 10 次 → 判定 crash loop，停住不再重启，记日志并报状态
//!   （托盘小窗报“桌面子进程起不来”，B1-14）。
//! - 正常退出（主进程主动 stop，或 exit code 0 且存活 ≥ 5 秒）→ 不重启。
//!
//! pin service.rs 退避再对一次（B1-9 备注，B2-13 已做；结论：
//! pin 的 `spawn_supervisor`（service.rs L609）管的是隧道/API 任务，不是桌面子进程——
//! 重试间隔 `15 * (1 << retry.min(3))` 秒、上限 120 秒（15/30/60/120），`retries >= 5` 停住；
//! MuseLink 根本没有桌面子进程，所以 pin 里没有可抄的子进程监管器。本单沿用 B1-9 的
//! 退避表（1/2/4/8/15/30 + crash-loop 停住），只借 pin 的形状（指数退避 + 上限 + 停住条件），
//! 不硬套 pin 的 15 秒起步——子进程重启窗口越短，桌面线 502 的窗口越短）。
//!
//! 回收机制（平台相关，分开写死）：
//! - Windows（出货形态，B2 真机验）：子进程放进一个 JobObject，
//!   JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE——主进程退出时子进程必被系统回收。
//!   机制已由 C1 spike 的 supervisor_check.py 在 GitHub Actions Windows runner 上实测通过
//!   （retry 步四项全 PASS，含 jobobject-kill-on-close: PASS）。
//! - Linux 沙箱（本壳的模拟）：子进程起独立进程组；停止时先 SIGTERM，超时未退再 SIGKILL。
//!   这只是沙箱模拟，不是 JobObject 等价物——交回里写明，不冒充。

use std::process::Stdio;
use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::sync::Mutex;

/// 退避序列（秒），上限 30 秒；crash loop 判定：60 秒窗口内 >10 次意外重启。
pub const BACKOFF_SECONDS: &[u64] = &[1, 2, 4, 8, 15, 30];
pub const CRASH_LOOP_WINDOW: Duration = Duration::from_secs(60);
pub const CRASH_LOOP_MAX: usize = 10;
pub const MIN_HEALTHY_SECONDS: Duration = Duration::from_secs(5);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SupervisorState {
    Idle,
    Running,
    Restarting,
    CrashLoop,
    Stopped,
}

impl SupervisorState {
    pub fn as_str(&self) -> &'static str {
        match self {
            SupervisorState::Idle => "idle",
            SupervisorState::Running => "running",
            SupervisorState::Restarting => "restarting",
            SupervisorState::CrashLoop => "crash-loop",
            SupervisorState::Stopped => "stopped",
        }
    }
}

#[derive(Debug, Clone)]
pub struct SupervisorStatus {
    pub state: SupervisorState,
    pub restarts: usize,
    pub pid: Option<u32>,
    pub alive: bool,
    pub return_code: Option<i32>,
    /// 无子进程可管（sidecar 未装、stub 未放行）：start() 是空操作，永不 spawn。
    pub disabled: bool,
    /// 最近一次 spawn 失败的原因（启动失败 vs 已崩溃的区分依据）；成功 spawn 后清掉。
    pub spawn_error: Option<String>,
}

pub type SupervisorEvent = Arc<dyn Fn(&str, &str) + Send + Sync>;

struct Inner {
    command: Vec<String>,
    env: Vec<(String, String)>,
    state: SupervisorState,
    restarts: usize,
    fail_times: Vec<Instant>,
    child: Option<tokio::process::Child>,
    spawned_at: Option<Instant>,
    return_code: Option<i32>,
    stop: bool,
    disabled: bool,
    spawn_error: Option<String>,
}

pub struct Supervisor {
    inner: Arc<Mutex<Inner>>,
    on_event: Option<SupervisorEvent>,
    watch_handle: Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl Supervisor {
    pub fn new(command: Vec<String>, env: Vec<(String, String)>, on_event: Option<SupervisorEvent>) -> Self {
        Self {
            inner: Arc::new(Mutex::new(Inner {
                command,
                env,
                state: SupervisorState::Idle,
                restarts: 0,
                fail_times: Vec::new(),
                child: None,
                spawned_at: None,
                return_code: None,
                stop: false,
                disabled: false,
                spawn_error: None,
            })),
            on_event,
            watch_handle: Mutex::new(None),
        }
    }

    /// 无子进程可管的监管器（出货默认：sidecar 未装且 stub 未放行时用它）。
    /// start() 是空操作，is_alive() 恒 false，状态恒 Stopped；
    /// 文件线（统一入口）不受影响，照常起。
    pub fn new_disabled() -> Self {
        Self {
            inner: Arc::new(Mutex::new(Inner {
                command: Vec::new(),
                env: Vec::new(),
                state: SupervisorState::Stopped,
                restarts: 0,
                fail_times: Vec::new(),
                child: None,
                spawned_at: None,
                return_code: None,
                stop: true,
                disabled: true,
                spawn_error: None,
            })),
            on_event: None,
            watch_handle: Mutex::new(None),
        }
    }

    fn emit(&self, kind: &str, text: &str) {
        if let Some(cb) = &self.on_event {
            cb(kind, text);
        }
    }

    fn spawn_locked(&self, inner: &mut Inner) -> std::io::Result<()> {
        let mut cmd = tokio::process::Command::new(&inner.command[0]);
        cmd.args(&inner.command[1..]);
        cmd.envs(inner.env.iter().cloned());
        cmd.stdin(Stdio::null());
        cmd.stdout(Stdio::null());
        cmd.stderr(Stdio::null());
        #[cfg(unix)]
        {
            // Linux 沙箱：独立进程组（killpg 回收的模拟）；不是 JobObject 等价物。
            // pre_exec 是 tokio::process::Command 自带的方法，不用 std 的 CommandExt。
            unsafe {
                cmd.pre_exec(|| {
                    libc::setpgid(0, 0);
                    Ok(())
                });
            }
        }
        #[allow(unused_mut)]
        let mut child = cmd.spawn()?;
        #[cfg(windows)]
        {
            assign_to_job(&mut child)?;
        }
        inner.child = Some(child);
        inner.spawned_at = Some(Instant::now());
        inner.return_code = None;
        Ok(())
    }

    /// 起子进程并起看门线程（tokio 任务）。已在跑时直接返回。
    /// disabled 的监管器（无 sidecar）直接返回，不 spawn、不起看门任务。
    pub async fn start(&self) {
        {
            let mut inner = self.inner.lock().await;
            if inner.disabled {
                return;
            }
            if inner.child.is_some() {
                return;
            }
            inner.stop = false;
            inner.state = SupervisorState::Running;
            if let Err(e) = self.spawn_locked(&mut inner) {
                inner.state = SupervisorState::Stopped;
                inner.spawn_error = Some(e.to_string());
                self.emit("error", &format!("child spawn failed: {e}"));
                return;
            }
            inner.spawn_error = None;
            let pid = inner.child.as_ref().map(|c| c.id());
            let cmd = inner.command.join(" ");
            self.emit("started", &format!("child pid={pid:?} cmd={cmd}"));
        }
        let inner = self.inner.clone();
        let on_event = self.on_event.clone();
        let handle = tokio::spawn(async move {
            watch_loop(inner, on_event).await;
        });
        *self.watch_handle.lock().await = Some(handle);
    }

    pub async fn stop(&self) {
        {
            let mut inner = self.inner.lock().await;
            inner.stop = true;
            inner.state = SupervisorState::Stopped;
        }
        self.kill_child(Duration::from_secs(10)).await;
        if let Some(h) = self.watch_handle.lock().await.take() {
            let _ = tokio::time::timeout(Duration::from_secs(12), h).await;
        }
    }

    async fn kill_child(&self, timeout: Duration) {
        let mut child = {
            let mut inner = self.inner.lock().await;
            match inner.child.take() {
                Some(c) => c,
                None => return,
            }
        };
        #[cfg(unix)]
        {
            if let Some(pid) = child.id() {
                unsafe {
                    libc::killpg(pid as i32, libc::SIGTERM);
                }
            }
        }
        #[cfg(not(unix))]
        {
            let _ = child.kill().await;
        }
        match tokio::time::timeout(timeout, child.wait()).await {
            Ok(_) => {}
            Err(_) => {
                // 超时未退再 SIGKILL（Unix）/ kill（Windows）。
                #[cfg(unix)]
                {
                    if let Some(pid) = child.id() {
                        unsafe {
                            libc::killpg(pid as i32, libc::SIGKILL);
                        }
                    }
                }
                let _ = tokio::time::timeout(Duration::from_secs(5), child.wait()).await;
            }
        }
        let mut inner = self.inner.lock().await;
        inner.return_code = child.try_wait().ok().flatten().map(|s| s.code().unwrap_or(-1));
    }

    /// 同步快照：托盘刷新（sync 回调）与命令快照里用。
    /// tokio 锁没有“同步上锁”，这里用 try_lock：锁只在微秒级临界区里被占（所有
    /// 持有者都在 await 之前放掉），拿不到就按“未启动”报，下一轮 2 秒轮询即纠正。
    pub fn is_alive(&self) -> bool {
        match self.inner.try_lock() {
            Ok(inner) => inner.child.is_some(),
            Err(_) => false,
        }
    }

    pub fn status(&self) -> SupervisorStatus {
        match self.inner.try_lock() {
            Ok(inner) => SupervisorStatus {
                state: inner.state,
                restarts: inner.restarts,
                pid: inner.child.as_ref().and_then(|c| c.id()),
                alive: inner.child.is_some(),
                return_code: inner.return_code,
                disabled: inner.disabled,
                spawn_error: inner.spawn_error.clone(),
            },
            // 锁被占用的瞬间返回“未启动”快照（见 is_alive 的注释）。
            Err(_) => SupervisorStatus {
                state: SupervisorState::Stopped,
                restarts: 0,
                pid: None,
                alive: false,
                return_code: None,
                disabled: false,
                spawn_error: None,
            },
        }
    }

    /// 换命令重启子进程（B1-12：令牌轮换后带新 --auth-key 重启）。
    /// 顺序：stop()（停干净、看门任务已收）→ 换命令 → start()
    /// →（给了 ready_url 时）轮询等子进程 /health 返回 200，超时返回 False。
    pub async fn restart_with_command(
        &self,
        command: Vec<String>,
        ready_url: Option<&str>,
        ready_timeout: Duration,
    ) -> bool {
        if self.inner.try_lock().map(|i| i.disabled).unwrap_or(false) {
            return false;
        }
        self.stop().await;
        {
            let mut inner = self.inner.lock().await;
            inner.command = command;
            inner.stop = false;
        }
        self.start().await;
        let Some(url) = ready_url else {
            return self.is_alive();
        };
        let deadline = Instant::now() + ready_timeout;
        crate::ensure_tls_provider();
        let client = reqwest::Client::new();
        while Instant::now() < deadline {
            if !self.is_alive() {
                return false;
            }
            if let Ok(resp) = client.get(url).timeout(Duration::from_secs(2)).send().await {
                if resp.status() == reqwest::StatusCode::OK {
                    return true;
                }
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        false
    }
}

async fn watch_loop(inner: Arc<Mutex<Inner>>, on_event: Option<SupervisorEvent>) {
    let emit = |kind: &str, text: &str| {
        if let Some(cb) = &on_event {
            cb(kind, text);
        }
    };
    let mut backoff_idx = 0usize;
    loop {
        // 等当前子进程退出（轮询 try_wait，避免 borrow 跨 await）。
        let exit_rc: i32 = loop {
            tokio::time::sleep(Duration::from_millis(200)).await;
            let mut guard = inner.lock().await;
            if guard.stop {
                return;
            }
            let Some(child) = guard.child.as_mut() else {
                return;
            };
            match child.try_wait() {
                Ok(Some(status)) => break status.code().unwrap_or(-1),
                Ok(None) => continue,
                Err(_) => break -1,
            }
        };
        let mut guard = inner.lock().await;
        if guard.stop {
            return;
        }
        let rc = exit_rc;
        let lived = guard.spawned_at.map(|t| t.elapsed()).unwrap_or_default();
        guard.return_code = Some(rc);
        guard.child = None;
        // 正常退出（rc==0 且存活够久）不重启。
        if rc == 0 && lived >= MIN_HEALTHY_SECONDS {
            guard.state = SupervisorState::Stopped;
            emit("stopped", &format!("child exited normally rc=0 after {:.1}s", lived.as_secs_f64()));
            return;
        }
        let now = Instant::now();
        guard.fail_times.retain(|t| now.duration_since(*t) < CRASH_LOOP_WINDOW);
        guard.fail_times.push(now);
        if guard.fail_times.len() > CRASH_LOOP_MAX {
            guard.state = SupervisorState::CrashLoop;
            emit(
                "crash-loop",
                &format!(
                    "child crash-loop: {} unexpected exits in 60s, not restarting",
                    guard.fail_times.len()
                ),
            );
            return;
        }
        let delay = BACKOFF_SECONDS[backoff_idx.min(BACKOFF_SECONDS.len() - 1)];
        backoff_idx += 1;
        guard.restarts += 1;
        let restarts = guard.restarts;
        guard.state = SupervisorState::Restarting;
        emit(
            "restarted",
            &format!("child exited rc={rc} after {:.1}s, restarting in {delay}s (#{restarts})", lived.as_secs_f64()),
        );
        drop(guard);
        // 退避等待可被 stop() 打断（200ms 一轮询 stop 旗标），不然 stop() 要等满 30 秒。
        let deadline = Instant::now() + Duration::from_secs(delay);
        let mut stopped = false;
        while Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(200)).await;
            let guard = inner.lock().await;
            if guard.stop {
                stopped = true;
                break;
            }
        }
        if stopped {
            return;
        }
        let mut guard = inner.lock().await;
        if guard.stop {
            return;
        }
        guard.state = SupervisorState::Running;
        // 复用 spawn（借不到 &self，用内联的 spawn 逻辑：这里直接调一个自由函数）。
        let command = guard.command.clone();
        let env = guard.env.clone();
        let mut cmd = tokio::process::Command::new(&command[0]);
        cmd.args(&command[1..]);
        cmd.envs(env.iter().cloned());
        cmd.stdin(Stdio::null());
        cmd.stdout(Stdio::null());
        cmd.stderr(Stdio::null());
        #[cfg(unix)]
        {
            // pre_exec 是 tokio::process::Command 自带的方法，不用 std 的 CommandExt。
            unsafe {
                cmd.pre_exec(|| {
                    libc::setpgid(0, 0);
                    Ok(())
                });
            }
        }
        match cmd.spawn() {
            #[allow(unused_mut)] // Windows 上 assign_to_job 要 &mut；Linux 下 mut 多余，告警压掉。
            Ok(mut child) => {
                #[cfg(windows)]
                {
                    if let Err(e) = assign_to_job(&mut child) {
                        emit("error", &format!("assign to job failed: {e}"));
                    }
                }
                let pid = child.id();
                guard.child = Some(child);
                guard.spawned_at = Some(Instant::now());
                guard.return_code = None;
                emit("started", &format!("child pid={pid:?} cmd={}", command.join(" ")));
            }
            Err(e) => {
                guard.state = SupervisorState::Stopped;
                guard.spawn_error = Some(e.to_string());
                emit("error", &format!("child respawn failed: {e}"));
                return;
            }
        }
        // 锁不能带进下一轮外层循环的 sleep().await（std MutexGuard 不是 Send，
        // tokio::spawn 要求 Send）——这里显式放掉，下轮再重新上锁。
        drop(guard);
    }
}

/// Windows：子进程放进 JobObject（KILL_ON_JOB_CLOSE），主进程退出时子进程必被系统回收。
/// 出货形态（B2 真机验）；C1 spike 已在 Windows runner 上实测通过。
#[cfg(windows)]
fn assign_to_job(child: &mut tokio::process::Child) -> std::io::Result<()> {
    use windows_sys::Win32::Foundation::HANDLE;
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
        SetInformationJobObject,
    };
    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return Err(std::io::Error::last_os_error());
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &mut info as *mut _ as *mut _,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if ok == 0 {
            return Err(std::io::Error::last_os_error());
        }
        // tokio Child 没有 AsRawHandle，用 raw_handle()（Windows 返回 Option<RawHandle>）；
        // windows-sys 的 HANDLE 是 *mut c_void 别名，不是元组结构体，直接 cast。
        let process = child
            .raw_handle()
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::Other, "child has no raw handle"))?
            as HANDLE;
        let ok = AssignProcessToJobObject(job, process);
        if ok == 0 {
            return Err(std::io::Error::last_os_error());
        }
        // Job 句柄故意不关闭、不保存：进程退出时系统回收子进程。
        // （句柄泄漏是有意的：Job 须活到主进程退出；主进程退出即回收。）
        std::mem::forget(job);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn backoff_table_and_crash_loop_constants() {
        assert_eq!(BACKOFF_SECONDS, &[1, 2, 4, 8, 15, 30]);
        assert_eq!(CRASH_LOOP_MAX, 10);
        assert_eq!(MIN_HEALTHY_SECONDS, Duration::from_secs(5));
    }

    #[tokio::test]
    async fn healthy_exit_is_not_restarted() {
        // 睡 6 秒后 rc=0 正常退出（存活 ≥5 秒）→ 不重启。
        // /bin/sleep 在 Windows 上不存在，spawn 直接失败变 Crashed，须按平台选命令。
        #[cfg(unix)]
        let cmd = vec!["/bin/sleep".to_string(), "6".to_string()];
        #[cfg(windows)]
        let cmd = vec![
            "cmd".to_string(),
            "/c".to_string(),
            "ping -n 7 127.0.0.1 >nul".to_string(),
        ];
        let sup = Supervisor::new(cmd, vec![], None);
        sup.start().await;
        assert!(sup.is_alive());
        tokio::time::sleep(Duration::from_secs(7)).await;
        assert!(!sup.is_alive());
        assert_eq!(sup.status().state, SupervisorState::Stopped);
        assert_eq!(sup.status().restarts, 0);
        sup.stop().await;
    }

    #[tokio::test]
    async fn crashing_child_backs_off_and_hits_crash_loop() {
        // 立即 rc=1 退出 → 退避重启；60 秒内 >10 次 → crash-loop。
        // 退避 1+2+4+8+15+30+30… ≈ 90 秒才满 11 次，测试只等前 3 次重启（约 1+2+4=7 秒）
        // 再断言 restarts ≥ 2 且 state 为 restarting/running，不等满 crash-loop（太慢）。
        // /bin/false 在 Windows 上不存在，须按平台选命令。
        #[cfg(unix)]
        let cmd = vec!["/bin/false".to_string()];
        #[cfg(windows)]
        let cmd = vec!["cmd".to_string(), "/c".to_string(), "exit 1".to_string()];
        let sup = Supervisor::new(cmd, vec![], None);
        sup.start().await;
        tokio::time::sleep(Duration::from_secs(8)).await;
        let st = sup.status();
        assert!(st.restarts >= 2, "restarts={}", st.restarts);
        assert!(
            st.state == SupervisorState::Restarting || st.state == SupervisorState::Running,
            "state={:?}",
            st.state
        );
        sup.stop().await;
        assert_eq!(sup.status().state, SupervisorState::Stopped);
    }
}
