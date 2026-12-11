use crate::types::{
    CanonicalUiSurfaceV1, MAX_ACTIVE_SURFACES, MAX_AGGREGATE_UPDATES_PER_SEC,
    MAX_GLOBAL_QUEUED_UPDATES, MIN_SURFACE_UPDATE_INTERVAL_MS, RejectCode, StreamApplyResult,
    StreamEnvelopeV1, SurfaceStreamState,
};
use crate::validator::{
    RejectError, is_valid_identifier, validate_surface_str, validate_surface_value,
};
use serde_json::{Map, Value};
use std::collections::{HashMap, HashSet, VecDeque};

#[derive(Debug, Clone)]
struct QueuedFrame {
    surface_id: String,
    seq: i64,
    frame: Value,
}

fn apply_patch_ops(
    base_surface: &CanonicalUiSurfaceV1,
    ops: &[Value],
    new_revision: i64,
) -> Result<Value, RejectError> {
    let mut candidate = serde_json::to_value(base_surface)
        .map_err(|e| RejectError::new(RejectCode::INVALID_STREAM_PATCH, e.to_string()))?;
    let cand_obj = candidate.as_object_mut().ok_or_else(|| {
        RejectError::new(RejectCode::INVALID_STREAM_PATCH, "surface must be object")
    })?;
    cand_obj.insert("revision".to_string(), Value::Number(new_revision.into()));

    let mut nodes: Vec<Value> = cand_obj
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let rebuild_index = |nodes: &[Value]| -> HashMap<String, usize> {
        let mut idx_map = HashMap::with_capacity(nodes.len());
        for (idx, n) in nodes.iter().enumerate() {
            if let Some(id) = n
                .as_object()
                .and_then(|o| o.get("id"))
                .and_then(Value::as_str)
            {
                idx_map.insert(id.to_string(), idx);
            }
        }
        idx_map
    };

    let mut node_index = rebuild_index(&nodes);

    for raw_op in ops {
        let op_obj = raw_op.as_object().ok_or_else(|| {
            RejectError::new(RejectCode::INVALID_STREAM_PATCH, "patch op must be object")
        })?;
        let op = op_obj.get("op").and_then(Value::as_str);
        match op {
            Some("replace_data_model") => {
                let dm = op_obj
                    .get("dataModel")
                    .and_then(Value::as_object)
                    .ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_STREAM_PATCH,
                            "replace_data_model requires object dataModel",
                        )
                    })?;
                cand_obj.insert("dataModel".to_string(), Value::Object(dm.clone()));
            }
            Some("set_fallback_text") => {
                let ft = op_obj
                    .get("fallbackText")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_STREAM_PATCH,
                            "set_fallback_text requires non-empty string",
                        )
                    })?;
                cand_obj.insert("fallbackText".to_string(), Value::String(ft.to_string()));
            }
            Some("update_node_props") => {
                let nid = op_obj.get("nodeId").and_then(Value::as_str);
                let props_patch = op_obj.get("props").and_then(Value::as_object);
                let (Some(nid), Some(props_patch)) = (nid, props_patch) else {
                    return Err(RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        "update_node_props requires valid nodeId and props",
                    ));
                };
                let Some(&idx) = node_index.get(nid) else {
                    return Err(RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        "update_node_props requires valid nodeId and props",
                    ));
                };
                let mut target_node = nodes[idx].as_object().cloned().unwrap_or_else(Map::new);
                let mut merged_props = target_node
                    .get("props")
                    .and_then(Value::as_object)
                    .cloned()
                    .unwrap_or_else(Map::new);
                for (k, v) in props_patch {
                    merged_props.insert(k.clone(), v.clone());
                }
                target_node.insert("props".to_string(), Value::Object(merged_props));
                nodes[idx] = Value::Object(target_node);
            }
            Some("replace_node") => {
                let new_node = op_obj
                    .get("node")
                    .and_then(Value::as_object)
                    .ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_STREAM_PATCH,
                            "replace_node requires node with id",
                        )
                    })?;
                let nid = new_node.get("id").and_then(Value::as_str).ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        "replace_node requires node with id",
                    )
                })?;
                let Some(&idx) = node_index.get(nid) else {
                    return Err(RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        format!("replace_node target missing: {nid}"),
                    ));
                };
                nodes[idx] = Value::Object(new_node.clone());
            }
            Some("upsert_node") => {
                let new_node = op_obj
                    .get("node")
                    .and_then(Value::as_object)
                    .ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_STREAM_PATCH,
                            "upsert_node requires node with id",
                        )
                    })?;
                let nid = new_node.get("id").and_then(Value::as_str).ok_or_else(|| {
                    RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        "upsert_node requires node with id",
                    )
                })?;
                if let Some(&idx) = node_index.get(nid) {
                    nodes[idx] = Value::Object(new_node.clone());
                } else {
                    node_index.insert(nid.to_string(), nodes.len());
                    nodes.push(Value::Object(new_node.clone()));
                }
            }
            Some("remove_node") => {
                let nid = op_obj
                    .get("nodeId")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        RejectError::new(
                            RejectCode::INVALID_STREAM_PATCH,
                            "remove_node target missing",
                        )
                    })?;
                if !node_index.contains_key(nid) {
                    return Err(RejectError::new(
                        RejectCode::INVALID_STREAM_PATCH,
                        format!("remove_node target missing: {nid}"),
                    ));
                }
                nodes.retain(|n| {
                    n.as_object()
                        .and_then(|o| o.get("id"))
                        .and_then(Value::as_str)
                        != Some(nid)
                });
                node_index = rebuild_index(&nodes);
            }
            _ => {
                return Err(RejectError::new(
                    RejectCode::INVALID_STREAM_PATCH,
                    format!("unknown patch op: {:?}", op),
                ));
            }
        }
    }

    cand_obj.insert("nodes".to_string(), Value::Array(nodes));
    Ok(candidate)
}

