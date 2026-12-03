// Step Functions (JSON 1.0) with an Amazon States Language interpreter.
// Parallel branches and Map items run concurrently (Map honours MaxConcurrency).
// A failing branch or item stops the rest. JSONPath supports $.a.b[0], [*], [-1], ['key'], and $$ context paths;
// filter expressions ?(...) are rejected. Task states honour TimeoutSeconds (default 60s) and heartbeats,
// and .waitForTaskToken integrations pause until SendTaskSuccess/Failure (see Sfn.waiting). ponytail: no JSONata, no
// GetActivityTask workers resolve activity tasks. EXPRESS machines run StartSyncExecution inline; .sync and
// .waitForTaskToken are refused in EXPRESS definitions (AWS behaviour). ponytail: no JSONata, waiting task tokens
// (including queued activity tasks) are memory-only and lost on restart.
use crate::{b64, epoch, err, need, unb64, ApiErr, App, ACCOUNT, REGION};
use md5::Md5;
use rand::Rng;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256, Sha384, Sha512};
use std::{collections::{BTreeMap, BTreeSet}, future::Future, pin::Pin, sync::Arc, time::Duration};

struct Machine {
    name: String,
    def: String,
    role: String,
    ty: String,
    created: f64,
}
struct Exec {
    machine: String,
    name: String,
    status: &'static str,
    start: f64,
    stop: Option<f64>,
    input: Value,
    output: Option<Value>,
    error: Option<(String, String)>,
    history: Vec<Value>,
}
struct MapRun {
    execution_arn: String,
    state_machine_arn: String,
    status: &'static str,
    start: f64,
    stop: Option<f64>,
    max_concurrency: u64,
    tolerated_failure_percentage: f64,
    tolerated_failure_count: u64,
    pending: u64,
    running: u64,
    succeeded: u64,
    failed: u64,
    total: u64,
    results_written: u64,
}

#[derive(Default)]
pub struct Sfn {
    machines: BTreeMap<String, Machine>,
    execs: BTreeMap<String, Exec>,
    map_runs: Vec<(String, MapRun)>,
    // Task tokens paused at a .waitForTaskToken integration. ponytail: memory only,
    // a restart forgets them (the paired executions fail with States.Timeout at their deadline).
    waiting: BTreeMap<String, Wait>,
    // Tokens already resolved/timed out, so late SendTask* gets TaskTimedOut. Capped at 4096.
    done: BTreeSet<String>,
    // Activities and their queued tasks (token, input) waiting for a GetActivityTask worker.
    // ponytail: the queue rides the same memory-only waiting map, so a restart drops it.
    activities: BTreeMap<String, Activity>,
}

struct Activity {
    name: String,
    created: f64,
    desc: String,
    queue: Vec<(String, Value)>,
}

fn activity_arn(n: &str) -> String {
    format!("arn:aws:states:{}:{ACCOUNT}:activity:{n}", *REGION)
}

// EXPRESS machines may not use .sync or .waitForTaskToken integrations (AWS behaviour). The check walks
// every Resource field, including nested Parallel/Map states.
fn express_forbidden(def: &str) -> Option<String> {
    fn walk(v: &Value, out: &mut Option<String>) {
        if let Some(o) = v.as_object() {
            for (k, x) in o {
                if k == "Resource" {
                    if let Some(r) = x.as_str() {
                        // .sync and .waitForTaskToken need callback tokens; activities park a worker —
                        // both would block an Express sync request (AWS rejects them too).
                        if r.ends_with(".sync") || r.ends_with(".waitForTaskToken") || r.contains(":activity:") {
                            *out = Some(r.to_string());
                        }
                    }
                }
                walk(x, out);
            }
        } else if let Some(a) = v.as_array() {
            for x in a {
                walk(x, out);
            }
        }
    }
    let mut out = None;
    walk(&serde_json::from_str::<Value>(def).unwrap_or_default(), &mut out);
    out
}

fn is_distributed_map(st: &Value) -> bool {
    st["ItemProcessor"]["ProcessorConfig"]["Mode"].as_str() == Some("DISTRIBUTED")
}

// Validate Map states recursively (including inside Parallel Branches and nested ItemProcessors).
fn validate_map_def(v: &Value) -> Result<(), ApiErr> {
    if let Some(states) = v["States"].as_object() {
        for (name, st) in states {
            if st["Type"].as_str() == Some("Map") {
                let dist = is_distributed_map(st);
                if st.get("ItemBatcher").is_some() {
                    if dist {
                        return Err(err("InvalidDefinition", "ItemBatcher is not supported locally"));
                    }
                    return Err(err("InvalidDefinition", format!("Map state '{name}' uses ItemBatcher without DISTRIBUTED mode")));
                }
                if !dist {
                    for f in ["ItemReader", "ResultWriter", "ToleratedFailurePercentage", "ToleratedFailureCount"] {
                        if st.get(f).is_some() {
                            return Err(err("InvalidDefinition", format!("Map state '{name}' uses {f} without DISTRIBUTED mode")));
                        }
                    }
                }
                if let Some(ip) = st.get("ItemProcessor").or(st.get("Iterator")) {
                    validate_map_def(ip)?;
                }
            } else if st["Type"].as_str() == Some("Parallel") {
                for b in st["Branches"].as_array().into_iter().flatten() {
                    validate_map_def(b)?;
                }
            }
        }
    }
    Ok(())
}

// Failure threshold rule: (ToleratedFailureCount set && F > count) || (ToleratedFailurePercentage set && F*100 > pct*N) || (neither set && F > 0).
// ponytail: AWS aborts remaining items immediately once the threshold is exceeded; locally all items run to completion.
fn exceeds_failure_threshold(failed: usize, total: usize, count: Option<u64>, pct: Option<f64>) -> bool {
    let over_count = count.is_some_and(|c| (failed as u64) > c);
    let over_pct = pct.is_some_and(|p| (failed as f64) * 100.0 > p * (total as f64));
    let default_fail = count.is_none() && pct.is_none() && failed > 0;
    over_count || over_pct || default_fail
}

fn parse_csv_rows(src: &str) -> Result<Vec<Vec<String>>, Fail> {
    let mut rows: Vec<Vec<String>> = Vec::new();
    let mut row: Vec<String> = Vec::new();
    let mut field = String::new();
    let mut in_quotes = false;
    let mut field_started = false;
    let mut chars = src.chars().peekable();
    while let Some(c) = chars.next() {
        if in_quotes {
            if c == '"' {
                if chars.peek() == Some(&'"') {
                    chars.next();
                    field.push('"');
                } else {
                    in_quotes = false;
                }
            } else {
                field.push(c);
            }
        } else {
            match c {
                '"' if !field_started => {
                    in_quotes = true;
                    field_started = true;
                }
                ',' => {
                    row.push(std::mem::take(&mut field));
                    field_started = false;
                }
                '\r' => {
                    if chars.peek() == Some(&'\n') {
                        chars.next();
                    }
                    row.push(std::mem::take(&mut field));
                    rows.push(std::mem::take(&mut row));
                    field_started = false;
                }
                '\n' => {
                    row.push(std::mem::take(&mut field));
                    rows.push(std::mem::take(&mut row));
                    field_started = false;
                }
                _ => {
                    field.push(c);
                    field_started = true;
                }
            }
        }
    }
    if in_quotes {
        return Err(fail("States.ItemReaderFailed", "Unterminated quoted field in CSV"));
    }
    if field_started || !row.is_empty() {
        row.push(field);
        rows.push(row);
    }
    Ok(rows)
}

fn parse_csv(src: &str, given_headers: Option<&[String]>) -> Result<Vec<Value>, Fail> {
    let mut rows = parse_csv_rows(src)?;
    while rows.last().is_some_and(|r| r.len() == 1 && r[0].is_empty()) {
        rows.pop();
    }
    let (headers, data_rows): (Vec<String>, &[Vec<String>]) = match given_headers {
        Some(h) => {
            if h.is_empty() {
                return Err(fail("States.ItemReaderFailed", "CSVHeaders must be non-empty when CSVHeaderLocation is GIVEN"));
            }
            (h.to_vec(), &rows[..])
        }
        None => {
            if rows.is_empty() {
                return Ok(vec![]);
            }
            (rows[0].clone(), &rows[1..])
        }
    };
    let mut out = Vec::with_capacity(data_rows.len());
    for (idx, r) in data_rows.iter().enumerate() {
        if r.len() != headers.len() {
            return Err(fail(
                "States.ItemReaderFailed",
                format!("CSV row {} has {} fields, expected {}", idx + 1, r.len(), headers.len()),
            ));
        }
        let mut obj = Map::new();
        for (h, v) in headers.iter().zip(r.iter()) {
            obj.insert(h.clone(), Value::String(v.clone()));
        }
        out.push(Value::Object(obj));
    }
    Ok(out)
}

fn read_items(app: &App, reader: &Value, eff: &Value, ctx: &Value) -> Result<Vec<Value>, Fail> {
    let res = reader["Resource"].as_str().unwrap_or("");
    let p = match reader.get("Parameters") {
        Some(pp) => template(pp, eff, ctx)?,
        None => json!({}),
    };
    let cfg = &reader["ReaderConfig"];
    let mut items = match res {
        "arn:aws:states:::s3:getObject" => {
            let bucket = p["Bucket"].as_str().ok_or_else(|| fail("States.ItemReaderFailed", "ItemReader Parameters.Bucket is required"))?;
            let key = p["Key"].as_str().ok_or_else(|| fail("States.ItemReaderFailed", "ItemReader Parameters.Key is required"))?;
            let bytes = app.s3.lock().unwrap().object(bucket, key)
                .ok_or_else(|| fail("States.ItemReaderFailed", format!("S3 object not found: s3://{bucket}/{key}")))?;
            match cfg["InputType"].as_str().unwrap_or("") {
                "JSON" => {
                    let v: Value = serde_json::from_slice(&bytes)
                        .map_err(|e| fail("States.ItemReaderFailed", format!("Invalid JSON in s3://{bucket}/{key}: {e}")))?;
                    v.as_array().cloned()
                        .ok_or_else(|| fail("States.ItemReaderFailed", format!("JSON in s3://{bucket}/{key} must be an array")))?
                }
                "CSV" => {
                    let text = std::str::from_utf8(&bytes)
                        .map_err(|e| fail("States.ItemReaderFailed", format!("Invalid UTF-8 in s3://{bucket}/{key}: {e}")))?;
                    match cfg["CSVHeaderLocation"].as_str().unwrap_or("FIRST_ROW") {
                        "FIRST_ROW" => parse_csv(text, None)?,
                        "GIVEN" => {
                            let hdrs: Vec<String> = cfg["CSVHeaders"].as_array()
                                .ok_or_else(|| fail("States.ItemReaderFailed", "CSVHeaders array is required for CSVHeaderLocation GIVEN"))?
                                .iter()
                                .map(|v| v.as_str().map(String::from).ok_or_else(|| fail("States.ItemReaderFailed", "CSVHeaders entries must be strings")))
                                .collect::<Result<_, _>>()?;
                            parse_csv(text, Some(&hdrs))?
                        }
                        other => return Err(fail("States.ItemReaderFailed", format!("Unsupported CSVHeaderLocation '{other}'"))),
                    }
                }
                other => return Err(fail("States.ItemReaderFailed", format!("Unsupported InputType '{other}'"))),
            }
        }
        "arn:aws:states:::s3:listObjectsV2" => {
            let bucket = p["Bucket"].as_str().ok_or_else(|| fail("States.ItemReaderFailed", "ItemReader Parameters.Bucket is required"))?;
            let prefix = p["Prefix"].as_str().unwrap_or("");
            let list = app.s3.lock().unwrap().list(bucket, prefix)
                .ok_or_else(|| fail("States.ItemReaderFailed", format!("S3 bucket not found: s3://{bucket}/{prefix}")))?;
            list.into_iter().map(|(k, sz, etag, lm)| json!({
                "Key": k, "Size": sz, "Etag": etag, "LastModified": lm, "StorageClass": "STANDARD"
            })).collect()
        }
        _ => return Err(fail("States.Runtime", format!("ItemReader resource '{res}' is not supported"))),
    };
    if let Some(max) = cfg["MaxItems"].as_u64().filter(|n| *n > 0) {
        items.truncate(max as usize);
    }
    Ok(items)
}

