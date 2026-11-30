// SNS (Query protocol). Publish returns deliveries; main hands them to SQS / Lambda.
// FIFO topics (".fifo" + FifoTopic=true) require MessageGroupId, drop duplicates within 5 minutes
// (MessageDeduplicationId or ContentBasedDeduplication) and take FIFO SQS subscriptions only; the group and
// dedup ids ride along to the queue, which keeps per-group order. ponytail: http(s)/email/sms endpoints are
// accepted but never called, and dedup memory is not persisted in snapshots.
use crate::{err, ApiErr, ACCOUNT, REGION};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap};

// FIFO topic dedup window, same as SQS.
const DEDUP_WINDOW: std::time::Duration = std::time::Duration::from_secs(300);

type Q = HashMap<String, String>;

#[derive(Debug, Clone)]
pub struct Delivery {
    pub protocol: String,
    pub endpoint: String,
    pub body: String,
    pub attrs: Value, // SQS-shaped message attributes for raw delivery
    pub group: Option<String>, // FIFO: MessageGroupId passed through to the queue
    pub dedup: Option<String>, // FIFO: MessageDeduplicationId passed through to the queue
}
struct Sub {
    topic: String,
    protocol: String,
    endpoint: String,
    attrs: BTreeMap<String, String>,
    token: Option<String>, // http subscriptions: pending until ConfirmSubscription consumes the token
}

#[derive(Default)]
pub struct Sns {
    topics: BTreeMap<String, BTreeMap<String, String>>, // topic ARN -> attributes
    subs: BTreeMap<String, Sub>,
    published: BTreeMap<String, u64>,
    dedup: BTreeMap<String, (std::time::Instant, String)>, // FIFO "topic:dedup" -> (seen at, MessageId)
}

fn p<'a>(q: &'a Q, k: &str) -> Result<&'a str, ApiErr> {
    q.get(k).map(String::as_str).ok_or_else(|| err("InvalidParameter", format!("Invalid parameter: {k} is required")))
}
fn not_found() -> ApiErr {
    ApiErr { status: 404, ..err("NotFound", "Topic does not exist") }
}
// `Attributes.entry.N.key/value` style map parameters.
fn entries(q: &Q, name: &str) -> BTreeMap<String, String> {
    (1..).map_while(|i| Some((q.get(&format!("{name}.entry.{i}.key"))?.clone(), q.get(&format!("{name}.entry.{i}.value")).cloned().unwrap_or_default()))).collect()
}
// Map → Query XML <entry><key/><value/></entry> (see iam::to_xml).
fn xml_map(m: &BTreeMap<String, String>) -> Value {
    json!({ "__entries": m })
}

// ponytail: filter policies support exact strings/numbers, prefix, suffix, exists, anything-but and numeric
// ranges ([">", 0] or [">=", 0, "<=", 5]) on message attributes; no $or or anything-but prefix.
// A topic policy must be a valid resource policy; an empty value removes it.
fn check_policy(p: Option<&String>) -> Result<(), ApiErr> {
    match p.filter(|p| !p.is_empty()) {
        None => Ok(()),
        Some(p) => serde_json::from_str::<Value>(p)
            .map_err(|e| e.to_string())
            .and_then(|v| crate::iam::validate_resource_policy(&v))
            .map_err(|m| err("InvalidParameter", format!("Invalid parameter: Policy Error: {m}"))),
    }
}

