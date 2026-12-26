//! 路线与坐标调优遥测（分片日志与航点级结构化日志上报）。

use std::time::SystemTime;

use super::failure_report::{bounded_log_attribute, diagnostic_log_fits, serialized_log_chunks};
use super::is_route_telemetry_active;

pub(super) fn capture_route_telemetry_logs(
    records: &[serde_json::Value],
    run_id: &str,
    maa_task_id: i64,
    task_name: &str,
    trace_id: Option<sentry::protocol::TraceId>,
    span_id: Option<sentry::protocol::SpanId>,
) {
    if !is_route_telemetry_active() {
        return;
    }
    let timestamp = SystemTime::now();
    let task_label = if task_name.is_empty() {
        "unknown-task"
    } else {
        task_name
    };

    for record in records {
        let route_id = record
            .get("route")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown-route");
        let route_hash = record
            .get("route_hash")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let route_map = record
            .get("map")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let executor = record
            .get("executor")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let mode = record
            .get("mode")
            .and_then(|v| v.as_str())
            .unwrap_or_default();
        let outcome = record
            .get("outcome")
            .and_then(|v| v.as_str())
            .unwrap_or("unknown");
        let route_success = record
            .get("success")
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        let mut base_attrs = sentry::protocol::Map::new();
        for (key, value) in [
            ("diagnostic.reason", "route_tuning"),
            ("diagnostic.kind", "route_telemetry"),
            ("run.id", run_id),
            ("task.name", task_label),
            ("route.id", route_id),
            ("route.hash", route_hash),
            ("route.map", route_map),
            ("route.executor", executor),
            ("route.mode", mode),
            ("route.outcome", outcome),
        ] {
            if !value.is_empty() {
                base_attrs.insert(key.to_string(), bounded_log_attribute(value).into());
            }
        }
        base_attrs.insert("task.id".to_string(), maa_task_id.into());
        base_attrs.insert("route.success".to_string(), route_success.into());
        for (field, attr_key) in [
            ("point_count", "route.point_count"),
            ("visited_count", "route.visited_count"),
            ("unstuck_total", "route.unstuck_total"),
            ("missed_actions", "route.missed_actions"),
            ("recovered_waypoints", "route.recovered_waypoints"),
            ("turnback_waypoints", "route.turnback_waypoints"),
            ("turnback_total", "route.turnback_total"),
            ("turnback_total_ms", "route.turnback_total_ms"),
            ("stationary_turns_total", "route.stationary_turns"),
            ("moving_turns_total", "route.moving_turns"),
            ("turn_stop_total_ms", "route.turn_stop_ms"),
            ("failed_index", "route.failed_index"),
        ] {
            if let Some(val) = record.get(field).and_then(|v| v.as_i64()) {
                base_attrs.insert(attr_key.to_string(), val.into());
            }
        }
        if let Some(gb) = record.get("gingerbread").and_then(|v| v.as_object()) {
            for (field, attr_key) in [
                ("stops", "gb.stops"),
                ("picked_total", "gb.picked_total"),
                ("stationary_picked", "gb.stationary_picked"),
                ("in_stride_picked", "gb.in_stride_picked"),
                ("expected_15m", "gb.expected_15m"),
                ("ceiling_stops", "gb.ceiling_stops"),
                ("zero_yield_stops", "gb.zero_yield_stops"),
            ] {
                if let Some(val) = gb.get(field).and_then(|v| v.as_i64()) {
                    base_attrs.insert(attr_key.to_string(), val.into());
                }
            }
            for (field, attr_key) in [
                ("configured_wait_s", "gb.configured_wait_s"),
                ("waited_s", "gb.waited_s"),
                ("effective_pickup_s", "gb.effective_pickup_s"),
            ] {
                if let Some(val) = gb.get(field).and_then(|v| v.as_f64()) {
                    if val.is_finite() {
                        base_attrs.insert(attr_key.to_string(), val.into());
                    }
                }
            }
        }
        if let Some(crystal) = record.get("crystal").and_then(|v| v.as_object()) {
            if let Some(selected) = crystal.get("selected_route").and_then(|v| v.as_str()) {
                if !selected.is_empty() {
                    base_attrs.insert(
                        "crystal.selected_route".to_string(),
                        bounded_log_attribute(selected).into(),
                    );
                }
            }
            if let Some(marker_count) = crystal.get("marker_count").and_then(|v| v.as_i64()) {
                base_attrs.insert("crystal.marker_count".to_string(), marker_count.into());
            }
            if let Some(partial_match) = crystal.get("partial_match").and_then(|v| v.as_bool()) {
                base_attrs.insert("crystal.partial_match".to_string(), partial_match.into());
            }
            if let Some(route_success) = crystal.get("route_success").and_then(|v| v.as_bool()) {
                base_attrs.insert("crystal.route_success".to_string(), route_success.into());
            }
            for (section, prefix) in [("before", "before"), ("after", "after"), ("delta", "delta")]
            {
                if let Some(counts) = crystal.get(section).and_then(|v| v.as_object()) {
                    for metric in ["star_soul", "starlight_crystal", "starlight_dust"] {
                        if let Some(val) = counts.get(metric).and_then(|v| v.as_i64()) {
                            base_attrs.insert(format!("crystal.{metric}_{prefix}"), val.into());
                        }
                    }
                }
            }
        }
        if let Some(tid) = trace_id {
            base_attrs.insert("trace.id".to_string(), tid.to_string().into());
        }
        if let Some(sid) = span_id {
            let sid_str = sid.to_string();
            base_attrs.insert("span.id".to_string(), sid_str.clone().into());
            base_attrs.insert("parent_span_id".to_string(), sid_str.into());
        }

        if let Ok(serialized) = serde_json::to_string(record) {
            let mut sizing_attrs = base_attrs.clone();
            sizing_attrs.insert("log.chunk_index".to_string(), u64::MAX.into());
            sizing_attrs.insert("log.chunk_count".to_string(), u64::MAX.into());
            let chunks = serialized_log_chunks(&serialized, &sizing_attrs, trace_id, timestamp);
            let chunk_count = chunks.len() as u64;
            let level = if outcome == "clean" {
                sentry::protocol::LogLevel::Info
            } else {
                sentry::protocol::LogLevel::Warn
            };
            for (idx, chunk) in chunks.into_iter().enumerate() {
                let mut attrs = base_attrs.clone();
                attrs.insert("log.chunk_index".to_string(), (idx as u64).into());
                attrs.insert("log.chunk_count".to_string(), chunk_count.into());
                sentry::Hub::current().capture_log(sentry::protocol::Log {
                    level,
                    body: chunk.to_string(),
                    trace_id,
                    timestamp,
                    severity_number: None,
                    attributes: attrs,
                });
            }
        }

        let Some(waypoints) = record.get("waypoints").and_then(|v| v.as_array()) else {
            continue;
        };
        for wp in waypoints {
            let wp_outcome = wp
                .get("outcome")
                .and_then(|v| v.as_str())
                .unwrap_or("unknown");
            let wp_action = wp
                .get("action")
                .and_then(|v| v.as_str())
                .unwrap_or_default();
            let wp_direction = wp
                .get("direction")
                .and_then(|v| v.as_str())
                .unwrap_or("UNKNOWN");
            let wp_next_outcome = wp
                .get("next_outcome")
                .and_then(|v| v.as_str())
                .unwrap_or_default();
            let wp_gb_exit_reason = wp
                .get("gb_exit_reason")
                .and_then(|v| v.as_str())
                .unwrap_or_default();
            let mut wp_attrs = sentry::protocol::Map::new();
            for (key, value) in [
                ("diagnostic.reason", "route_tuning"),
                ("diagnostic.kind", "waypoint_telemetry"),
                ("run.id", run_id),
                ("task.name", task_label),
                ("route.id", route_id),
                ("route.hash", route_hash),
                ("route.map", route_map),
                ("route.executor", executor),
                ("waypoint.action", wp_action),
                ("waypoint.outcome", wp_outcome),
                ("waypoint.direction", wp_direction),
                ("waypoint.next_outcome", wp_next_outcome),
                ("waypoint.gb_exit_reason", wp_gb_exit_reason),
            ] {
                if !value.is_empty() {
                    wp_attrs.insert(key.to_string(), bounded_log_attribute(value).into());
                }
            }
            wp_attrs.insert("task.id".to_string(), maa_task_id.into());
            for (field, attr_key) in [
                ("index", "waypoint.index"),
                ("overshoot_retries", "waypoint.overshoot_retries"),
                ("turnback_count", "waypoint.turnback_count"),
                ("turnback_ms", "waypoint.turnback_ms"),
                ("moving_turns", "waypoint.moving_turns"),
                ("stationary_turns", "waypoint.stationary_turns"),
                ("turn_stop_ms", "waypoint.turn_stop_ms"),
                ("unstuck_count", "waypoint.unstuck_count"),
                ("heading_rechecks", "waypoint.heading_rechecks"),
                ("map_recoveries", "waypoint.map_recoveries"),
                ("forward_steps", "waypoint.forward_steps"),
                ("action_gain", "waypoint.action_gain"),
                ("next_turnbacks", "waypoint.next_turnbacks"),
                ("gb_picked_total", "waypoint.gb_picked_total"),
                ("gb_expected_15m", "waypoint.gb_expected_15m"),
            ] {
                if let Some(val) = wp.get(field).and_then(|v| v.as_i64()) {
                    wp_attrs.insert(attr_key.to_string(), val.into());
                }
            }
            for (field, attr_key) in [
                ("precise", "waypoint.precise"),
                ("reached", "waypoint.reached"),
                ("crossed", "waypoint.crossed"),
                ("jump", "waypoint.jump"),
                ("action_ok", "waypoint.action_ok"),
            ] {
                if let Some(val) = wp.get(field).and_then(|v| v.as_bool()) {
                    wp_attrs.insert(attr_key.to_string(), val.into());
                }
            }
            for (field, attr_key) in [
                ("configured_radius", "waypoint.configured_radius"),
                ("radius", "waypoint.radius"),
                ("pass_radius", "waypoint.pass_radius"),
                ("closest_miss_dist", "waypoint.closest_miss_dist"),
                ("dx", "waypoint.dx"),
                ("dy", "waypoint.dy"),
                ("dist", "waypoint.dist"),
                ("cross_track", "waypoint.cross_track"),
                ("along_track", "waypoint.along_track"),
                ("max_cross_track", "waypoint.max_cross_track"),
                ("next_max_cross_track", "waypoint.next_max_cross_track"),
                ("segment_t", "waypoint.segment_t"),
                ("stop_drift", "waypoint.stop_drift"),
                ("drift_dx", "waypoint.drift_dx"),
                ("drift_dy", "waypoint.drift_dy"),
                ("gb_configured_wait_s", "waypoint.gb_configured_wait_s"),
                ("gb_waited_s", "waypoint.gb_waited_s"),
                ("gb_first_pickup_s", "waypoint.gb_first_pickup_s"),
                ("gb_last_pickup_s", "waypoint.gb_last_pickup_s"),
                ("gb_inferred_radius_m", "waypoint.gb_inferred_radius_m"),
            ] {
                if let Some(val) = wp.get(field).and_then(|v| v.as_f64()) {
                    if val.is_finite() {
                        wp_attrs.insert(attr_key.to_string(), val.into());
                    }
                }
            }
            if let Some(target) = wp.get("target").and_then(|v| v.as_array()) {
                if let (Some(tx), Some(ty)) = (
                    target.first().and_then(|v| v.as_f64()),
                    target.get(1).and_then(|v| v.as_f64()),
                ) {
                    if tx.is_finite() && ty.is_finite() {
                        wp_attrs.insert("waypoint.target_x".to_string(), tx.into());
                        wp_attrs.insert("waypoint.target_y".to_string(), ty.into());
                    }
                }
            }
            if let Some(actual) = wp.get("actual").and_then(|v| v.as_array()) {
                if let (Some(ax), Some(ay)) = (
                    actual.first().and_then(|v| v.as_f64()),
                    actual.get(1).and_then(|v| v.as_f64()),
                ) {
                    if ax.is_finite() && ay.is_finite() {
                        wp_attrs.insert("waypoint.actual_x".to_string(), ax.into());
                        wp_attrs.insert("waypoint.actual_y".to_string(), ay.into());
                    }
                }
            }
            if let Some(tid) = trace_id {
                wp_attrs.insert("trace.id".to_string(), tid.to_string().into());
            }
            if let Some(sid) = span_id {
                let sid_str = sid.to_string();
                wp_attrs.insert("span.id".to_string(), sid_str.clone().into());
                wp_attrs.insert("parent_span_id".to_string(), sid_str.into());
            }

            if let Ok(body) = serde_json::to_string(wp) {
                if diagnostic_log_fits(&body, &wp_attrs, trace_id, timestamp) {
                    let level = if wp_outcome == "clean" {
                        sentry::protocol::LogLevel::Info
                    } else {
                        sentry::protocol::LogLevel::Warn
                    };
                    sentry::Hub::current().capture_log(sentry::protocol::Log {
                        level,
                        body,
                        trace_id,
                        timestamp,
                        severity_number: None,
                        attributes: wp_attrs,
                    });
                }
            }
        }
    }
}