fn wait_secs(st: &Value, eff: &Value, ctx: &Value) -> Result<f64, Fail> {
    if let Some(v) = st.get("Seconds") {
        let s = v.as_f64().ok_or_else(|| fail("States.Runtime", "Wait Seconds must be a number"))?;
        if !s.is_finite() || s < 0.0 {
            return Err(fail("States.Runtime", "Wait Seconds must be non-negative"));
        }
        return Ok(s);
    }
    if let Some(p) = st.get("SecondsPath") {
        let path = p.as_str().ok_or_else(|| fail("States.Runtime", "Wait SecondsPath must be a string"))?;
        let val = jget_ctx_res(eff, ctx, path)?.ok_or_else(|| fail("States.Runtime", format!("Wait SecondsPath '{path}' not found")))?;
        let s = val.as_f64().ok_or_else(|| fail("States.Runtime", format!("Wait SecondsPath '{path}' did not select a number")))?;
        if !s.is_finite() || s < 0.0 {
            return Err(fail("States.Runtime", format!("Wait SecondsPath '{path}' must be non-negative")));
        }
        return Ok(s);
    }
    if let Some(v) = st.get("Timestamp") {
        let ts = v.as_str().ok_or_else(|| fail("States.Runtime", "Wait Timestamp must be a string"))?;
        let dt = chrono::DateTime::parse_from_rfc3339(ts)
            .map_err(|e| fail("States.Runtime", format!("Invalid Wait Timestamp '{ts}': {e}")))?;
        return Ok(((dt.timestamp_millis() - crate::now_ms()) as f64 / 1000.0).max(0.0));
    }
    if let Some(p) = st.get("TimestampPath") {
        let path = p.as_str().ok_or_else(|| fail("States.Runtime", "Wait TimestampPath must be a string"))?;
        let val = jget_ctx_res(eff, ctx, path)?.ok_or_else(|| fail("States.Runtime", format!("Wait TimestampPath '{path}' not found")))?;
        let ts = val.as_str().ok_or_else(|| fail("States.Runtime", format!("Wait TimestampPath '{path}' did not select a string")))?;
        let dt = chrono::DateTime::parse_from_rfc3339(ts)
            .map_err(|e| fail("States.Runtime", format!("Invalid Wait TimestampPath value '{ts}': {e}")))?;
        return Ok(((dt.timestamp_millis() - crate::now_ms()) as f64 / 1000.0).max(0.0));
    }
    Err(fail("States.Runtime", "Wait state requires Seconds, SecondsPath, Timestamp, or TimestampPath"))
}

enum TaskOutcome {
    Ok(Value),
    Err(String, String),
}

struct Wait {
    exec: String,
    deadline: i64,                 // epoch ms
    hb_interval: Option<u64>,      // HeartbeatSeconds in ms
    heartbeat: Option<i64>,        // next heartbeat deadline, epoch ms
    tx: tokio::sync::mpsc::UnboundedSender<TaskOutcome>,
}

type Fail = (String, String); // (error, cause)
fn fail(e: &str, c: impl Into<String>) -> Fail {
    (e.to_string(), c.into())
}

fn machine_arn(n: &str) -> String {
    format!("arn:aws:states:{}:{ACCOUNT}:stateMachine:{n}", *REGION)
}
fn not_found(kind: &str, a: &str) -> ApiErr {
    err(&format!("{kind}DoesNotExist"), format!("{kind} Does Not Exist: '{a}'"))
}

// ---------- JSONPath / templates ----------

#[derive(Debug)]
enum Seg {
    Key(String),
    Idx(isize),
    Wild,
}

fn parse_jpath(path: &str) -> Result<Vec<Seg>, Fail> {
    let rest = path.strip_prefix('$').ok_or_else(|| fail("States.Runtime", format!("Invalid JSONPath '{path}'")))?;
    let mut segs = Vec::new();
    let b = rest.as_bytes();
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'.' => {
                i += 1;
                if i < b.len() && b[i] == b'.' {
                    return Err(fail("States.Runtime", format!("Recursive descent '..' is not supported in '{path}'")));
                }
                let start = i;
                while i < b.len() && b[i] != b'.' && b[i] != b'[' {
                    i += 1;
                }
                if i == start {
                    return Err(fail("States.Runtime", format!("Empty segment in JSONPath '{path}'")));
                }
                let key = &rest[start..i];
                if key == "*" {
                    segs.push(Seg::Wild);
                } else {
                    segs.push(Seg::Key(key.to_string()));
                }
            }
            b'[' => {
                i += 1;
                if i >= b.len() {
                    return Err(fail("States.Runtime", format!("Unclosed '[' in JSONPath '{path}'")));
                }
                if rest[i..].starts_with("?(") {
                    return Err(fail("States.Runtime", format!("JSONPath filter expressions ?(...) are not supported: '{path}'")));
                }
                if b[i] == b'\'' || b[i] == b'"' {
                    let q = b[i];
                    i += 1;
                    let mut key = String::new();
                    while i < b.len() && b[i] != q {
                        if b[i] == b'\\' && i + 1 < b.len() {
                            i += 1;
                        }
                        key.push(b[i] as char);
                        i += 1;
                    }
                    if i >= b.len() || b[i] != q || i + 1 >= b.len() || b[i + 1] != b']' {
                        return Err(fail("States.Runtime", format!("Malformed quoted key in JSONPath '{path}'")));
                    }
                    i += 2;
                    segs.push(Seg::Key(key));
                } else {
                    let start = i;
                    while i < b.len() && b[i] != b']' {
                        i += 1;
                    }
                    if i >= b.len() {
                        return Err(fail("States.Runtime", format!("Unclosed '[' in JSONPath '{path}'")));
                    }
                    let inner = rest[start..i].trim();
                    i += 1;
                    if inner == "*" {
                        segs.push(Seg::Wild);
                    } else if let Ok(idx) = inner.parse::<isize>() {
                        segs.push(Seg::Idx(idx));
                    } else {
                        return Err(fail("States.Runtime", format!("Unsupported bracket expression '[{inner}]' in '{path}'")));
                    }
                }
            }
            _ => return Err(fail("States.Runtime", format!("Invalid JSONPath '{path}'"))),
        }
    }
    Ok(segs)
}

fn eval_segs(v: &Value, segs: &[Seg]) -> Option<Value> {
    let Some((first, tail)) = segs.split_first() else {
        return Some(v.clone());
    };
    match first {
        Seg::Key(k) => eval_segs(v.get(k)?, tail),
        Seg::Idx(idx) => {
            let arr = v.as_array()?;
            let pos = if *idx < 0 { arr.len().checked_add_signed(*idx)? } else { *idx as usize };
            eval_segs(arr.get(pos)?, tail)
        }
        Seg::Wild => match v {
            Value::Array(arr) => Some(Value::Array(arr.iter().filter_map(|el| eval_segs(el, tail)).collect())),
            Value::Object(map) => Some(Value::Array(map.values().filter_map(|el| eval_segs(el, tail)).collect())),
            _ => None,
        },
    }
}

fn jget_res(v: &Value, path: &str) -> Result<Option<Value>, Fail> {
    if path == "$" {
        return Ok(Some(v.clone()));
    }
    let segs = parse_jpath(path)?;
    Ok(eval_segs(v, &segs))
}

#[cfg(test)]
pub fn jget(v: &Value, path: &str) -> Option<Value> {
    jget_res(v, path).ok().flatten()
}

fn jget_ctx_res(input: &Value, ctx: &Value, path: &str) -> Result<Option<Value>, Fail> {
    if let Some(rest) = path.strip_prefix("$$") {
        jget_res(ctx, &format!("${rest}"))
    } else {
        jget_res(input, path)
    }
}

fn jset(mut target: Value, path: &str, val: Value) -> Value {
    let Some(p) = path.strip_prefix("$.") else { return val };
    let keys: Vec<&str> = p.split('.').collect();
    if !target.is_object() {
        target = json!({});
    }
    let mut cur = &mut target;
    for k in &keys[..keys.len() - 1] {
        if !cur[*k].is_object() {
            cur[*k] = json!({});
        }
        cur = &mut cur[*k];
    }
    cur[keys[keys.len() - 1]] = val;
    target
}

// Split intrinsic arguments on commas outside quotes, parentheses, and brackets.
fn args(s: &str) -> Vec<String> {
    let (mut out, mut cur, mut quoted, mut esc, mut depth) = (vec![], String::new(), false, false, 0i32);
    for c in s.chars() {
        if esc {
            cur.push(c);
            esc = false;
            continue;
        }
        match c {
            '\\' if quoted => {
                cur.push(c);
                esc = true;
                continue;
            }
            '\'' => quoted = !quoted,
            '(' | '[' if !quoted => depth += 1,
            ')' | ']' if !quoted => depth -= 1,
            ',' if !quoted && depth == 0 => {
                out.push(cur.trim().to_string());
                cur.clear();
                continue;
            }
            _ => {}
        }
        cur.push(c);
    }
    if !cur.trim().is_empty() {
        out.push(cur.trim().to_string());
    }
    out
}

fn value_of(expr: &str, input: &Value, ctx: &Value) -> Result<Value, Fail> {
    let e = expr.trim();
    if let Some(s) = e.strip_prefix('\'').and_then(|s| s.strip_suffix('\'')) {
        return Ok(Value::String(s.replace("\\'", "'")));
    }
    if let Some(rest) = e.strip_prefix("$$") {
        return jget_res(ctx, &format!("${rest}"))?.ok_or_else(|| fail("States.Runtime", format!("Context path {e} not found")));
    }
    if e.starts_with('$') {
        return jget_res(input, e)?.ok_or_else(|| fail("States.Runtime", format!("The JSONPath '{e}' could not be found in the input")));
    }
    if e.starts_with("States.") {
        return intrinsic(e, input, ctx);
    }
    serde_json::from_str(e).map_err(|_| fail("States.Runtime", format!("Invalid argument {e}")))
}

