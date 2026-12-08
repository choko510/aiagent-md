use client_ui_model::is_safe_binding_path;
use serde_json::{Map, Value};

pub fn resolve_binding<'a>(
    data_model: Option<&'a Map<String, Value>>,
    path: &str,
) -> Option<&'a Value> {
    if !is_safe_binding_path(path) {
        return None;
    }
    let mut cur_map = data_model?;
    let segments: Vec<&str> = path.split('.').collect();
    for (idx, seg) in segments.iter().enumerate() {
        let val = cur_map.get(*seg)?;
        if idx + 1 == segments.len() {
            return Some(val);
        }
        cur_map = val.as_object()?;
    }
    None
}

pub fn value_to_display_string(val: &Value) -> String {
    match val {
        Value::Null => String::new(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        Value::Array(_) | Value::Object(_) => "[structured]".to_string(),
    }
}