fn filter_ok(policy: &str, attrs: &Map<String, Value>) -> bool {
    let Ok(Value::Object(pol)) = serde_json::from_str::<Value>(policy) else { return true };
    pol.iter().all(|(k, rules)| {
        let have = attrs.get(k).and_then(|a| a["Value"].as_str());
        rules.as_array().is_some_and(|rs| {
            rs.iter().any(|r| match (r, have) {
                (Value::String(s), Some(h)) => s == h,
                (Value::Number(n), Some(h)) => h.parse::<f64>().ok() == n.as_f64(),
                (Value::Object(o), h) => match o.iter().next() {
                    Some((op, v)) if op == "exists" => v.as_bool() == Some(h.is_some()),
                    Some((op, v)) if op == "prefix" => h.is_some_and(|h| v.as_str().is_some_and(|p| h.starts_with(p))),
                    Some((op, v)) if op == "suffix" => h.is_some_and(|h| v.as_str().is_some_and(|s| h.ends_with(s))),
                    Some((op, v)) if op == "anything-but" => h.is_some_and(|h| !crate::iam::strs(v).iter().any(|x| x == h)),
                    Some((op, v)) if op == "numeric" => {
                        let Some(h) = h.and_then(|h| h.parse::<f64>().ok()) else { return false };
                        v.as_array().is_some_and(|ps| {
                            ps.chunks(2).all(|c| {
                                c.len() == 2 && c[0].as_str().zip(c[1].as_f64()).is_some_and(|(o, n)| match o {
                                    ">" => h > n,
                                    ">=" | "=>" => h >= n,
                                    "<" => h < n,
                                    "<=" | "=<" => h <= n,
                                    "=" => h == n,
                                    _ => false,
                                })
                            })
                        })
                    }
                    _ => false,
                },
                _ => false,
            })
        })
    })
}

impl Sns {
    fn sub_json(&self, arn: &str, s: &Sub) -> Value {
        json!({"SubscriptionArn": arn, "Owner": ACCOUNT, "Protocol": s.protocol, "Endpoint": s.endpoint, "TopicArn": s.topic})
    }