fn merge_obj(a: &Map<String, Value>, b: &Map<String, Value>, deep: bool) -> Map<String, Value> {
    let mut out = a.clone();
    for (k, v) in b {
        if deep {
            if let (Some(Value::Object(oa)), Value::Object(ob)) = (out.get(k), v) {
                out.insert(k.clone(), Value::Object(merge_obj(oa, ob, true)));
                continue;
            }
        }
        out.insert(k.clone(), v.clone());
    }
    out
}

fn as_i64(v: Option<&Value>, label: &str) -> Result<i64, Fail> {
    let v = v.ok_or_else(|| fail("States.Runtime", format!("Missing integer argument: {label}")))?;
    v.as_i64()
        .or_else(|| v.as_f64().map(|f| f.round() as i64))
        .ok_or_else(|| fail("States.Runtime", format!("Expected integer for {label}")))
}

fn as_arr<'a>(v: Option<&'a Value>, name: &str) -> Result<&'a Vec<Value>, Fail> {
    v.and_then(Value::as_array).ok_or_else(|| fail("States.Runtime", format!("{name} requires an array argument")))
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

// States.Hash: MD5/SHA-1 use hand-rolled implementations in sigv4 (no extra crates); other algorithms return States.Runtime.
fn intrinsic(e: &str, input: &Value, ctx: &Value) -> Result<Value, Fail> {
    let (name, rest) = e.split_once('(').ok_or_else(|| fail("States.Runtime", format!("Bad intrinsic {e}")))?;
    let a: Vec<Value> = args(rest.strip_suffix(')').unwrap_or(rest)).iter().map(|x| value_of(x, input, ctx)).collect::<Result<_, _>>()?;
    let text = |v: &Value| v.as_str().map_or(v.to_string(), String::from);
    Ok(match name {
        "States.Format" => {
            let tpl = a.first().map(text).unwrap_or_default();
            let mut parts = tpl.split("{}");
            let mut out = parts.next().unwrap_or("").to_string();
            for (p, v) in parts.zip(a.iter().skip(1)) {
                out += &text(v);
                out += p;
            }
            Value::String(out)
        }
        "States.StringToJson" => serde_json::from_str(&a.first().map(text).unwrap_or_default()).map_err(|e| fail("States.Runtime", e.to_string()))?,
        "States.JsonToString" => Value::String(a.first().cloned().unwrap_or_default().to_string()),
        "States.Array" => Value::Array(a),
        "States.ArrayPartition" => {
            let arr = as_arr(a.first(), name)?;
            let sz = as_i64(a.get(1), "chunkSize")?;
            if sz <= 0 {
                return Err(fail("States.Runtime", "States.ArrayPartition chunkSize must be a positive integer"));
            }
            Value::Array(arr.chunks(sz as usize).map(|c| Value::Array(c.to_vec())).collect())
        }
        "States.ArrayContains" => {
            let arr = as_arr(a.first(), name)?;
            let needle = a.get(1).ok_or_else(|| fail("States.Runtime", "States.ArrayContains requires 2 arguments"))?;
            Value::Bool(arr.iter().any(|x| x == needle))
        }
        "States.ArrayRange" => {
            let (start, end, step) = (as_i64(a.first(), "start")?, as_i64(a.get(1), "end")?, as_i64(a.get(2), "step")?);
            if step == 0 {
                return Err(fail("States.Runtime", "States.ArrayRange step must not be 0"));
            }
            let mut out = Vec::new();
            let mut cur = start;
            while (step > 0 && cur <= end) || (step < 0 && cur >= end) {
                if out.len() >= 1000 {
                    return Err(fail("States.Runtime", "States.ArrayRange exceeds 1000 elements"));
                }
                out.push(json!(cur));
                cur = match cur.checked_add(step) { Some(n) => n, None => break };
            }
            Value::Array(out)
        }
        "States.ArrayGetItem" => {
            let arr = as_arr(a.first(), name)?;
            let idx = as_i64(a.get(1), "index")?;
            if idx < 0 || (idx as usize) >= arr.len() {
                return Err(fail("States.Runtime", format!("States.ArrayGetItem index {idx} out of range")));
            }
            arr[idx as usize].clone()
        }
        "States.ArrayLength" => json!(as_arr(a.first(), name)?.len()),
        "States.ArrayUnique" => {
            let arr = as_arr(a.first(), name)?;
            let mut out = Vec::new();
            for item in arr {
                if !out.contains(item) {
                    out.push(item.clone());
                }
            }
            Value::Array(out)
        }
        "States.Base64Encode" => {
            let s = a.first().and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.Base64Encode requires a string"))?;
            Value::String(b64(s.as_bytes()))
        }
        "States.Base64Decode" => {
            let s = a.first().and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.Base64Decode requires a string"))?;
            let bytes = unb64(s).ok_or_else(|| fail("States.Runtime", "States.Base64Decode invalid base64"))?;
            Value::String(String::from_utf8(bytes).map_err(|e| fail("States.Runtime", format!("States.Base64Decode invalid UTF-8: {e}")))?)
        }
        "States.Hash" => {
            let data = a.first().and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.Hash data must be a string"))?;
            let algo = a.get(1).and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.Hash algorithm must be a string"))?;
            let digest = match algo {
                "MD5" => hex_lower(&Md5::digest(data.as_bytes())),
                "SHA-1" => crate::sigv4::sha1(data.as_bytes()).iter().map(|b| format!("{b:02x}")).collect::<String>(),
                "SHA-256" => hex_lower(&Sha256::digest(data.as_bytes())),
                "SHA-384" => hex_lower(&Sha384::digest(data.as_bytes())),
                "SHA-512" => hex_lower(&Sha512::digest(data.as_bytes())),
                _ => return Err(fail("States.Runtime", format!("Unsupported hash algorithm {algo}"))),
            };
            Value::String(digest)
        }
        "States.StringSplit" => {
            let s = a.first().and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.StringSplit requires a string"))?;
            let delim = a.get(1).and_then(Value::as_str).ok_or_else(|| fail("States.Runtime", "States.StringSplit requires a delimiter string"))?;
            let parts: Vec<Value> = if delim.is_empty() {
                s.split_whitespace().map(|p| Value::String(p.into())).collect()
            } else {
                s.split(|c: char| delim.contains(c)).filter(|p| !p.is_empty()).map(|p| Value::String(p.into())).collect()
            };
            Value::Array(parts)
        }
        "States.JsonMerge" => {
            let o1 = a.first().and_then(Value::as_object).ok_or_else(|| fail("States.Runtime", "States.JsonMerge first argument must be an object"))?;
            let o2 = a.get(1).and_then(Value::as_object).ok_or_else(|| fail("States.Runtime", "States.JsonMerge second argument must be an object"))?;
            let deep = a.get(2).and_then(Value::as_bool).ok_or_else(|| fail("States.Runtime", "States.JsonMerge third argument must be a boolean"))?;
            Value::Object(merge_obj(o1, o2, deep))
        }
        "States.MathRandom" => {
            let (start, end) = (as_i64(a.first(), "start")?, as_i64(a.get(1), "end")?);
            if start >= end {
                return Err(fail("States.Runtime", "States.MathRandom start must be less than end"));
            }
            let span = (end - start) as u64;
            let n = if let Some(seed) = a.get(2) {
                let s = as_i64(Some(seed), "seed")? as u64;
                // Deterministic LCG step when an explicit seed is supplied.
                let mixed = s.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407) >> 17;
                start + (mixed % span) as i64
            } else {
                rand::thread_rng().gen_range(start..end)
            };
            json!(n)
        }
        "States.UUID" => Value::String(uuid::Uuid::new_v4().to_string()),
        "States.MathAdd" => {
            let sum: f64 = a.iter().filter_map(Value::as_f64).sum();
            if sum.fract() == 0.0 && a.iter().all(|v| v.is_i64()) { json!(sum as i64) } else { json!(sum) }
        }
        _ => return Err(fail("States.Runtime", format!("Unsupported intrinsic {name}"))),
    })
}

// Parameters / ResultSelector / ItemSelector: "key.$" fields are paths or intrinsics.
fn template(t: &Value, input: &Value, ctx: &Value) -> Result<Value, Fail> {
    Ok(match t {
        Value::Object(m) => {
            let mut out = Map::new();
            for (k, v) in m {
                match k.strip_suffix(".$") {
                    Some(k2) => out.insert(k2.into(), value_of(v.as_str().unwrap_or(""), input, ctx)?),
                    None => out.insert(k.clone(), template(v, input, ctx)?),
                };
            }
            Value::Object(out)
        }
        Value::Array(a) => Value::Array(a.iter().map(|x| template(x, input, ctx)).collect::<Result<_, _>>()?),
        other => other.clone(),
    })
}

fn path_or(v: &Value, ctx: &Value, p: &Value) -> Result<Value, Fail> {
    match p {
        Value::Null => Ok(json!({})), // explicit null discards
        Value::String(s) => jget_ctx_res(v, ctx, s)?.ok_or_else(|| fail("States.Runtime", format!("Invalid path '{s}'"))),
        _ => Ok(v.clone()),
    }
}

// ---------- Choice ----------

fn choice_ok(rule: &Value, input: &Value, ctx: &Value) -> bool {
    if let Some(a) = rule["And"].as_array() {
        return a.iter().all(|r| choice_ok(r, input, ctx));
    }
    if let Some(a) = rule["Or"].as_array() {
        return a.iter().any(|r| choice_ok(r, input, ctx));
    }
    if rule.get("Not").is_some() {
        return !choice_ok(&rule["Not"], input, ctx);
    }
    let var = rule["Variable"].as_str().and_then(|p| jget_ctx_res(input, ctx, p).ok().flatten());
    rule.as_object().into_iter().flatten().filter(|(k, _)| *k != "Variable" && *k != "Next").all(|(k, want)| {
        let (op, want) = match k.strip_suffix("Path") {
            Some(op) if k != "IsPresent" => (op, want.as_str().and_then(|p| jget_ctx_res(input, ctx, p).ok().flatten()).unwrap_or(Value::Null)),
            _ => (k.as_str(), want.clone()),
        };
        match op {
            "IsPresent" => want.as_bool() == Some(var.is_some()),
            "IsNull" => want.as_bool() == Some(var == Some(Value::Null)),
            "IsNumeric" => want.as_bool() == Some(var.as_ref().is_some_and(Value::is_number)),
            "IsString" => want.as_bool() == Some(var.as_ref().is_some_and(Value::is_string)),
            "IsBoolean" => want.as_bool() == Some(var.as_ref().is_some_and(Value::is_boolean)),
            "BooleanEquals" => var.as_ref().and_then(Value::as_bool).is_some_and(|b| Some(b) == want.as_bool()),
            "StringMatches" => matches!((var.as_ref().and_then(Value::as_str), want.as_str()), (Some(v), Some(w)) if crate::iam::glob(w, v, false)),
            _ => {
                let ord = if op.starts_with("Numeric") {
                    var.as_ref().and_then(Value::as_f64).zip(want.as_f64()).and_then(|(a, b)| a.partial_cmp(&b))
                } else {
                    var.as_ref().and_then(Value::as_str).zip(want.as_str()).map(|(a, b)| a.cmp(b))
                };
                let Some(o) = ord else { return false };
                use std::cmp::Ordering::*;
                match op.trim_start_matches("Numeric").trim_start_matches("String").trim_start_matches("Timestamp") {
                    "Equals" => o == Equal,
                    "LessThan" => o == Less,
                    "GreaterThan" => o == Greater,
                    "LessThanEquals" => o != Greater,
                    "GreaterThanEquals" => o != Less,
                    _ => false,
                }
            }
        }
    })
}