#[derive(Debug, Clone)]
pub struct SurfaceUpdateQueue {
    pub max_active_surfaces: usize,
    pub max_queued_updates: usize,
    pub max_aggregate_per_sec: usize,
    pub min_surface_interval_ms: u64,
    pub surfaces: HashMap<String, SurfaceStreamState>,
    queue: Vec<QueuedFrame>,
    global_apply_timestamps_ms: VecDeque<u64>,
    last_surface_apply_ms: HashMap<String, u64>,
    pub coalesced_count: usize,
}

impl Default for SurfaceUpdateQueue {
    fn default() -> Self {
        Self::new(
            MAX_ACTIVE_SURFACES,
            MAX_GLOBAL_QUEUED_UPDATES,
            MAX_AGGREGATE_UPDATES_PER_SEC,
            MIN_SURFACE_UPDATE_INTERVAL_MS,
        )
    }
}

impl SurfaceUpdateQueue {
    pub fn new(
        max_active_surfaces: usize,
        max_queued_updates: usize,
        max_aggregate_per_sec: usize,
        min_surface_interval_ms: u64,
    ) -> Self {
        Self {
            max_active_surfaces,
            max_queued_updates,
            max_aggregate_per_sec,
            min_surface_interval_ms,
            surfaces: HashMap::new(),
            queue: Vec::new(),
            global_apply_timestamps_ms: VecDeque::new(),
            last_surface_apply_ms: HashMap::new(),
            coalesced_count: 0,
        }
    }

    pub fn active_surface_count(&self) -> usize {
        self.surfaces.len()
    }

    pub fn queued_count(&self) -> usize {
        self.queue.len()
    }

    pub fn close_surface(&mut self, surface_id: &str) {
        self.surfaces.remove(surface_id);
        self.last_surface_apply_ms.remove(surface_id);
        self.queue.retain(|item| item.surface_id != surface_id);
    }

    pub fn get_last_valid_surface(&self, surface_id: &str) -> Option<&CanonicalUiSurfaceV1> {
        self.surfaces
            .get(surface_id)
            .and_then(|st| st.last_valid_surface.as_ref())
    }

    pub fn apply_envelope(&mut self, envelope: &StreamEnvelopeV1) -> StreamApplyResult {
        match serde_json::to_value(envelope) {
            Ok(v) => self.apply_frame(&v),
            Err(e) => StreamApplyResult {
                accepted: false,
                surface_id: String::new(),
                revision: None,
                last_seq: None,
                needs_resync: false,
                reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                message: Some(e.to_string()),
            },
        }
    }