    pub fn handle(&mut self, q: &Q) -> Result<(Value, Vec<Delivery>), ApiErr> {
        let action = q.get("Action").map_or("", String::as_str);
        let topic = |k: &str| -> Result<String, ApiErr> {
            let t = p(q, k)?;
            if self.topics.contains_key(t) { Ok(t.to_string()) } else { Err(not_found()) }
        };
        let out = match action {
            "CreateTopic" => {
                let n = p(q, "Name")?;
                let arn = format!("arn:aws:sns:{}:{ACCOUNT}:{n}", *REGION);
                let mut attrs = entries(q, "Attributes");
                let wants_fifo = attrs.get("FifoTopic").is_some_and(|v| v == "true");
                if n.ends_with(".fifo") != wants_fifo {
                    return Err(err("InvalidParameter", "A FIFO topic name must end with .fifo and set FifoTopic to true"));
                }
                if wants_fifo {
                    attrs.insert("FifoTopic".into(), "true".into());
                }
                check_policy(attrs.get("Policy"))?;
                attrs.insert("TopicArn".into(), arn.clone());
                attrs.insert("DisplayName".into(), attrs.get("DisplayName").cloned().unwrap_or_default());
                self.topics.entry(arn.clone()).or_insert(attrs);
                json!({ "TopicArn": arn })
            }
            "ListTopics" => json!({"Topics": self.topics.keys().map(|a| json!({"TopicArn": a})).collect::<Vec<_>>()}),
            "DeleteTopic" => {
                let t = p(q, "TopicArn")?;
                self.topics.remove(t);
                self.subs.retain(|_, s| s.topic != t);
                let prefix = format!("{t}:");
                self.dedup.retain(|k, _| !k.starts_with(&prefix));
                json!({})
            }
            "GetTopicAttributes" => {
                let t = topic("TopicArn")?;
                let mut a = self.topics[&t].clone();
                let (confirmed, pending): (Vec<_>, Vec<_>) = self.subs.values().filter(|s| s.topic == t).partition(|s| s.token.is_none());
                a.insert("SubscriptionsConfirmed".into(), confirmed.len().to_string());
                a.insert("SubscriptionsPending".into(), pending.len().to_string());
                a.insert("SubscriptionsPending".into(), "0".into());
                a.insert("Owner".into(), ACCOUNT.into());
                json!({ "Attributes": xml_map(&a) })
            }
            "SetTopicAttributes" => {
                let t = topic("TopicArn")?;
                let (k, v) = (p(q, "AttributeName")?, q.get("AttributeValue").cloned().unwrap_or_default());
                let attrs = self.topics.get_mut(&t).unwrap();
                if k == "Policy" {
                    check_policy(Some(&v))?;
                    if v.is_empty() {
                        attrs.remove("Policy");
                        return Ok((json!({}), vec![]));
                    }
                }
                attrs.insert(k.into(), v);
                json!({})
            }
            "Subscribe" => {
                let t = topic("TopicArn")?;
                let (proto, ep) = (p(q, "Protocol")?.to_string(), q.get("Endpoint").cloned().unwrap_or_default());
                if proto == "https" {
                    return Err(err("InvalidParameter", "https endpoints are not supported locally (no TLS)"));
                }
                if proto == "http" {
                    // Loopback only (SSRF): same rule as HTTP_PROXY integrations and health checks.
                    if crate::loopback_url(&ep).is_none() {
                        return Err(err("InvalidParameter", "Endpoint must be a loopback http URL locally"));
                    }
                }
                if let Some((arn, _)) = self.subs.iter().find(|(_, s)| s.topic == t && s.protocol == proto && s.endpoint == ep) {
                    return Ok((json!({ "SubscriptionArn": arn }), vec![]));
                }
                let arn = format!("{t}:{}", uuid::Uuid::new_v4());
                let mut conf = vec![];
                let token = if proto == "http" {
                    // The subscription stays pending: a SubscriptionConfirmation rides to the endpoint,
                    // ConfirmSubscription (from the SubscribeURL or the Token) activates it.
                    let tok = uuid::Uuid::new_v4().simple().to_string();
                    let body = json!({"Type": "SubscriptionConfirmation", "MessageId": uuid::Uuid::new_v4().to_string(),
                        "Token": tok, "TopicArn": t,
                        "Message": "You have chosen to subscribe to the topic.\nTo confirm the subscription, visit the SubscribeURL included in this message.",
                        "SubscribeURL": format!("{}?Action=ConfirmSubscription&Version=2010-03-31&TopicArn={}&Token={}", crate::endpoint(), t, tok),
                        "Timestamp": chrono::Utc::now().to_rfc3339()});
                    conf.push(Delivery { protocol: "http".into(), endpoint: ep.clone(), body: body.to_string(),
                                          attrs: Value::Null, group: None, dedup: None });
                    Some(tok)
                } else {
                    None
                };
                self.subs.insert(arn.clone(), Sub { topic: t, protocol: proto, endpoint: ep, attrs: entries(q, "Attributes"), token });
                if conf.is_empty() {
                    json!({ "SubscriptionArn": arn })
                } else {
                    return Ok((json!({ "SubscriptionArn": arn }), conf));
                }
            }
            "ConfirmSubscription" => {
                let t = topic("TopicArn")?;
                let tok = p(q, "Token")?;
                // The one-time Token is the authentication: the endpoint server followed the SubscribeURL.
                let out = match self.subs.iter_mut().find(|(_, s)| s.topic == t && s.token.as_deref() == Some(tok)) {
                    Some((arn, s)) => {
                        s.token = None;
                        json!({ "SubscriptionArn": arn })
                    }
                    None => return Err(err("InvalidParameter", "Token is invalid or the subscription is already confirmed")),
                };
                out
            }
            "Unsubscribe" => {
                self.subs.remove(p(q, "SubscriptionArn")?);
                json!({})
            }
            "ListSubscriptions" => json!({"Subscriptions": self.subs.iter().map(|(a, s)| self.sub_json(a, s)).collect::<Vec<_>>()}),
            "ListSubscriptionsByTopic" => {
                let t = topic("TopicArn")?;
                json!({"Subscriptions": self.subs.iter().filter(|(_, s)| s.topic == t).map(|(a, s)| self.sub_json(a, s)).collect::<Vec<_>>()})
            }
            "GetSubscriptionAttributes" => {
                let a = p(q, "SubscriptionArn")?;
                let s = self.subs.get(a).ok_or_else(|| ApiErr { status: 404, ..err("NotFound", "Subscription does not exist") })?;
                let mut m = s.attrs.clone();
                for (k, v) in [("SubscriptionArn", a), ("TopicArn", &s.topic), ("Protocol", &s.protocol), ("Endpoint", &s.endpoint), ("Owner", ACCOUNT)] {
                    m.insert(k.into(), v.into());
                }
                m.insert("PendingConfirmation".into(), if s.token.is_some() { "true" } else { "false" }.into());
                json!({ "Attributes": xml_map(&m) })
            }
            "SetSubscriptionAttributes" => {
                let a = p(q, "SubscriptionArn")?;
                let s = self.subs.get_mut(a).ok_or_else(|| ApiErr { status: 404, ..err("NotFound", "Subscription does not exist") })?;
                s.attrs.insert(p(q, "AttributeName")?.into(), q.get("AttributeValue").cloned().unwrap_or_default());
                json!({})
            }
            "Publish" => {
                let t = q.get("TopicArn").or(q.get("TargetArn")).cloned().ok_or_else(|| err("InvalidParameter", "TopicArn is required"))?;
                if !self.topics.contains_key(&t) {
                    return Err(not_found());
                }
                let msg = p(q, "Message")?;
                let fifo = self.topics[&t].get("FifoTopic").is_some_and(|v| v == "true");
                let (group, dedup) = if fifo {
                    let g = q.get("MessageGroupId").cloned().ok_or_else(|| err("InvalidParameter", "The MessageGroupId parameter is required for FIFO topics"))?;
                    let d = match q.get("MessageDeduplicationId") {
                        Some(d) => d.clone(),
                        None if self.topics[&t].get("ContentBasedDeduplication").is_some_and(|v| v == "true") => crate::sigv4::sha256_hex(msg.as_bytes()),
                        None => return Err(err("InvalidParameter", "The topic should either have ContentBasedDeduplication enabled or MessageDeduplicationId provided explicitly")),
                    };
                    (Some(g), Some(d))
                } else {
                    if q.contains_key("MessageGroupId") || q.contains_key("MessageDeduplicationId") {
                        return Err(err("InvalidParameter", "The request contains FIFO parameters, which are not valid for standard topics"));
                    }
                    (None, None)
                };
                let (id, duplicate) = if let Some(d) = &dedup {
                    // A duplicate within 5 minutes returns the first MessageId and delivers nothing.
                    let now = std::time::Instant::now();
                    let key = format!("{t}:{d}");
                    self.dedup.retain(|_, (seen, _)| now.duration_since(*seen) < DEDUP_WINDOW);
                    match self.dedup.get(&key) {
                        Some((_, id)) => (id.clone(), true),
                        None => {
                            let id = uuid::Uuid::new_v4().to_string();
                            self.dedup.insert(key, (now, id.clone()));
                            (id, false)
                        }
                    }
                } else {
                    (uuid::Uuid::new_v4().to_string(), false)
                };
                if duplicate {
                    return Ok((json!({ "MessageId": id }), vec![]));
                }
                let attrs: Map<String, Value> = (1..)
                    .map_while(|i| {
                        let pre = format!("MessageAttributes.entry.{i}");
                        let name = q.get(&format!("{pre}.Name"))?;
                        let ty = q.get(&format!("{pre}.Value.DataType")).cloned().unwrap_or("String".into());
                        let v = q.get(&format!("{pre}.Value.StringValue")).or(q.get(&format!("{pre}.Value.BinaryValue"))).cloned().unwrap_or_default();
                        Some((name.clone(), json!({"Type": ty, "Value": v})))
                    })
                    .collect();
                let mut env = json!({"Type": "Notification", "MessageId": id, "TopicArn": t, "Message": msg,
                    "Timestamp": chrono::Utc::now().format("%Y-%m-%dT%H:%M:%S%.3fZ").to_string(), "SignatureVersion": "1",
                    "Signature": "LOCAL", "SigningCertURL": "", "UnsubscribeURL": ""});
                if let Some(s) = q.get("Subject") {
                    env["Subject"] = s.clone().into();
                }
                if let Some(g) = &group {
                    env["MessageGroupId"] = g.clone().into();
                }
                if let Some(d) = &dedup {
                    env["MessageDeduplicationId"] = d.clone().into();
                }
                if !attrs.is_empty() {
                    env["MessageAttributes"] = attrs.clone().into();
                }
                let deliveries = self.subs.iter()
                    .filter(|(_, s)| s.topic == t && s.token.is_none() // pending http subs get nothing
                        && s.attrs.get("FilterPolicy").is_none_or(|f| filter_ok(f, &attrs)))
                    .map(|(arn, s)| {
                        let raw = s.attrs.get("RawMessageDelivery").is_some_and(|v| v == "true");
                        let mut e = env.clone();
                        e["UnsubscribeURL"] = format!("local:unsubscribe:{arn}").into();
                        // Raw delivery to SQS turns SNS attributes into SQS message attributes; otherwise they ride in the envelope.
                        let sqs_attrs: Map<String, Value> = if raw {
                            attrs.iter().map(|(k, a)| {
                                let ty = a["Type"].as_str().unwrap_or("String");
                                let key = if ty.starts_with("Binary") { "BinaryValue" } else { "StringValue" };
                                (k.clone(), json!({"DataType": ty, key: a["Value"]}))
                            }).collect()
                        } else {
                            Map::new()
                        };
                        Delivery { protocol: s.protocol.clone(), endpoint: s.endpoint.clone(), body: if raw { msg.to_string() } else { e.to_string() },
                                   attrs: sqs_attrs.into(), group: group.clone(), dedup: dedup.clone() }
                    })
                    .collect();
                *self.published.entry(t).or_default() += 1;
                return Ok((json!({ "MessageId": id }), deliveries));
            }
            _ => return Err(err("InvalidAction", format!("{action} is not supported yet"))),
        };
        Ok((out, vec![]))
    }

