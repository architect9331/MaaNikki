//! 自动化契约叶子模块（CLI 退出码、实例枚举与统一退出收口）。
//!
//! 本模块刻意保持零反向内部依赖，不引用 `commands`、`web_server` 或 `mxu_actions`，
//! 以避免扩大现有模块依赖环。

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::sync::atomic::{AtomicBool, Ordering};

/// 跨仓冻结的标准运行结果类型与退出码映射。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RunOutcome {
    Succeeded,
    Partial,
    Failed,
    RestartRequired,
    Cancelled,
}

impl RunOutcome {
    /// 返回冻结的标准进程退出码（0 / 2 / 1 / 10 / 130）。
    pub const fn exit_code(self) -> i32 {
        match self {
            Self::Succeeded => 0,
            Self::Partial => 2,
            Self::Failed => 1,
            Self::RestartRequired => 10,
            Self::Cancelled => 130,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Succeeded => "succeeded",
            Self::Partial => "partial",
            Self::Failed => "failed",
            Self::RestartRequired => "restart_required",
            Self::Cancelled => "cancelled",
        }
    }
}

/// 运行结果中的未完成子任务条目。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FailedTaskSummary {
    pub label: String,
    pub detail: String,
}

/// 前端或停机端点提交的统一收口请求。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FinalizeRunRequest {
    pub outcome: RunOutcome,
    #[serde(default)]
    pub instance_name: Option<String>,
    #[serde(default)]
    pub started_at: Option<String>,
    pub message: String,
    #[serde(default)]
    pub failed_tasks: Vec<FailedTaskSummary>,
    #[serde(default)]
    pub diagnostics_dir: Option<String>,
}

static EXIT_STARTED: AtomicBool = AtomicBool::new(false);

/// 单次退出闸门：保证并发或重复出口只执行一次收口与进程退出。
pub fn try_begin_exit() -> bool {
    !EXIT_STARTED.swap(true, Ordering::SeqCst)
}

/// 从已解析的配置 JSON 提取实例名数组并序列化为 UTF-8 JSON 字符串。
///
/// 保留原始顺序与重名条目，以便外部调用方识别重名风险。
pub fn list_instances_json(config: &Value) -> Result<String, String> {
    let instances = config
        .get("instances")
        .and_then(Value::as_array)
        .ok_or_else(|| "配置缺少有效的 instances 数组".to_string())?;

    let mut names = Vec::with_capacity(instances.len());
    for (index, item) in instances.iter().enumerate() {
        let name = item
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("配置中第 {} 个实例缺少有效的 name 字符串", index + 1))?;
        names.push(name);
    }

    serde_json::to_string(&names).map_err(|err| format!("序列化实例列表失败: {err}"))
}

/// 统一结束 `--quit-after-run` 自动执行会话并按标准退出码退出应用。
#[tauri::command]
pub fn finalize_autostart_run(
    app: tauri::AppHandle,
    request: FinalizeRunRequest,
) -> Result<i32, String> {
    let exit_code = request.outcome.exit_code();
    if !try_begin_exit() {
        log::debug!(
            "finalize_autostart_run ignored duplicate call for outcome={}",
            request.outcome.as_str()
        );
        return Ok(exit_code);
    }

    log::info!(
        "finalize_autostart_run: outcome={} exit_code={} instance={:?} failed_tasks={} message={}",
        request.outcome.as_str(),
        exit_code,
        request.instance_name,
        request.failed_tasks.len(),
        request.message
    );
    app.exit(exit_code);
    Ok(exit_code)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn run_outcome_maps_to_frozen_exit_codes() {
        let cases = [
            (RunOutcome::Succeeded, 0, "succeeded"),
            (RunOutcome::Partial, 2, "partial"),
            (RunOutcome::Failed, 1, "failed"),
            (RunOutcome::RestartRequired, 10, "restart_required"),
            (RunOutcome::Cancelled, 130, "cancelled"),
        ];

        for (outcome, expected_code, expected_name) in cases {
            assert_eq!(outcome.exit_code(), expected_code);
            assert_eq!(outcome.as_str(), expected_name);
            let serialized = serde_json::to_string(&outcome).unwrap();
            assert_eq!(serialized, format!("\"{expected_name}\""));
            let roundtrip: RunOutcome = serde_json::from_str(&serialized).unwrap();
            assert_eq!(roundtrip, outcome);
        }
    }

    #[test]
    fn list_instances_json_preserves_order_unicode_and_duplicates() {
        let config = json!({
            "version": "1.0",
            "instances": [
                { "id": "a", "name": "全套日常" },
                { "id": "b", "name": "活动" },
                { "id": "c", "name": "全套日常" }
            ],
            "settings": {}
        });

        let output = list_instances_json(&config).unwrap();
        assert_eq!(output, r#"["全套日常","活动","全套日常"]"#);
    }

    #[test]
    fn list_instances_json_handles_empty_and_rejects_invalid_shape() {
        assert_eq!(list_instances_json(&json!({ "instances": [] })).unwrap(), "[]");
        assert!(list_instances_json(&json!({ "instances": "oops" })).is_err());
        assert!(list_instances_json(&json!({})).is_err());
        assert!(list_instances_json(&json!({ "instances": [{ "id": "missing-name" }] })).is_err());
    }
}