    pub fn apply_frame(&mut self, frame_val: &Value) -> StreamApplyResult {
        let Some(frame) = frame_val.as_object() else {
            return StreamApplyResult {
                accepted: false,
                surface_id: String::new(),
                revision: None,
                last_seq: None,
                needs_resync: false,
                reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                message: Some("frame must be JSON object".to_string()),
            };
        };

        let Some(surface_id) = frame
            .get("surfaceId")
            .and_then(Value::as_str)
            .filter(|s| is_valid_identifier(s))
            .map(ToString::to_string)
        else {
            let raw_id = frame
                .get("surfaceId")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            return StreamApplyResult {
                accepted: false,
                surface_id: raw_id,
                revision: None,
                last_seq: None,
                needs_resync: false,
                reject_code: Some(RejectCode::INVALID_SURFACE_META),
                message: Some("invalid frame surfaceId".to_string()),
            };
        };

        let is_new = !self.surfaces.contains_key(&surface_id);
        if is_new && self.surfaces.len() >= self.max_active_surfaces {
            return StreamApplyResult {
                accepted: false,
                surface_id,
                revision: None,
                last_seq: None,
                needs_resync: false,
                reject_code: Some(RejectCode::MAX_ACTIVE_SURFACES_EXCEEDED),
                message: Some(format!(
                    "active surface count limit ({}) reached",
                    self.max_active_surfaces
                )),
            };
        }

        let state = self
            .surfaces
            .entry(surface_id.clone())
            .or_insert_with(|| SurfaceStreamState::new(surface_id.clone()));

        let seq = frame.get("seq").and_then(Value::as_i64);
        let Some(seq) = seq.filter(|&s| s >= 1) else {
            state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
            return StreamApplyResult {
                accepted: false,
                surface_id,
                revision: state.current_revision(),
                last_seq: state.last_seq,
                needs_resync: state.needs_resync,
                reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                message: Some("frame seq must be positive integer".to_string()),
            };
        };

        if let Some(last_seq) = state.last_seq
            && seq <= last_seq
        {
            state.last_error_code = Some(RejectCode::DUPLICATE_STREAM_SEQ);
            return StreamApplyResult {
                accepted: false,
                surface_id,
                revision: state.current_revision(),
                last_seq: state.last_seq,
                needs_resync: state.needs_resync,
                reject_code: Some(RejectCode::DUPLICATE_STREAM_SEQ),
                message: Some(format!("duplicate or stale seq {seq} <= {last_seq}")),
            };
        }

        let kind = frame.get("kind").and_then(Value::as_str);
        if kind == Some("snapshot") {
            let Some(raw_or_obj) = frame.get("surface").filter(|v| !v.is_null()) else {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: state.current_revision(),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("snapshot frame missing surface".to_string()),
                };
            };

            let res = if let Some(raw_str) = raw_or_obj.as_str() {
                validate_surface_str(raw_str)
            } else {
                validate_surface_value(raw_or_obj)
            };

            let Some(surface) = res.value.filter(|_| res.valid) else {
                state.last_error_code = res.reject_code;
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: state.current_revision(),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: res.reject_code,
                    message: res.message,
                };
            };