    // Topic policy (the Policy attribute), consulted by the authorizer.
    pub fn policy(&self, arn: &str) -> Option<Value> {
        self.topics.get(arn)?.get("Policy").and_then(|p| serde_json::from_str(p).ok())
    }

    // Whether a topic is FIFO (main.rs checks subscriptions against FIFO queues).
    pub fn is_fifo(&self, arn: &str) -> bool {
        self.topics.get(arn).is_some_and(|a| a.get("FifoTopic").is_some_and(|v| v == "true"))
    }

    pub fn exists(&self, arn: &str) -> bool {
        self.topics.contains_key(arn)
    }

    pub fn admin(&self) -> Value {
        self.topics
            .keys()
            .map(|t| {
                let rows: Vec<Value> = self.subs.iter().filter(|(_, s)| s.topic == *t)
                    .map(|(a, s)| json!([s.protocol, s.endpoint, s.attrs.get("FilterPolicy").cloned().unwrap_or_default(), a.rsplit(':').next()])).collect();
                json!({"name": t.rsplit(':').next(), "count": rows.len(), "sub": format!("{t} · 발행 {}건", self.published.get(t).unwrap_or(&0)),
                       "cols": ["프로토콜", "엔드포인트", "필터", "구독 ID"], "rows": rows})
            })
            .collect()
    }
}