fn error_matches(list: &Value, e: &str) -> bool {
    crate::iam::strs(list).iter().any(|x| x == "States.ALL" || x == e || (x == "States.TaskFailed" && !e.starts_with("States.")))
}

// ---------- tasks ----------

// Pause the execution until SendTaskSuccess/Failure resolves the token, a heartbeat is missed or TimeoutSeconds passes.
async fn wait_task(app: &Arc<App>, exec: &str, state: &str, token: &str, st: &Value) -> Result<Value, Fail> {
    let timeout_ms = st["TimeoutSeconds"].as_u64().unwrap_or(60).clamp(1, u64::MAX / 2) * 1000;
    let hb_interval = st["HeartbeatSeconds"].as_u64().filter(|s| *s > 0).map(|s| s * 1000);
    let deadline = crate::now_ms() + timeout_ms as i64;
    let heartbeat = hb_interval.map(|h| crate::now_ms() + h as i64);
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
    app.sfn.lock().unwrap().waiting.insert(token.to_string(), Wait { exec: exec.into(), deadline, hb_interval, heartbeat, tx });
    loop {
        let wake = {
            let s = app.sfn.lock().unwrap();
            let Some(w) = s.waiting.get(token) else { return Err(fail("States.Timeout", "task token was resolved while waiting")) };
            w.heartbeat.unwrap_or(w.deadline).min(w.deadline)
        };
        let sleep_ms = (wake - crate::now_ms()).max(1) as u64;
        tokio::select! {
            out = rx.recv() => {
                let _ = app.sfn.lock().unwrap().waiting.remove(token);
                return match out {
                    Some(TaskOutcome::Ok(v)) => Ok(v),
                    Some(TaskOutcome::Err(e, c)) => Err((e, c)),
                    None => Err(fail("States.Timeout", format!("State {state} timed out"))),
                };
            }
            _ = tokio::time::sleep(Duration::from_millis(sleep_ms)) => {
                let n = crate::now_ms();
                let mut s = app.sfn.lock().unwrap();
                let Some(w) = s.waiting.get(token) else { return Err(fail("States.Timeout", "task token was resolved while waiting")) };
                if w.heartbeat.is_some_and(|h| n >= h) || n >= w.deadline {
                    s.waiting.remove(token);
                    s.done.insert(token.to_string());
                    return Err(fail("States.Timeout", format!("State {state} timed out: no task token activity within its limit")));
                }
                // else: the heartbeat deadline was pushed forward by SendTaskHeartbeat while we slept.
            }
        }
    }
}

async fn task(app: &Arc<App>, resource: &str, p: Value) -> Result<Value, Fail> {
    if resource.starts_with("arn:aws:lambda:") {
        return invoke(app, &crate::lambda::name_of(resource), p).await;
    }
    let svc = resource.strip_prefix("arn:aws:states:::").unwrap_or(resource);
    let svc = svc.split(".sync").next().unwrap_or(svc);
    let text = |v: &Value| v.as_str().map_or(v.to_string(), String::from);
    match svc {
        "lambda:invoke" => {
            let payload = invoke(app, &crate::lambda::name_of(p["FunctionName"].as_str().unwrap_or("")), p["Payload"].clone()).await?;
            Ok(json!({"Payload": payload, "StatusCode": 200, "ExecutedVersion": "$LATEST"}))
        }
        "sqs:sendMessage" => {
            let q = p["QueueUrl"].as_str().unwrap_or("").rsplit('/').next().unwrap_or("").to_string();
            if !app.sqs.lock().unwrap().deliver(&q, text(&p["MessageBody"]), &p["MessageAttributes"], None, None) {
                return Err(fail("SQS.QueueDoesNotExist", format!("Queue {q} does not exist")));
            }
            Ok(json!({"MessageId": uuid::Uuid::new_v4().to_string()}))
        }
        "sns:publish" => {
            crate::send_to_target(app, "states", p["TopicArn"].as_str().unwrap_or(""), Value::String(text(&p["Message"])), "states", "");
            Ok(json!({"MessageId": uuid::Uuid::new_v4().to_string()}))
        }
        s if s.starts_with("dynamodb:") => {
            let mut op = s["dynamodb:".len()..].to_string();
            op[..1].make_ascii_uppercase();
            crate::ddb::handle(app, &op, p.to_string().as_bytes()).map_err(|e| fail(&format!("DynamoDB.{}", e.code), e.msg))
        }
        _ => Err(fail("States.Runtime", format!("Resource {resource} is not supported locally"))),
    }
}

async fn invoke(app: &Arc<App>, name: &str, payload: Value) -> Result<Value, Fail> {
    match crate::lambda::invoke(app, name, payload).await {
        Err(e) => Err(fail(&format!("Lambda.{}", e.code), e.msg)),
        Ok(i) if i.error.is_some() => Err(fail(i.payload["errorType"].as_str().unwrap_or("Error"), i.payload.to_string())),
        Ok(i) => Ok(i.payload),
    }
}

// ---------- interpreter ----------

fn record(app: &App, exec: &str, ty: &str, details: Value) {
    let mut s = app.sfn.lock().unwrap();
    if let Some(x) = s.execs.get_mut(exec) {
        let id = x.history.len() as u64 + 1;
        let key = if ty.ends_with("StateEntered") {
            "stateEnteredEventDetails".to_string()
        } else if ty.ends_with("StateExited") {
            "stateExitedEventDetails".to_string()
        } else {
            format!("{}{}EventDetails", ty[..1].to_lowercase(), &ty[1..])
        };
        x.history.push(json!({"timestamp": epoch(), "type": ty, "id": id, "previousEventId": id - 1, key: details}));
    }
}
fn stopped(app: &App, exec: &str) -> bool {
    app.sfn.lock().unwrap().execs.get(exec).is_none_or(|x| x.status == "ABORTED")
}

type Run<'a> = Pin<Box<dyn Future<Output = Result<Value, Fail>> + Send + 'a>>;

fn finish_map_run(app: &App, exec: &str, map_run_arn: &str, status: &'static str, total: u64, succeeded: u64, failed: u64, written: u64, err_info: Option<&Fail>) {
    let mut aborted = false;
    if let Some((_, mr)) = app.sfn.lock().unwrap().map_runs.iter_mut().find(|(a, _)| a == map_run_arn) {
        if mr.status == "ABORTED" {
            aborted = true;
        } else {
            mr.status = status;
            mr.stop = Some(epoch());
            mr.pending = 0;
            mr.running = 0;
            mr.total = total;
            mr.succeeded = succeeded;
            mr.failed = failed;
            mr.results_written = written;
        }
    }
    if !aborted {
        match err_info {
            None => record(app, exec, "MapRunSucceeded", json!({})),
            Some((e, c)) => record(app, exec, "MapRunFailed", json!({"error": e, "cause": c})),
        }
    }
}

async fn run_distributed_map(app: &Arc<App>, exec: &str, state_name: &str, st: &Value, eff: &Value, sctx: &Value) -> Result<Value, Fail> {
    let sm_name = sctx["StateMachine"]["Name"].as_str().unwrap_or("unknown");
    let sm_arn = sctx["StateMachine"]["Id"].as_str().unwrap_or("");
    let map_run_id = uuid::Uuid::new_v4().simple().to_string();
    let map_run_arn = format!("arn:aws:states:{}:{ACCOUNT}:mapRun:{sm_name}/{state_name}:{map_run_id}", *REGION);
    let max_conc = st["MaxConcurrency"].as_u64().unwrap_or(0);
    let tol_count = st["ToleratedFailureCount"].as_u64();
    let tol_pct = st["ToleratedFailurePercentage"].as_f64();
    app.sfn.lock().unwrap().map_runs.push((map_run_arn.clone(), MapRun {
        execution_arn: exec.into(),
        state_machine_arn: sm_arn.into(),
        status: "RUNNING",
        start: epoch(),
        stop: None,
        max_concurrency: max_conc,
        tolerated_failure_percentage: tol_pct.unwrap_or(0.0),
        tolerated_failure_count: tol_count.unwrap_or(0),
        pending: 0,
        running: 0,
        succeeded: 0,
        failed: 0,
        total: 0,
        results_written: 0,
    }));
    record(app, exec, "MapRunStarted", json!({"mapRunArn": map_run_arn}));

    let items = match st.get("ItemReader") {
        Some(reader) => match read_items(app, reader, eff, sctx) {
            Ok(it) => it,
            Err(e) => {
                finish_map_run(app, exec, &map_run_arn, "FAILED", 0, 0, 0, 0, Some(&e));
                return Err(e);
            }
        },
        None => {
            let sel = match st["ItemsPath"].as_str() {
                Some(p) => jget_ctx_res(eff, sctx, p),
                None => Ok(Some(eff.clone())),
            };
            match sel {
                Ok(Some(Value::Array(a))) => a,
                Ok(_) => {
                    let e = fail("States.Runtime", "Map ItemsPath did not select an array");
                    finish_map_run(app, exec, &map_run_arn, "FAILED", 0, 0, 0, 0, Some(&e));
                    return Err(e);
                }
                Err(e) => {
                    finish_map_run(app, exec, &map_run_arn, "FAILED", 0, 0, 0, 0, Some(&e));
                    return Err(e);
                }
            }
        }
    };

    let proc_def = st.get("ItemProcessor").or(st.get("Iterator")).cloned().unwrap_or_default();
    let sel = st.get("ItemSelector").or(st.get("Parameters"));
    let inputs: Vec<(Value, Value)> = match items.iter().enumerate().map(|(i, item)| {
        let mut mctx = sctx.clone();
        mctx["Map"] = json!({"Item": {"Index": i, "Value": item}});
        let v = sel.map_or(Ok(item.clone()), |s| template(s, eff, &mctx))?;
        Ok((v, mctx))
    }).collect::<Result<Vec<_>, Fail>>() {
        Ok(x) => x,
        Err(e) => {
            finish_map_run(app, exec, &map_run_arn, "FAILED", items.len() as u64, 0, 0, 0, Some(&e));
            return Err(e);
        }
    };

    let total = inputs.len();
    let limit = if max_conc > 0 { max_conc as usize } else { total.max(1) };
    let raw_inputs: Vec<Value> = inputs.iter().map(|(v, _)| v.clone()).collect();
    let runs = inputs.into_iter().map(|(v, mctx)| run_states(app, exec, &proc_def, v, mctx));
    use futures_util::StreamExt;
    let outcomes: Vec<Result<Value, Fail>> = futures_util::stream::iter(runs).buffered(limit).collect().await;

    let mut succ_rows = Vec::new();
    let mut fail_rows = Vec::new();
    let mut inline_out = Vec::with_capacity(total);
    let mut succeeded = 0usize;
    let mut failed = 0usize;
    for (i, (inp, res)) in raw_inputs.into_iter().zip(outcomes.into_iter()).enumerate() {
        let child_arn = format!("{map_run_arn}:{i}");
        match res {
            Ok(out) => {
                succeeded += 1;
                succ_rows.push(json!({
                    "ExecutionArn": child_arn,
                    "Input": inp.to_string(),
                    "Output": out.to_string(),
                    "Status": "SUCCEEDED",
                }));
                inline_out.push(out);
            }
            Err((e, c)) => {
                failed += 1;
                fail_rows.push(json!({
                    "ExecutionArn": child_arn,
                    "Input": inp.to_string(),
                    "Error": e,
                    "Cause": c,
                    "Status": "FAILED",
                }));
                inline_out.push(json!({"Error": e, "Cause": c}));
            }
        }
    }

    let mut written = 0u64;
    let output = if let Some(rw) = st.get("ResultWriter") {
        let rw_res = rw["Resource"].as_str().unwrap_or("");
        if rw_res != "arn:aws:states:::s3:putObject" {
            let e = fail("States.ResultWriterFailed", format!("Unsupported ResultWriter resource '{rw_res}'"));
            finish_map_run(app, exec, &map_run_arn, "FAILED", total as u64, succeeded as u64, failed as u64, 0, Some(&e));
            return Err(e);
        }
        let rp = match rw.get("Parameters") {
            Some(pp) => match template(pp, eff, sctx) {
                Ok(v) => v,
                Err(e) => {
                    finish_map_run(app, exec, &map_run_arn, "FAILED", total as u64, succeeded as u64, failed as u64, 0, Some(&e));
                    return Err(e);
                }
            },
            None => json!({}),
        };
        let bucket = match rp["Bucket"].as_str() {
            Some(b) => b.to_string(),
            None => {
                let e = fail("States.ResultWriterFailed", "ResultWriter Parameters.Bucket is required");
                finish_map_run(app, exec, &map_run_arn, "FAILED", total as u64, succeeded as u64, failed as u64, 0, Some(&e));
                return Err(e);
            }
        };
        let prefix = rp["Prefix"].as_str().unwrap_or("");
        let base = if prefix.is_empty() {
            format!("{map_run_id}/")
        } else {
            format!("{}/{map_run_id}/", prefix.trim_end_matches('/'))
        };
        let succ_key = format!("{base}SUCCEEDED_0.json");
        let fail_key = format!("{base}FAILED_0.json");
        let manifest_key = format!("{base}manifest.json");
        let succ_bytes = axum::body::Bytes::from(Value::Array(succ_rows).to_string());
        let fail_bytes = axum::body::Bytes::from(Value::Array(fail_rows).to_string());
        let manifest_bytes = axum::body::Bytes::from(json!({
            "DestinationBucket": bucket,
            "MapRunArn": map_run_arn,
            "ResultFiles": {
                "SUCCEEDED": [{"Key": succ_key, "Size": succ_bytes.len()}],
                "FAILED": [{"Key": fail_key, "Size": fail_bytes.len()}],
                "PENDING": [],
            }
        }).to_string());
        let ok = {
            let mut s3 = app.s3.lock().unwrap();
            s3.put_internal(&bucket, &succ_key, succ_bytes, "application/json")
                && s3.put_internal(&bucket, &fail_key, fail_bytes, "application/json")
                && s3.put_internal(&bucket, &manifest_key, manifest_bytes, "application/json")
        };
        if !ok {
            let e = fail("States.ResultWriterFailed", format!("S3 bucket '{bucket}' does not exist"));
            finish_map_run(app, exec, &map_run_arn, "FAILED", total as u64, succeeded as u64, failed as u64, 0, Some(&e));
            return Err(e);
        }
        written = total as u64;
        json!({
            "MapRunArn": map_run_arn,
            "ResultWriterDetails": {"Bucket": bucket, "Key": manifest_key},
        })
    } else {
        Value::Array(inline_out)
    };

    if exceeds_failure_threshold(failed, total, tol_count, tol_pct) {
        let e = fail(
            "States.ExceedToleratedFailureThreshold",
            format!("Map Run {map_run_arn} failed: {failed} of {total} items failed"),
        );
        finish_map_run(app, exec, &map_run_arn, "FAILED", total as u64, succeeded as u64, failed as u64, written, Some(&e));
        return Err(e);
    }

    finish_map_run(app, exec, &map_run_arn, "SUCCEEDED", total as u64, succeeded as u64, failed as u64, written, None);
    Ok(output)
}