            if surface.surface_id != surface_id {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: state.current_revision(),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("snapshot surfaceId mismatch".to_string()),
                };
            }

            if let Some(frame_rev) = frame.get("revision").filter(|v| !v.is_null())
                && frame_rev.as_i64() != Some(surface.revision)
            {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: state.current_revision(),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("snapshot frame revision mismatch".to_string()),
                };
            }

            if let Some(cur_rev) = state.current_revision()
                && surface.revision < cur_rev
            {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: state.current_revision(),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("snapshot revision regression rejected".to_string()),
                };
            }

            let new_rev = surface.revision;
            state.last_valid_surface = Some(surface);
            state.last_seq = Some(seq);
            state.needs_resync = false;
            state.last_error_code = None;
            return StreamApplyResult {
                accepted: true,
                surface_id,
                revision: Some(new_rev),
                last_seq: state.last_seq,
                needs_resync: false,
                reject_code: None,
                message: None,
            };
        }

        if kind == Some("patch") {
            let (Some(last_valid), Some(last_seq), Some(cur_rev)) = (
                state.last_valid_surface.as_ref(),
                state.last_seq,
                state.current_revision(),
            ) else {
                state.needs_resync = true;
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: None,
                    last_seq: None,
                    needs_resync: true,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("patch received before initial snapshot".to_string()),
                };
            };

            if seq != last_seq + 1 {
                state.needs_resync = true;
                state.last_error_code = Some(RejectCode::OUT_OF_ORDER_STREAM_SEQ);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: Some(cur_rev),
                    last_seq: state.last_seq,
                    needs_resync: true,
                    reject_code: Some(RejectCode::OUT_OF_ORDER_STREAM_SEQ),
                    message: Some(format!(
                        "out-of-order patch seq {seq}; expected {}",
                        last_seq + 1
                    )),
                };
            }

            let base_rev = frame.get("baseRevision").and_then(Value::as_i64);
            if base_rev != Some(cur_rev) {
                state.last_error_code = Some(RejectCode::BASE_REVISION_MISMATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: Some(cur_rev),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::BASE_REVISION_MISMATCH),
                    message: Some(format!("baseRevision {:?} != current {cur_rev}", base_rev)),
                };
            }

            let Some(new_rev) = frame
                .get("revision")
                .and_then(Value::as_i64)
                .filter(|&r| r > cur_rev)
            else {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: Some(cur_rev),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("patch revision must strictly increase".to_string()),
                };
            };

            let Some(ops) = frame
                .get("ops")
                .and_then(Value::as_array)
                .filter(|o| !o.is_empty())
            else {
                state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: Some(cur_rev),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
                    message: Some("patch requires non-empty ops list".to_string()),
                };
            };

            let candidate = match apply_patch_ops(last_valid, ops, new_rev) {
                Ok(c) => c,
                Err(e) => {
                    state.last_error_code = Some(e.code);
                    return StreamApplyResult {
                        accepted: false,
                        surface_id,
                        revision: Some(cur_rev),
                        last_seq: state.last_seq,
                        needs_resync: state.needs_resync,
                        reject_code: Some(e.code),
                        message: Some(e.message),
                    };
                }
            };

            let res = validate_surface_value(&candidate);
            let Some(surface) = res.value.filter(|_| res.valid) else {
                state.last_error_code = res.reject_code;
                return StreamApplyResult {
                    accepted: false,
                    surface_id,
                    revision: Some(cur_rev),
                    last_seq: state.last_seq,
                    needs_resync: state.needs_resync,
                    reject_code: res.reject_code,
                    message: res.message,
                };
            };

            let accepted_rev = surface.revision;
            state.last_valid_surface = Some(surface);
            state.last_seq = Some(seq);
            state.needs_resync = false;
            state.last_error_code = None;
            return StreamApplyResult {
                accepted: true,
                surface_id,
                revision: Some(accepted_rev),
                last_seq: state.last_seq,
                needs_resync: false,
                reject_code: None,
                message: None,
            };
        }

        state.last_error_code = Some(RejectCode::INVALID_STREAM_PATCH);
        StreamApplyResult {
            accepted: false,
            surface_id,
            revision: state.current_revision(),
            last_seq: state.last_seq,
            needs_resync: state.needs_resync,
            reject_code: Some(RejectCode::INVALID_STREAM_PATCH),
            message: Some(format!("unknown stream frame kind: {:?}", kind)),
        }
    }

    pub fn enqueue(&mut self, frame_val: &Value) -> Result<(), RejectCode> {
        let Some(frame) = frame_val.as_object() else {
            return Err(RejectCode::INVALID_STREAM_PATCH);
        };
        let Some(surface_id) = frame
            .get("surfaceId")
            .and_then(Value::as_str)
            .filter(|s| is_valid_identifier(s))
        else {
            return Err(RejectCode::INVALID_SURFACE_META);
        };

        let mut known_surfaces: HashSet<&str> = self.surfaces.keys().map(String::as_str).collect();
        for item in &self.queue {
            known_surfaces.insert(item.surface_id.as_str());
        }
        if !known_surfaces.contains(surface_id) && known_surfaces.len() >= self.max_active_surfaces
        {
            return Err(RejectCode::MAX_ACTIVE_SURFACES_EXCEEDED);
        }

        let Some(seq) = frame.get("seq").and_then(Value::as_i64).filter(|&s| s >= 1) else {
            return Err(RejectCode::INVALID_STREAM_PATCH);
        };
        let kind = frame.get("kind").and_then(Value::as_str);
        if !matches!(kind, Some("snapshot" | "patch")) {
            return Err(RejectCode::INVALID_STREAM_PATCH);
        }

        if kind == Some("snapshot") {
            let before = self.queue.len();
            self.queue
                .retain(|item| !(item.surface_id == surface_id && item.seq < seq));
            let removed = before - self.queue.len();
            self.coalesced_count += removed;
        }

        if self.queue.len() >= self.max_queued_updates {
            return Err(RejectCode::QUEUE_OVERFLOW);
        }

        self.queue.push(QueuedFrame {
            surface_id: surface_id.to_string(),
            seq,
            frame: frame_val.clone(),
        });
        Ok(())
    }

    pub fn drain(&mut self, now_ms: u64) -> Vec<StreamApplyResult> {
        while let Some(&front) = self.global_apply_timestamps_ms.front() {
            if now_ms.saturating_sub(front) >= 1000 {
                self.global_apply_timestamps_ms.pop_front();
            } else {
                break;
            }
        }

        let pending = std::mem::take(&mut self.queue);
        let mut results = Vec::new();
        let mut remaining = Vec::new();

        for item in pending {
            if self.global_apply_timestamps_ms.len() >= self.max_aggregate_per_sec {
                remaining.push(item);
                continue;
            }
            if let Some(&last_ms) = self.last_surface_apply_ms.get(&item.surface_id)
                && now_ms.saturating_sub(last_ms) < self.min_surface_interval_ms
            {
                remaining.push(item);
                continue;
            }

            let res = self.apply_frame(&item.frame);
            results.push(res);
            self.global_apply_timestamps_ms.push_back(now_ms);
            self.last_surface_apply_ms.insert(item.surface_id, now_ms);
        }

        self.queue = remaining;
        results
    }
}