impl Sns {
    // (topic ARNs, subscriptions as (topic ARN, protocol, endpoint, attributes)) for the infrastructure-code draft.
    pub fn export(&self) -> (Vec<String>, Vec<(String, String, String, BTreeMap<String, String>)>) {
        (self.topics.keys().cloned().collect(), self.subs.values().map(|s| (s.topic.clone(), s.protocol.clone(), s.endpoint.clone(), s.attrs.clone())).collect())
    }

    pub fn snap_save(&self) -> Value {
        let subs: Vec<Value> = self.subs.iter().map(|(arn, s)| json!({
            "arn": arn, "topic": s.topic, "protocol": s.protocol, "endpoint": s.endpoint, "attrs": s.attrs,
            "token": s.token,
        })).collect();
        json!({"topics": self.topics, "subs": subs})
    }

    pub fn snap_load(&mut self, v: &Value) {
        self.topics.clear();
        self.subs.clear();
        self.published.clear();
        self.dedup.clear();
        if let Some(m) = v["topics"].as_object() {
            for (arn, attrs) in m {
                let a: BTreeMap<String, String> = attrs.as_object().into_iter().flatten()
                    .map(|(k, v)| (k.clone(), v.as_str().unwrap_or("").into())).collect();
                self.topics.insert(arn.clone(), a);
            }
        }
        for s in v["subs"].as_array().into_iter().flatten() {
            let (Some(arn), Some(topic), Some(protocol), Some(endpoint)) = (
                s["arn"].as_str(), s["topic"].as_str(), s["protocol"].as_str(), s["endpoint"].as_str(),
            ) else { continue };
            let attrs: BTreeMap<String, String> = s["attrs"].as_object().into_iter().flatten()
                .map(|(k, v)| (k.clone(), v.as_str().unwrap_or("").into())).collect();
            self.subs.insert(arn.into(), Sub { topic: topic.into(), protocol: protocol.into(), endpoint: endpoint.into(), attrs, token: s["token"].as_str().map(str::to_string) });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn attrs(k: &str, v: &str) -> Map<String, Value> {
        let mut m = Map::new();
        m.insert(k.to_string(), json!({"DataType": "Number", "Value": v}));
        m
    }

    #[test]
    fn filter_policy_operators() {
        let pol = |s: &str| s.to_string();
        // numeric: single comparison and two-pair range (between)
        assert!(filter_ok(&pol(r#"{"n": [{"numeric": [">", 0]}]}"#), &attrs("n", "5")));
        assert!(!filter_ok(&pol(r#"{"n": [{"numeric": [">", 5]}]}"#), &attrs("n", "5")));
        assert!(filter_ok(&pol(r#"{"n": [{"numeric": [">=", 0, "<=", 5]}]}"#), &attrs("n", "5")));
        assert!(!filter_ok(&pol(r#"{"n": [{"numeric": [">=", 0, "<=", 4]}]}"#), &attrs("n", "5")));
        assert!(filter_ok(&pol(r#"{"n": [{"numeric": ["<", 10]}]}"#), &attrs("n", "5")));
        assert!(!filter_ok(&pol(r#"{"n": [{"numeric": [">", 0]}]}"#), &attrs("n", "x")), "non-number never matches");
        assert!(!filter_ok(&pol(r#"{"n": [{"numeric": [">", 0]}]}"#), &Map::new()), "missing attribute never matches");
        assert!(!filter_ok(&pol(r#"{"n": [{"numeric": ["~", 0]}]}"#), &attrs("n", "5")), "unknown comparison");
        // suffix and anything-but arrays
        assert!(filter_ok(&pol(r#"{"f": [{"suffix": ".txt"}]}"#), &attrs("f", "a.txt")));
        assert!(!filter_ok(&pol(r#"{"f": [{"suffix": ".log"}]}"#), &attrs("f", "a.txt")));
        assert!(filter_ok(&pol(r#"{"f": [{"anything-but": ["a.txt", "b.txt"]}]}"#), &attrs("f", "c.txt")));
        // AND across attributes, OR within one
        assert!(filter_ok(&pol(r#"{"n": [{"numeric": [">", 0]}], "f": [{"suffix": ".txt"}]}"#), &{
            let mut m = attrs("n", "5"); m.insert("f".into(), json!({"DataType": "String", "Value": "a.txt"})); m
        }));
        assert!(!filter_ok(&pol(r#"{"n": [1, {"numeric": [">", 100]}]}"#), &attrs("n", "5")), "OR of exact and range");
    }

    #[test]
    fn http_subscription_confirmation() {
        let mut sns = Sns::default();
        let q = |pairs: &[(&str, &str)]| -> Q { pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect() };
        let t = "arn:aws:sns:us-east-1:000000000000:plain";
        sns.handle(&q(&[("Action", "CreateTopic"), ("Name", "plain")])).unwrap();
        // https and non-loopback endpoints are refused (SSRF guard, no TLS)
        assert!(sns.handle(&q(&[("Action", "Subscribe"), ("TopicArn", t), ("Protocol", "https"), ("Endpoint", "https://127.0.0.1:9/x")])).is_err());
        assert!(sns.handle(&q(&[("Action", "Subscribe"), ("TopicArn", t), ("Protocol", "http"), ("Endpoint", "http://10.0.0.5:9000/hook")])).is_err());
        // subscribing returns the SubscriptionConfirmation ride for the endpoint to confirm
        let (v, conf) = sns.handle(&q(&[("Action", "Subscribe"), ("TopicArn", t), ("Protocol", "http"), ("Endpoint", "http://127.0.0.1:9911/hook")])).unwrap();
        assert_eq!(conf.len(), 1);
        assert_eq!(conf[0].protocol, "http");
        let body: Value = serde_json::from_str(&conf[0].body).unwrap();
        assert_eq!(body["Type"], "SubscriptionConfirmation");
        assert!(body["SubscribeURL"].as_str().unwrap().contains("Action=ConfirmSubscription"));
        let tok = body["Token"].as_str().unwrap().to_string();
        // pending: Publish delivers nothing to the unconfirmed http subscription
        let arn = v["SubscriptionArn"].as_str().unwrap().to_string();
        let (_, ds) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", t), ("Message", "m1")])).unwrap();
        assert!(ds.is_empty());
        // GetSubscriptionAttributes shows PendingConfirmation
        let (a, _) = sns.handle(&q(&[("Action", "GetSubscriptionAttributes"), ("SubscriptionArn", arn.as_str())])).unwrap();
        let m = &a["Attributes"]["__entries"];
        assert_eq!(m["PendingConfirmation"], "true");
        // the SubscribeURL is a real URL against the local endpoint, GET-friendly
        let url = body["SubscribeURL"].as_str().unwrap().to_string();
        assert!(url.starts_with(crate::endpoint().as_str()));
        let tok2 = url.split("Token=").nth(1).unwrap().to_string();
        assert_eq!(tok2, tok);
        // a wrong token is refused; the right one activates the subscription
        assert!(sns.handle(&q(&[("Action", "ConfirmSubscription"), ("TopicArn", t), ("Token", "bogus")])).is_err());
        let (c, _) = sns.handle(&q(&[("Action", "ConfirmSubscription"), ("TopicArn", t), ("Token", tok.as_str())])).unwrap();
        assert_eq!(c["SubscriptionArn"], arn.as_str());
        // now Publish delivers the notification envelope to the http endpoint
        let (_, ds) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", t), ("Message", "hello")])).unwrap();
        assert_eq!(ds.len(), 1);
        assert_eq!(ds[0].protocol, "http");
        let n: Value = serde_json::from_str(&ds[0].body).unwrap();
        assert_eq!(n["Type"], "Notification");
        assert_eq!(n["Message"], "hello");
        // confirming twice is an error (the token is one-time)
        assert!(sns.handle(&q(&[("Action", "ConfirmSubscription"), ("TopicArn", t), ("Token", tok.as_str())])).is_err());
    }

    #[test]
    fn fifo_topic_rules_and_dedup() {
        let mut sns = Sns::default();
        let q = |pairs: &[(&str, &str)]| -> Q { pairs.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect() };
        // Name/attribute mismatch rejected
        assert_eq!(sns.handle(&q(&[("Action", "CreateTopic"), ("Name", "bad.fifo")])).unwrap_err().code, "InvalidParameter");
        assert_eq!(sns.handle(&q(&[("Action", "CreateTopic"), ("Name", "bad"), ("Attributes.entry.1.key", "FifoTopic"), ("Attributes.entry.1.value", "true")])).unwrap_err().code, "InvalidParameter");
        // Valid FIFO topic with explicit dedup
        let (v, _) = sns.handle(&q(&[("Action", "CreateTopic"), ("Name", "ord.fifo"), ("Attributes.entry.1.key", "FifoTopic"), ("Attributes.entry.1.value", "true")])).unwrap();
        let tarn = v["TopicArn"].as_str().unwrap().to_string();
        assert!(sns.is_fifo(&tarn));
        sns.handle(&q(&[("Action", "Subscribe"), ("TopicArn", &tarn), ("Protocol", "sqs"), ("Endpoint", "arn:aws:sqs:us-east-1:000000000000:q.fifo")])).unwrap();
        // Missing MessageGroupId or MessageDeduplicationId
        assert_eq!(sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn), ("Message", "m1")])).unwrap_err().code, "InvalidParameter");
        assert_eq!(sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn), ("Message", "m1"), ("MessageGroupId", "g1")])).unwrap_err().code, "InvalidParameter");
        // First publish delivers; duplicate within window returns same MessageId and delivers nothing
        let (p1, d1) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn), ("Message", "m1"), ("MessageGroupId", "g1"), ("MessageDeduplicationId", "d1")])).unwrap();
        assert_eq!(d1.len(), 1);
        assert_eq!(d1[0].group.as_deref(), Some("g1"));
        assert_eq!(d1[0].dedup.as_deref(), Some("d1"));
        let (p2, d2) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn), ("Message", "m1"), ("MessageGroupId", "g1"), ("MessageDeduplicationId", "d1")])).unwrap();
        assert_eq!(p1["MessageId"], p2["MessageId"]);
        assert!(d2.is_empty());
        // ContentBasedDeduplication hashes message body
        let (v2, _) = sns.handle(&q(&[
            ("Action", "CreateTopic"), ("Name", "cbd.fifo"),
            ("Attributes.entry.1.key", "FifoTopic"), ("Attributes.entry.1.value", "true"),
            ("Attributes.entry.2.key", "ContentBasedDeduplication"), ("Attributes.entry.2.value", "true"),
        ])).unwrap();
        let tarn2 = v2["TopicArn"].as_str().unwrap().to_string();
        sns.handle(&q(&[("Action", "Subscribe"), ("TopicArn", &tarn2), ("Protocol", "sqs"), ("Endpoint", "arn:aws:sqs:us-east-1:000000000000:q.fifo")])).unwrap();
        let (c1, cd1) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn2), ("Message", "same"), ("MessageGroupId", "g1")])).unwrap();
        let (c2, cd2) = sns.handle(&q(&[("Action", "Publish"), ("TopicArn", &tarn2), ("Message", "same"), ("MessageGroupId", "g1")])).unwrap();
        assert_eq!(cd1.len(), 1);
        assert!(cd2.is_empty());
        assert_eq!(c1["MessageId"], c2["MessageId"]);
        // DeleteTopic clears dedup cache for that topic
        sns.handle(&q(&[("Action", "DeleteTopic"), ("TopicArn", &tarn)])).unwrap();
        assert!(!sns.dedup.keys().any(|k| k.starts_with(&format!("{tarn}:"))));
    }
}