fn run_states<'a>(app: &'a Arc<App>, exec: &'a str, def: &'a Value, input: Value, ctx: Value) -> Run<'a> {
    Box::pin(async move {
        let mut cur = def["StartAt"].as_str().ok_or_else(|| fail("States.Runtime", "StartAt is missing"))?.to_string();
        let mut data = input;
        let mut attempts: BTreeMap<usize, u32> = BTreeMap::new();
        loop {
            if stopped(app, exec) {
                return Err(fail("States.Aborted", "Execution was stopped"));
            }
            let st = def["States"].get(&cur).ok_or_else(|| fail("States.Runtime", format!("State {cur} does not exist")))?;
            let ty = st["Type"].as_str().unwrap_or("");
            let mut sctx = ctx.clone();
            sctx["State"] = json!({"Name": cur, "EnteredTime": crate::now_rfc3339()});
            if attempts.is_empty() {
                record(app, exec, &format!("{ty}StateEntered"), json!({"name": cur, "input": data.to_string()}));
                crate::emit(app, json!({"ts": crate::now_rfc3339(), "service": "states", "op": "StateEntered", "target": cur, "type": ty, "status": 200,
                                        "execution": exec.rsplit(':').next()}));
            }
            let eff = path_or(&data, &sctx, st.get("InputPath").unwrap_or(&json!("$")))?;
            let params = |v: &Value| st.get("Parameters").map_or(Ok(v.clone()), |p| template(p, v, &sctx));

            if ty == "Choice" {
                let next = st["Choices"].as_array().into_iter().flatten().find(|c| choice_ok(c, &eff, &sctx)).and_then(|c| c["Next"].as_str())
                    .or(st["Default"].as_str()).ok_or_else(|| fail("States.NoChoiceMatched", format!("No Choices matched in state {cur}")))?;
                data = path_or(&eff, &sctx, st.get("OutputPath").unwrap_or(&json!("$")))?;
                record(app, exec, "ChoiceStateExited", json!({"name": cur, "output": data.to_string()}));
                (cur, attempts) = (next.to_string(), BTreeMap::new());
                continue;
            }
            let result: Result<Value, Fail> = match ty {
                "Pass" => match st.get("Result") { Some(r) => Ok(r.clone()), None => params(&eff) },
                "Succeed" => return path_or(&eff, &sctx, st.get("OutputPath").unwrap_or(&json!("$"))),
                "Fail" => return Err(fail(st["Error"].as_str().unwrap_or("States.Fail"), st["Cause"].as_str().unwrap_or(""))),
                "Wait" => match wait_secs(st, &eff, &sctx) {
                    Ok(secs) => {
                        if secs > 0.0 {
                            tokio::time::sleep(Duration::from_secs_f64(secs)).await;
                        }
                        Ok(eff.clone())
                    }
                    Err(e) => Err(e),
                },
                "Task" => {
                    let res = st["Resource"].as_str().unwrap_or("");
                    let wtt = res.strip_suffix(".waitForTaskToken");
                    let resource = wtt.unwrap_or(res);
                    // The token is exposed to Parameters as $$.Task.Token (AWS) and $.Task.Token (locally too).
                    let mut eff2 = eff.clone();
                    let mut sctx2 = sctx.clone();
                    let mut token = String::new();
                    if wtt.is_some() {
                        token = uuid::Uuid::new_v4().simple().to_string();
                        eff2["Task"] = json!({"Token": token.clone()});
                        sctx2["Task"] = json!({"Token": token.clone()});
                    }
                    let p = match st.get("Parameters") {
                        Some(pp) => template(pp, &eff2, &sctx2)?,
                        None => eff2,
                    };
                    if resource.starts_with("arn:aws:states:") && resource.contains(":activity:") {
                        // Activity task: the input is queued for a GetActivityTask worker; the same token
                        // mechanism as .waitForTaskToken resolves it via SendTaskSuccess/Failure.
                        let tok = uuid::Uuid::new_v4().simple().to_string();
                        if !app.sfn.lock().unwrap().enqueue_activity(resource, &tok, p) {
                            return Err(fail("States.Runtime", format!("Activity {resource} does not exist")));
                        }
                        wait_task(app, exec, &cur, &tok, st).await
                    } else if wtt.is_some() {
                        let _sent = task(app, resource, p).await?;
                        wait_task(app, exec, &cur, &token, st).await
                    } else {
                        // TimeoutSeconds applies to plain tasks too (AWS default: 60s).
                        let secs = st["TimeoutSeconds"].as_u64().unwrap_or(60).max(1);
                        match tokio::time::timeout(Duration::from_secs(secs), task(app, resource, p)).await {
                            Ok(r) => r,
                            Err(_) => Err(fail("States.Timeout", format!("State {cur} timed out after {secs}s"))),
                        }
                    }
                }
                "Parallel" => match params(&eff) {
                    // Branches run concurrently; the first branch to fail stops the others (their futures are dropped).
                    Ok(p) => {
                        let runs = st["Branches"].as_array().into_iter().flatten().map(|b| run_states(app, exec, b, p.clone(), ctx.clone()));
                        futures_util::future::try_join_all(runs).await.map(Value::Array)
                    }
                    Err(e) => Err(e),
                },
                "Map" => {
                    if is_distributed_map(st) {
                        run_distributed_map(app, exec, &cur, st, &eff, &sctx).await
                    } else {
                        let items_res = match st["ItemsPath"].as_str() {
                            Some(p) => jget_ctx_res(&eff, &sctx, p),
                            None => Ok(Some(eff.clone())),
                        };
                        let proc_def = st.get("ItemProcessor").or(st.get("Iterator")).cloned().unwrap_or_default();
                        match items_res {
                            Err(e) => Err(e),
                            Ok(items) => match items.as_ref().and_then(Value::as_array) {
                                None => Err(fail("States.Runtime", "Map ItemsPath did not select an array")),
                                Some(items) => {
                                    let sel = st.get("ItemSelector").or(st.get("Parameters"));
                                    let inputs: Result<Vec<(Value, Value)>, Fail> = items.iter().enumerate().map(|(i, item)| {
                                        let mut mctx = sctx.clone();
                                        mctx["Map"] = json!({"Item": {"Index": i, "Value": item}});
                                        let v = sel.map_or(Ok(item.clone()), |s| template(s, &eff, &mctx))?;
                                        Ok((v, mctx))
                                    }).collect();
                                    match inputs {
                                        Err(e) => Err(e),
                                        // Items run concurrently up to MaxConcurrency (0 or absent = no limit); results keep item order.
                                        Ok(inputs) => {
                                            let limit = st["MaxConcurrency"].as_u64().filter(|n| *n > 0).map_or(inputs.len().max(1), |n| n as usize);
                                            let runs = inputs.into_iter().map(|(v, mctx)| run_states(app, exec, &proc_def, v, mctx));
                                            use futures_util::{StreamExt, TryStreamExt};
                                            // A failing item stops the Map: remaining items are not started and running ones are dropped.
                                            futures_util::stream::iter(runs).buffered(limit).try_collect::<Vec<_>>().await.map(Value::Array)
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
                other => Err(fail("States.Runtime", format!("Unsupported state type {other}"))),
            };
            match result {
                Ok(r) => {
                    let r = match st.get("ResultSelector") { Some(s) => template(s, &r, &sctx)?, None => r };
                    data = match st.get("ResultPath") {
                        Some(Value::Null) => data,
                        Some(Value::String(p)) => jset(data, p, r),
                        _ => r,
                    };
                    data = path_or(&data, &sctx, st.get("OutputPath").unwrap_or(&json!("$")))?;
                    record(app, exec, &format!("{ty}StateExited"), json!({"name": cur, "output": data.to_string()}));
                    if st["End"] == true {
                        return Ok(data);
                    }
                    cur = st["Next"].as_str().ok_or_else(|| fail("States.Runtime", format!("State {cur} has no Next or End")))?.to_string();
                    attempts.clear();
                }
                Err((e, cause)) => {
                    // Retry with backoff, then Catch, then fail the execution.
                    let retry = st["Retry"].as_array().into_iter().flatten().enumerate().find(|(_, r)| error_matches(&r["ErrorEquals"], &e));
                    if let Some((i, r)) = retry {
                        let n = attempts.entry(i).or_insert(0);
                        if *n < r["MaxAttempts"].as_u64().unwrap_or(3) as u32 {
                            let wait = r["IntervalSeconds"].as_f64().unwrap_or(1.0) * r["BackoffRate"].as_f64().unwrap_or(2.0).powi(*n as i32);
                            *n += 1;
                            record(app, exec, "TaskRetry", json!({"name": cur, "error": e, "attempt": *n}));
                            tokio::time::sleep(Duration::from_secs_f64(wait)).await;
                            continue;
                        }
                    }
                    let Some(c) = st["Catch"].as_array().into_iter().flatten().find(|c| error_matches(&c["ErrorEquals"], &e)) else {
                        return Err((e, cause));
                    };
                    let info = json!({"Error": e, "Cause": cause});
                    data = match c.get("ResultPath") {
                        Some(Value::Null) => data,
                        Some(Value::String(p)) => jset(data, p, info),
                        _ => info,
                    };
                    record(app, exec, &format!("{ty}StateExited"), json!({"name": cur, "output": data.to_string(), "caught": e}));
                    cur = c["Next"].as_str().unwrap_or("").to_string();
                    attempts.clear();
                }
            }
        }
    })
}

// Run an execution to completion in the background.
pub async fn run(app: Arc<App>, exec: String) {
    let (def, input, ctx) = {
        let s = app.sfn.lock().unwrap();
        let x = &s.execs[&exec];
        let m = &s.machines[&x.machine];
        let def: Value = serde_json::from_str(&m.def).unwrap_or_default();
        let ctx = json!({"Execution": {"Id": exec, "Name": x.name, "Input": x.input, "StartTime": crate::now_rfc3339()},
                         "StateMachine": {"Id": x.machine, "Name": m.name}});
        (def, x.input.clone(), ctx)
    };
    let out = run_states(&app, &exec, &def, input, ctx).await;
    let (ty, details) = match &out {
        Ok(v) => ("ExecutionSucceeded", json!({"output": v.to_string()})),
        Err((e, c)) => ("ExecutionFailed", json!({"error": e, "cause": c})),
    };
    record(&app, &exec, ty, details);
    let status = {
        let mut s = app.sfn.lock().unwrap();
        let Some(x) = s.execs.get_mut(&exec) else { return };
        if x.status == "RUNNING" {
            x.status = if out.is_ok() { "SUCCEEDED" } else { "FAILED" };
            x.stop = Some(epoch());
            match out {
                Ok(v) => x.output = Some(v),
                Err(e) => x.error = Some(e),
            }
        }
        x.status
    };
    crate::emit(&app, json!({"ts": crate::now_rfc3339(), "service": "states", "op": "ExecutionFinished",
        "target": exec.rsplit(':').next(), "status": if status == "SUCCEEDED" { 200 } else { 500 }, "result": status}));
}

impl Sfn {
    fn exec_json(arn: &str, x: &Exec) -> Value {
        let mut v = json!({"executionArn": arn, "stateMachineArn": x.machine, "name": x.name, "status": x.status,
                           "startDate": x.start, "input": x.input.to_string()});
        if let Some(t) = x.stop {
            v["stopDate"] = t.into();
        }
        if let Some(o) = &x.output {
            v["output"] = o.to_string().into();
        }
        if let Some((e, c)) = &x.error {
            (v["error"], v["cause"]) = (e.clone().into(), c.clone().into());
        }
        v
    }

    fn map_run_json(arn: &str, mr: &MapRun) -> Value {
        let counts = json!({
            "pending": mr.pending,
            "running": mr.running,
            "succeeded": mr.succeeded,
            "failed": mr.failed,
            "timedOut": 0,
            "aborted": 0,
            "total": mr.total,
            "resultsWritten": mr.results_written,
        });
        let mut v = json!({
            "mapRunArn": arn,
            "executionArn": mr.execution_arn,
            "stateMachineArn": mr.state_machine_arn,
            "status": mr.status,
            "startDate": mr.start,
            "maxConcurrency": mr.max_concurrency,
            "toleratedFailurePercentage": mr.tolerated_failure_percentage,
            "toleratedFailureCount": mr.tolerated_failure_count,
            "itemCounts": counts,
            "executionCounts": counts,
        });
        if let Some(t) = mr.stop {
            v["stopDate"] = t.into();
        }
        v
    }

    // Queue a task for a GetActivityTask worker; false when the activity does not exist.
    pub fn enqueue_activity(&mut self, arn: &str, token: &str, input: Value) -> bool {
        match self.activities.get_mut(arn) {
            Some(a) => {
                a.queue.push((token.into(), input));
                true
            }
            None => false,
        }
    }

    // StartSyncExecution response: the final execution state inline (main.rs awaited run() first).
    pub fn sync_result(&self, arn: &str) -> Value {
        match self.execs.get(arn) {
            Some(x) => {
                let mut v = json!({"executionArn": arn, "stateMachineArn": x.machine, "name": x.name, "status": x.status,
                                   "startDate": x.start, "stopDate": x.stop.unwrap_or(x.start)});
                if let Some(o) = &x.output {
                    v["output"] = o.to_string().into();
                }
                if let Some((e, c)) = &x.error {
                    (v["error"], v["cause"]) = (e.clone().into(), c.clone().into());
                }
                v
            }
            None => json!({"executionArn": arn, "status": "FAILED", "error": "States.Runtime", "cause": "execution vanished"}),
        }
    }

    // Returns the response and, for StartExecution, the execution to run.
    pub fn handle(&mut self, op: &str, r: &Value) -> Result<(Value, Option<String>), ApiErr> {
        let v = match op {
            "CreateStateMachine" => {
                let n = need(r, "name")?;
                let def = need(r, "definition")?;
                let parsed: Value = serde_json::from_str(def).map_err(|e| err("InvalidDefinition", format!("Invalid State Machine Definition: {e}")))?;
                if parsed["StartAt"].as_str().is_none_or(|s| parsed["States"].get(s).is_none()) {
                    return Err(err("InvalidDefinition", "Invalid State Machine Definition: StartAt must name a state in States"));
                }
                validate_map_def(&parsed)?;
                let ty = r["type"].as_str().unwrap_or("STANDARD");
                if ty == "EXPRESS" {
                    if let Some(res) = express_forbidden(def) {
                        return Err(err("InvalidDefinition", format!("Express state machines cannot use .sync, .waitForTaskToken or activity integrations: {res}")));
                    }
                }
                let arn = machine_arn(n);
                if self.machines.get(&arn).is_some_and(|m| m.def != def) {
                    return Err(err("StateMachineAlreadyExists", format!("State Machine Already Exists: '{arn}'")));
                }
                let created = epoch();
                self.machines.entry(arn.clone()).or_insert(Machine { name: n.into(), def: def.into(), role: r["roleArn"].as_str().unwrap_or("").into(),
                    ty: ty.into(), created });
                json!({"stateMachineArn": arn, "creationDate": self.machines[&arn].created})
            }
            "DescribeStateMachine" => {
                let a = need(r, "stateMachineArn")?;
                let m = self.machines.get(a).ok_or_else(|| not_found("StateMachine", a))?;
                json!({"stateMachineArn": a, "name": m.name, "status": "ACTIVE", "definition": m.def, "roleArn": m.role, "type": m.ty, "creationDate": m.created})
            }
            "ListStateMachines" => json!({"stateMachines": self.machines.iter()
                .map(|(a, m)| json!({"stateMachineArn": a, "name": m.name, "type": m.ty, "creationDate": m.created})).collect::<Vec<_>>()}),
            "UpdateStateMachine" => {
                let a = need(r, "stateMachineArn")?;
                let m = self.machines.get_mut(a).ok_or_else(|| not_found("StateMachine", a))?;
                if let Some(d) = r["definition"].as_str() {
                    let parsed: Value = serde_json::from_str(d).map_err(|e| err("InvalidDefinition", e.to_string()))?;
                    validate_map_def(&parsed)?;
                    if m.ty == "EXPRESS" {
                        if let Some(bad) = express_forbidden(d) {
                            return Err(err("InvalidDefinition", format!("EXPRESS state machines do not support {bad}")));
                        }
                    }
                    m.def = d.into();
                }
                if let Some(role) = r["roleArn"].as_str() {
                    m.role = role.into();
                }
                json!({"updateDate": epoch()})
            }
            "DeleteStateMachine" => {
                self.machines.remove(need(r, "stateMachineArn")?);
                json!({})
            }
            "StartSyncExecution" => return self.start_exec(r, true),
            "CreateActivity" => {
                let n = need(r, "name")?;
                let a = activity_arn(n);
                if self.activities.contains_key(&a) {
                    return Err(err("ActivityAlreadyExists", format!("Activity Already Exists: '{a}'")));
                }
                let created = epoch();
                self.activities.insert(a.clone(), Activity { name: n.into(), created, desc: r["description"].as_str().unwrap_or("").into(), queue: vec![] });
                json!({"activityArn": a, "creationDate": created})
            }
            "DescribeActivity" => {
                let a = need(r, "activityArn")?;
                let x = self.activities.get(a).ok_or_else(|| not_found("Activity", a))?;
                json!({"activityArn": a, "name": x.name, "creationDate": x.created, "description": x.desc})
            }
            "ListActivities" => json!({"activities": self.activities.iter()
                .map(|(a, x)| json!({"activityArn": a, "name": x.name, "creationDate": x.created})).collect::<Vec<_>>()}),
            "DeleteActivity" => {
                let a = need(r, "activityArn")?;
                if self.activities.remove(a).is_none() {
                    return Err(err("ActivityDoesNotExist", format!("Activity Does Not Exist: '{a}'")));
                }
                json!({})
            }
            "GetActivityTask" => {
                // Prune expired tokens, then pop the oldest live queued task. An empty result means "poll again";
                // main.rs long-polls up to 60s (AWS: 65s) before answering with the empty strings.
                let a = need(r, "activityArn")?;
                let Some(x) = self.activities.get_mut(a) else { return Err(not_found("Activity", a)) };
                x.queue.retain(|(t, _)| self.waiting.contains_key(t));
                if !x.queue.is_empty() {
                    let (tok, input) = x.queue.remove(0);
                    json!({"taskToken": tok, "input": input.to_string()})
                } else {
                    json!({"taskToken": "", "input": ""})
                }
            }
            "StartExecution" => return self.start_exec(r, false),
            "DescribeExecution" => {
                let a = need(r, "executionArn")?;
                Self::exec_json(a, self.execs.get(a).ok_or_else(|| not_found("Execution", a))?)
            }
            "ListMapRuns" => {
                let a = need(r, "executionArn")?;
                if !self.execs.contains_key(a) {
                    return Err(not_found("Execution", a));
                }
                let list: Vec<Value> = self.map_runs.iter().filter(|(_, mr)| mr.execution_arn == a)
                    .map(|(arn, mr)| {
                        let mut v = json!({
                            "executionArn": mr.execution_arn,
                            "mapRunArn": arn,
                            "stateMachineArn": mr.state_machine_arn,
                            "startDate": mr.start,
                        });
                        if let Some(t) = mr.stop {
                            v["stopDate"] = t.into();
                        }
                        v
                    }).collect();
                json!({"mapRuns": list})
            }
            "DescribeMapRun" => {
                let a = need(r, "mapRunArn")?;
                let (arn, mr) = self.map_runs.iter().find(|(k, _)| k == a)
                    .ok_or_else(|| err("ResourceNotFound", format!("MapRun Does Not Exist: '{a}'")))?;
                Self::map_run_json(arn, mr)
            }
            "ListExecutions" => {
                let m = need(r, "stateMachineArn")?;
                let f = r["statusFilter"].as_str();
                let list: Vec<Value> = self.execs.iter().filter(|(_, x)| x.machine == m && f.is_none_or(|s| s == x.status))
                    .map(|(a, x)| { let mut v = Self::exec_json(a, x); v.as_object_mut().unwrap().retain(|k, _| !["input", "output", "error", "cause"].contains(&k.as_str())); v })
                    .collect();
                json!({ "executions": list })
            }
            "StopExecution" => {
                let a = need(r, "executionArn")?;
                let (was_running, stop) = {
                    let x = self.execs.get_mut(a).ok_or_else(|| not_found("Execution", a))?;
                    let r_now = x.status == "RUNNING";
                    if r_now {
                        x.status = "ABORTED";
                        x.stop = Some(epoch());
                        x.error = r["error"].as_str().map(|e| (e.to_string(), r["cause"].as_str().unwrap_or("").to_string()));
                    }
                    (r_now, x.stop)
                };
                if was_running {
                    for (_, mr) in &mut self.map_runs {
                        if mr.execution_arn == a && mr.status == "RUNNING" {
                            mr.status = "ABORTED";
                            mr.stop = stop;
                        }
                    }
                    let tokens: Vec<String> = self.waiting.iter().filter(|(_, w)| w.exec == a).map(|(k, _)| k.clone()).collect();
                    for tok in tokens {
                        if let Some(w) = self.waiting.remove(&tok) {
                            let _ = w.tx.send(TaskOutcome::Err("States.Timeout".into(), "execution was stopped while waiting for the task token".into()));
                            self.remember_done(&tok);
                        }
                    }
                }
                json!({"stopDate": stop})
            }
            "GetExecutionHistory" => {
                let a = need(r, "executionArn")?;
                let x = self.execs.get(a).ok_or_else(|| not_found("Execution", a))?;
                let mut h = x.history.clone();
                if r["reverseOrder"].as_bool() == Some(true) {
                    h.reverse();
                }
                json!({ "events": h })
            }
            "SendTaskSuccess" | "SendTaskFailure" => {
                let t = need(r, "taskToken")?;
                let out = if op == "SendTaskSuccess" {
                    let v = match r["output"].clone() {
                        Value::String(s) => serde_json::from_str::<Value>(&s).map_err(|e| err("InvalidExecutionInput", format!("Invalid Output: {e}")))?,
                        other => other,
                    };
                    TaskOutcome::Ok(v)
                } else {
                    TaskOutcome::Err(r["error"].as_str().unwrap_or("").into(), r["cause"].as_str().unwrap_or("").into())
                };
                let w = self.waiting.remove(t).ok_or_else(|| self.token_err(t))?;
                self.remember_done(t);
                let _ = w.tx.send(out);
                json!({})
            }
            "SendTaskHeartbeat" => {
                let t = need(r, "taskToken")?;
                let miss = self.token_err(t);
                let w = self.waiting.get_mut(t).ok_or(miss)?;
                let interval = w.hb_interval.ok_or_else(|| err("TaskTimedOut", format!("Task Timed Out: '{t}' does not use heartbeats")))?;
                w.heartbeat = Some(crate::now_ms() + interval as i64);
                json!({})
            }
            _ => return Err(err("UnknownOperationException", format!("{op} is not supported yet"))),
        };
        Ok((v, None))
    }

    fn start_exec(&mut self, r: &Value, sync: bool) -> Result<(Value, Option<String>), ApiErr> {
        let a = need(r, "stateMachineArn")?;
        let m = self.machines.get(a).ok_or_else(|| not_found("StateMachine", a))?;
        if sync && m.ty != "EXPRESS" {
            return Err(err("ValidationException", "StartSyncExecution is only available for EXPRESS state machines"));
        }
        let name = r["name"].as_str().map_or_else(|| uuid::Uuid::new_v4().to_string(), String::from);
        let arn = format!("arn:aws:states:{}:{ACCOUNT}:execution:{}:{name}", *REGION, m.name);
        if self.execs.contains_key(&arn) {
            return Err(err("ExecutionAlreadyExists", format!("Execution Already Exists: '{arn}'")));
        }
        let input: Value = serde_json::from_str(r["input"].as_str().unwrap_or("{}")).map_err(|e| err("InvalidExecutionInput", e.to_string()))?;
        let start = epoch();
        self.execs.insert(arn.clone(), Exec { machine: a.into(), name, status: "RUNNING", start, stop: None, input: input.clone(), output: None, error: None,
            history: vec![json!({"timestamp": start, "type": "ExecutionStarted", "id": 1, "previousEventId": 0,
                                 "executionStartedEventDetails": {"input": input.to_string(), "roleArn": m.role}})]});
        Ok((json!({"executionArn": arn, "startDate": start}), Some(arn)))
    }

    fn token_err(&self, t: &str) -> ApiErr {
        if self.done.contains(t) {
            err("TaskTimedOut", format!("Task Timed Out: '{t}' has already been resolved"))
        } else {
            err("TaskDoesNotExist", format!("Task Does Not Exist: '{t}'"))
        }
    }

    fn remember_done(&mut self, t: &str) {
        self.done.insert(t.into());
        while self.done.len() > 4096 {
            let first = self.done.iter().next().cloned();
            match first {
                Some(f) => { self.done.remove(&f); }
                None => break,
            }
        }
    }

    pub fn admin(&self) -> Value {
        let mut out: Vec<Value> = self.machines
            .iter()
            .map(|(a, m)| {
                let rows: Vec<Value> = self.execs.iter().filter(|(_, x)| x.machine == *a).rev().take(100)
                    .map(|(_, x)| json!([x.name, x.status, x.output.as_ref().map(Value::to_string).or(x.error.as_ref().map(|e| format!("{}: {}", e.0, e.1)))])).collect();
                json!({"name": m.name, "count": rows.len(), "sub": format!("{} · {}", m.ty, a), "cols": ["실행", "상태", "결과"], "rows": rows})
            })
            .collect();
        if !self.activities.is_empty() {
            out.push(json!({"name": "activities", "count": self.activities.len(), "sub": "GetActivityTask 작업자 대기",
                "cols": ["이름", "대기 중"], "rows": self.activities.values().map(|a| json!([a.name, a.queue.len()])).collect::<Vec<_>>()}));
        }
        out.into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn express_and_activity_ops() {
        let mut s = Sfn::default();
        let def = |res: &str| format!(r#"{{"StartAt":"A","States":{{"A":{{"Type":"Task","Resource":"{res}","Next":"B"}},"B":{{"Type":"Succeed"}}}}}}"#);
        let mut create = |ty: &str, d: &str| s.handle("CreateStateMachine", &json!({"name": "m", "definition": d, "roleArn": "r", "type": ty}));
        // Express definitions cannot carry .sync, .waitForTaskToken or activity resources
        assert!(create("EXPRESS", &def("arn:aws:states:::lambda:invoke.sync")).is_err());
        assert!(create("EXPRESS", &def("arn:aws:lambda:...:f.waitForTaskToken")).is_err());
        assert!(create("EXPRESS", &def("arn:aws:states:us-east-1:000000000000:activity:a")).is_err());
        assert!(create("EXPRESS", &def("arn:aws:states:::lambda:invoke")).is_ok());
        // StartSyncExecution only works on EXPRESS machines (m is EXPRESS, m2 is STANDARD)
        s.handle("CreateStateMachine", &json!({"name": "m2", "definition": def("arn:aws:states:::lambda:invoke"), "roleArn": "r"})).unwrap();
        assert_eq!(s.handle("StartSyncExecution", &json!({"stateMachineArn": machine_arn("m2")})).unwrap_err().code, "ValidationException");
        assert!(s.handle("StartSyncExecution", &json!({"stateMachineArn": machine_arn("m")})).is_ok());
        // activity CRUD
        let (v, _) = s.handle("CreateActivity", &json!({"name": "act", "description": "d"})).unwrap();
        let a = v["activityArn"].as_str().unwrap().to_string();
        assert_eq!(a, activity_arn("act"));
        assert!(s.handle("CreateActivity", &json!({"name": "act"})).is_err());
        let (d, _) = s.handle("DescribeActivity", &json!({"activityArn": a})).unwrap();
        assert_eq!(d["name"], "act");
        assert_eq!(d["description"], "d");
        assert!(s.handle("ListActivities", &json!({})).unwrap().0["activities"].as_array().unwrap().len() == 1);
        // a queued task only surfaces while its token is live in the waiting map
        s.enqueue_activity(&a, "dead", json!({"x": 1}));
        let empty = s.handle("GetActivityTask", &json!({"activityArn": a})).unwrap().0;
        assert_eq!(empty["taskToken"], "");
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        s.waiting.insert("live".into(), Wait { exec: "e".into(), deadline: i64::MAX, hb_interval: None, heartbeat: None, tx });
        s.enqueue_activity(&a, "live", json!({"x": 2}));
        let got = s.handle("GetActivityTask", &json!({"activityArn": a, "workerName": "w"})).unwrap().0;
        assert_eq!(got["taskToken"], "live");
        assert_eq!(got["input"], r#"{"x":2}"#);
        // deleting twice fails
        s.handle("DeleteActivity", &json!({"activityArn": a})).unwrap();
        assert_eq!(s.handle("DeleteActivity", &json!({"activityArn": a})).unwrap_err().code, "ActivityDoesNotExist");
        assert_eq!(s.handle("GetActivityTask", &json!({"activityArn": a})).unwrap_err().code, "ActivityDoesNotExist");
    }

    #[test]
    fn paths_and_templates() {
        let v = json!({"a": {"b": [1, {"c": "x"}]}, "n": 2});
        assert_eq!(jget(&v, "$.a.b[1].c"), Some(json!("x")));
        assert_eq!(jset(v.clone(), "$.r.s", json!(5))["r"]["s"], 5);
        let t = json!({"msg.$": "States.Format('n={} c={}', $.n, $.a.b[1].c)", "fixed": 1, "all.$": "$.n"});
        assert_eq!(template(&t, &v, &json!({})).unwrap(), json!({"msg": "n=2 c=x", "fixed": 1, "all": 2}));
        assert!(choice_ok(&json!({"And": [{"Variable": "$.n", "NumericGreaterThan": 1}, {"Variable": "$.a.b[1].c", "StringEquals": "x"}]}), &v, &json!({})));
        assert!(!choice_ok(&json!({"Variable": "$.missing", "IsPresent": true}), &v, &json!({})));
    }

    #[test]
    fn jsonpath_extended_and_context() {
        let v = json!({"items": [{"id": 1}, {"id": 2}, {"id": 3}], "a.b": {"c d": 99}});
        let ctx = json!({"Execution": {"Id": "exec-1"}, "State": {"Name": "Run"}, "Map": {"Item": {"Index": 2, "Value": "z"}}});
        assert_eq!(jget(&v, "$.items[*].id"), Some(json!([1, 2, 3])));
        assert_eq!(jget(&v, "$.items[-1].id"), Some(json!(3)));
        assert_eq!(jget(&v, "$.items[-3].id"), Some(json!(1)));
        assert_eq!(jget(&v, "$['a.b']['c d']"), Some(json!(99)));
        assert_eq!(value_of("$$.Execution.Id", &v, &ctx).unwrap(), json!("exec-1"));
        assert_eq!(value_of("$$.State.Name", &v, &ctx).unwrap(), json!("Run"));
        assert_eq!(value_of("$$.Map.Item.Value", &v, &ctx).unwrap(), json!("z"));
        // Filter expressions ?(...) must be rejected with a clear error
        assert!(jget_res(&v, "$.items[?(@.id > 1)]").is_err());
        assert!(value_of("$.items[?(@.id > 1)]", &v, &ctx).is_err());
    }

    #[test]
    fn intrinsics_all_day5() {
        let inp = json!({"arr": [1, 2, 2, 3, 4], "s": "hello", "csv": "a,b;c,,d", "o1": {"a": 1, "b": {"x": 1}}, "o2": {"b": {"y": 2}, "c": 3}});
        let ev = |e: &str| value_of(e, &inp, &json!({}));
        assert_eq!(ev("States.ArrayPartition($.arr, 2)").unwrap(), json!([[1, 2], [2, 3], [4]]));
        assert!(ev("States.ArrayPartition($.arr, 0)").is_err());
        assert_eq!(ev("States.ArrayContains($.arr, 3)").unwrap(), json!(true));
        assert_eq!(ev("States.ArrayContains($.arr, 9)").unwrap(), json!(false));
        assert_eq!(ev("States.ArrayRange(1, 5, 2)").unwrap(), json!([1, 3, 5]));
        assert_eq!(ev("States.ArrayRange(5, 1, -2)").unwrap(), json!([5, 3, 1]));
        assert!(ev("States.ArrayRange(1, 5, 0)").is_err());
        assert_eq!(ev("States.ArrayGetItem($.arr, 3)").unwrap(), json!(3));
        assert!(ev("States.ArrayGetItem($.arr, 99)").is_err());
        assert_eq!(ev("States.ArrayLength($.arr)").unwrap(), json!(5));
        assert_eq!(ev("States.ArrayUnique($.arr)").unwrap(), json!([1, 2, 3, 4]));
        assert_eq!(ev("States.Base64Encode($.s)").unwrap(), json!("aGVsbG8="));
        assert_eq!(ev("States.Base64Decode('aGVsbG8=')").unwrap(), json!("hello"));
        assert!(ev("States.Base64Decode('!!!')").is_err());
        assert_eq!(ev("States.Hash('hello', 'SHA-256')").unwrap(), json!("2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"));
        assert_eq!(ev("States.Hash('hello', 'MD5')").unwrap(), json!("5d41402abc4b2a76b9719d911017c592"));
        assert_eq!(ev("States.Hash('hello', 'SHA-1')").unwrap(), json!("aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d"));
        assert_eq!(ev("States.StringSplit($.csv, ',;')").unwrap(), json!(["a", "b", "c", "d"]));
        assert_eq!(ev("States.JsonMerge($.o1, $.o2, false)").unwrap(), json!({"a": 1, "b": {"y": 2}, "c": 3}));
        assert_eq!(ev("States.JsonMerge($.o1, $.o2, true)").unwrap(), json!({"a": 1, "b": {"x": 1, "y": 2}, "c": 3}));
        let r1 = ev("States.MathRandom(1, 100, 42)").unwrap().as_i64().unwrap();
        let r2 = ev("States.MathRandom(1, 100, 42)").unwrap().as_i64().unwrap();
        assert!(r1 == r2 && (1..100).contains(&r1));
        assert!(ev("States.MathRandom(10, 10)").is_err());
    }
#[test]
    fn task_token_lifecycle() {
        let mut s = Sfn::default();
        // Unknown token: TaskDoesNotExist.
        let e = s.handle("SendTaskSuccess", &json!({"taskToken": "bogus", "output": {"a": 1}})).unwrap_err();
        assert_eq!(e.code, "TaskDoesNotExist");
        // Register a wait, resolve it, then reuse the token: TaskTimedOut.
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        s.waiting.insert("tok1".into(), Wait { exec: "e".into(), deadline: i64::MAX, hb_interval: None, heartbeat: None, tx });
        s.handle("SendTaskSuccess", &json!({"taskToken": "tok1", "output": "{\"a\": 1}"})).unwrap();
        let e = s.handle("SendTaskFailure", &json!({"taskToken": "tok1", "error": "X", "cause": "c"})).unwrap_err();
        assert_eq!(e.code, "TaskTimedOut");
        // Heartbeat on a task without HeartbeatSeconds: TaskTimedOut.
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        s.waiting.insert("tok2".into(), Wait { exec: "e".into(), deadline: i64::MAX, hb_interval: None, heartbeat: None, tx });
        let e = s.handle("SendTaskHeartbeat", &json!({"taskToken": "tok2"})).unwrap_err();
        assert_eq!(e.code, "TaskTimedOut");
        // Heartbeat with an interval resets the next deadline.
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        s.waiting.insert("tok3".into(), Wait { exec: "e".into(), deadline: i64::MAX, hb_interval: Some(5000), heartbeat: Some(0), tx });
        s.handle("SendTaskHeartbeat", &json!({"taskToken": "tok3"})).unwrap();
        assert!(s.waiting["tok3"].heartbeat.unwrap() > 0);
        // Output must be JSON.
        let (tx, _rx) = tokio::sync::mpsc::unbounded_channel();
        s.waiting.insert("tok4".into(), Wait { exec: "e".into(), deadline: i64::MAX, hb_interval: None, heartbeat: None, tx });
        let e = s.handle("SendTaskSuccess", &json!({"taskToken": "tok4", "output": "not-json{"})).unwrap_err();
        assert_eq!(e.code, "InvalidExecutionInput");
    }

    #[test]
    fn csv_parser_rfc4180_and_headers() {
        // Quoted fields with comma, escaped quotes (""), CRLF, and trailing blank line.
        let src = "a,b,c\r\n\"hello, world\",\"say \"\"hi\"\"\",42\r\n1,2,3\r\n\r\n";
        let rows = parse_csv(src, None).unwrap();
        assert_eq!(rows, vec![
            json!({"a": "hello, world", "b": "say \"hi\"", "c": "42"}),
            json!({"a": "1", "b": "2", "c": "3"}),
        ]);
        // GIVEN headers treat the first row as data.
        let given = vec!["k".to_string(), "v".to_string()];
        let rows2 = parse_csv("x,10\ny,20\n", Some(&given)).unwrap();
        assert_eq!(rows2, vec![json!({"k": "x", "v": "10"}), json!({"k": "y", "v": "20"})]);
        // Field count mismatch fails with States.ItemReaderFailed.
        let err = parse_csv("a,b\n1,2,3\n", None).unwrap_err();
        assert_eq!(err.0, "States.ItemReaderFailed");
    }

    #[test]
    fn distributed_map_failure_threshold_boundaries() {
        // Neither specified: 0 failures ok, >=1 fails.
        assert!(!exceeds_failure_threshold(0, 10, None, None));
        assert!(exceeds_failure_threshold(1, 10, None, None));
        // Count only: exact boundary passes, +1 fails.
        assert!(!exceeds_failure_threshold(3, 10, Some(3), None));
        assert!(exceeds_failure_threshold(4, 10, Some(3), None));
        assert!(!exceeds_failure_threshold(0, 10, Some(0), None));
        assert!(exceeds_failure_threshold(1, 10, Some(0), None));
        // Percentage only: exact boundary passes, +1 fails.
        assert!(!exceeds_failure_threshold(10, 100, None, Some(10.0)));
        assert!(exceeds_failure_threshold(11, 100, None, Some(10.0)));
        assert!(!exceeds_failure_threshold(0, 100, None, Some(0.0)));
        assert!(exceeds_failure_threshold(1, 100, None, Some(0.0)));
        // Both specified: exceeding either triggers failure.
        assert!(!exceeds_failure_threshold(2, 100, Some(5), Some(2.0)));
        assert!(exceeds_failure_threshold(3, 100, Some(5), Some(2.0)));
        assert!(exceeds_failure_threshold(6, 100, Some(5), Some(50.0)));
    }

    #[test]
    fn stop_execution_aborts_running_map_run() {
        let mut s = Sfn::default();
        let def = r#"{"StartAt":"A","States":{"A":{"Type":"Succeed"}}}"#;
        let sm = s.handle("CreateStateMachine", &json!({"name": "m", "definition": def, "roleArn": "r"})).unwrap().0["stateMachineArn"].as_str().unwrap().to_string();
        let ex = s.handle("StartExecution", &json!({"stateMachineArn": sm})).unwrap().0["executionArn"].as_str().unwrap().to_string();
        let mk = |status: &'static str, stop: Option<f64>| MapRun {
            execution_arn: ex.clone(), state_machine_arn: sm.clone(), status, start: 1.0, stop,
            max_concurrency: 0, tolerated_failure_percentage: 0.0, tolerated_failure_count: 0,
            pending: 0, running: 0, succeeded: 0, failed: 0, total: 0, results_written: 0,
        };
        s.map_runs.push(("mr:running".into(), mk("RUNNING", None)));
        s.map_runs.push(("mr:done".into(), mk("SUCCEEDED", Some(2.0))));
        s.handle("StopExecution", &json!({"executionArn": ex})).unwrap();
        let r1 = s.handle("DescribeMapRun", &json!({"mapRunArn": "mr:running"})).unwrap().0;
        assert_eq!(r1["status"], "ABORTED");
        assert!(r1["stopDate"].as_f64().is_some());
        let r2 = s.handle("DescribeMapRun", &json!({"mapRunArn": "mr:done"})).unwrap().0;
        assert_eq!(r2["status"], "SUCCEEDED");
        assert_eq!(r2["stopDate"], 2.0);
    }
}
