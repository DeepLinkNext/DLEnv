//! Durable preparation assignments and queue dependencies in the Server database.
//! No downloads or RPCs occur inside these transactions.
use super::*;
use uenv_common::ports::Clock;

pub(super) fn initialize(db: &Connection) -> Result<()> {
    db.execute_batch("CREATE TABLE IF NOT EXISTS preparations(preparation_id TEXT NOT NULL,worker_id TEXT NOT NULL,worker_instance TEXT NOT NULL,generation INTEGER NOT NULL,request TEXT NOT NULL,state TEXT NOT NULL,error_code TEXT,updated_at_ms INTEGER NOT NULL,PRIMARY KEY(preparation_id,worker_id));
        CREATE TABLE IF NOT EXISTS preparation_waiters(episode_id TEXT PRIMARY KEY,preparation_id TEXT NOT NULL,worker_id TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS preparation_waiter_selection ON preparation_waiters(preparation_id,worker_id);
        CREATE TABLE IF NOT EXISTS preparation_retries(preparation_id TEXT NOT NULL,worker_id TEXT NOT NULL,worker_instance TEXT NOT NULL,failures INTEGER NOT NULL,PRIMARY KEY(preparation_id,worker_id,worker_instance));
        CREATE TABLE IF NOT EXISTS resource_warmups(intent_id TEXT PRIMARY KEY,request TEXT NOT NULL,deadline_at_ms INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS resource_warmup_dependencies(intent_id TEXT NOT NULL,preparation_id TEXT NOT NULL,worker_id TEXT NOT NULL,PRIMARY KEY(intent_id,preparation_id,worker_id));
        CREATE INDEX IF NOT EXISTS resource_warmup_dependency_selection ON resource_warmup_dependencies(preparation_id,worker_id,intent_id);").map_err(db_error)
}

pub(super) fn ready(db: &Connection, plan: &Value, worker: &Value) -> Result<bool> {
    let Some(selection) = uenv_common::preparation::selection(plan)? else {
        return Ok(true);
    };
    let key = uenv_common::preparation::key(&selection)?;
    let Some(instance) = worker["instance_id"].as_str() else {
        return Ok(false);
    };
    db.query_row("SELECT EXISTS(SELECT 1 FROM preparations WHERE preparation_id=? AND worker_id=? AND worker_instance=? AND state='ready')",
        params![key,string(worker,"worker_id")?,instance],|r| r.get(0)).map_err(db_error)
}

pub(super) fn assign(db: &mut Connection, now: u64) -> Result<()> {
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let workers = worker_snapshots_in(&tx)?;
    tx.execute("DELETE FROM preparation_waiters WHERE episode_id NOT IN (SELECT episode_id FROM episodes WHERE state IN ('queued','resuming','dispatched') AND json_extract(plan,'$.deadline_at_ms')>?)",[now]).map_err(db_error)?;
    // A process restart invalidates readiness, not immutable downloaded objects.
    tx.execute("DELETE FROM preparation_waiters WHERE EXISTS(SELECT 1 FROM preparations p LEFT JOIN workers w ON w.worker_id=p.worker_id WHERE p.preparation_id=preparation_waiters.preparation_id AND p.worker_id=preparation_waiters.worker_id AND (w.worker_id IS NULL OR p.worker_instance<>json_extract(w.registration,'$.instance_id') OR w.seen_at_ms+15000<? OR p.state='cancelled'))",[now]).map_err(db_error)?;
    // Only transient failures retry, with a bounded count and backoff. Fixed
    // publication/compatibility errors stay visible until the caller cancels.
    tx.execute("DELETE FROM preparation_waiters WHERE EXISTS(
        SELECT 1 FROM preparations p LEFT JOIN preparation_retries r ON r.preparation_id=p.preparation_id AND r.worker_id=p.worker_id AND r.worker_instance=p.worker_instance
        WHERE p.preparation_id=preparation_waiters.preparation_id AND p.worker_id=preparation_waiters.worker_id
        AND p.state='failed' AND p.error_code IN ('RESOURCE_CACHE_INVALIDATED','IMAGE_PREPARATION_FAILED','IMAGE_INSPECTION_FAILED','COMPONENT_METADATA_UNAVAILABLE')
        AND (p.error_code='RESOURCE_CACHE_INVALIDATED' OR COALESCE(r.failures,0)<3) AND p.updated_at_ms+1000<=?)",[now]).map_err(db_error)?;
    let demand: Vec<(String, Option<String>)> = tx.prepare("SELECT e.plan,CASE WHEN e.state='dispatched' THEN e.worker_id ELSE NULL END FROM episodes e LEFT JOIN managed_records m ON m.kind='run' AND m.id=e.run_id LEFT JOIN workspace_turns t ON t.workspace_id=COALESCE(json_extract(m.registration,'$.workspace_id'),'') WHERE e.state IN ('queued','resuming','dispatched') AND json_extract(e.plan,'$.deadline_at_ms')>? AND NOT EXISTS(SELECT 1 FROM preparation_waiters w JOIN preparations p ON p.preparation_id=w.preparation_id AND p.worker_id=w.worker_id WHERE w.episode_id=e.episode_id AND p.state<>'failed') ORDER BY COALESCE(t.turn,0),e.rowid LIMIT 256")
        .map_err(db_error)?.query_map([now],|r|Ok((r.get(0)?,r.get(1)?))).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
    // Dispatch reserves a lease before Worker admission. A cache invalidation
    // must retain preparation demand on that owner until cancellation/terminal
    // state, without moving the lease or creating another execution attempt.
    for (raw, reserved_worker) in demand {
        let plan = decode(raw)?;
        let Some(selection) = uenv_common::preparation::selection(&plan)? else {
            continue;
        };
        let key = uenv_common::preparation::key(&selection)?;
        let model_workers = management::model_credential_workers(&tx, string(&plan, "run_id")?)?;
        let mut candidates = Vec::new();
        for snapshot in &workers {
            let Some(capacity) = crate::domain::worker_capacity::current_capacity(snapshot, now)?
            else {
                continue;
            };
            let worker = capacity.registration;
            if !management::model_credential_worker_allowed(model_workers.as_deref(), worker) {
                continue;
            }
            if !crate::domain::resource_fit::compatible(worker, &plan) {
                continue;
            }
            if !crate::domain::resource_fit::fits(
                &worker["resource_capacity"],
                &[crate::domain::resource_fit::allocation(
                    worker,
                    &plan,
                    &plan["backend"]["resources"],
                )],
            )? {
                continue;
            }
            let Some(instance) = worker["instance_id"].as_str() else {
                continue;
            };
            let slots = worker["preparation_slots"].as_u64().unwrap_or(0);
            if slots == 0 {
                continue;
            }
            let id = string(worker, "worker_id")?;
            if reserved_worker.as_deref().is_some_and(|owner| owner != id) {
                continue;
            }
            let old: Option<(String,String,u64)> = tx.query_row("SELECT state,worker_instance,generation FROM preparations WHERE preparation_id=? AND worker_id=?",params![key,id],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).optional().map_err(db_error)?;
            let same = old.as_ref().is_some_and(|(_, i, _)| i == instance);
            let state = old.as_ref().filter(|_| same).map(|(s, _, _)| s.as_str());
            if state == Some("failed") {
                let retry: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM preparations p LEFT JOIN preparation_retries r ON r.preparation_id=p.preparation_id AND r.worker_id=p.worker_id AND r.worker_instance=p.worker_instance WHERE p.preparation_id=? AND p.worker_id=? AND p.error_code IN ('RESOURCE_CACHE_INVALIDATED','IMAGE_PREPARATION_FAILED','IMAGE_INSPECTION_FAILED','COMPONENT_METADATA_UNAVAILABLE') AND (p.error_code='RESOURCE_CACHE_INVALIDATED' OR COALESCE(r.failures,0)<3) AND p.updated_at_ms+1000<=?)",params![key,id,now],|r|r.get(0)).map_err(db_error)?;
                if !retry {
                    continue;
                }
            }
            let is_ready = state == Some("ready");
            if !is_ready && !quota::preparation_available(&tx, string(&plan, "run_id")?)? {
                continue;
            }
            let load: u64 = tx.query_row("SELECT count(*) FROM preparations WHERE worker_id=? AND worker_instance=? AND state IN ('pending','preparing')",params![id,instance],|r|r.get(0)).map_err(db_error)?;
            if !matches!(state, Some("ready" | "pending" | "preparing")) && load >= slots * 2 {
                continue;
            }
            let generation = old.as_ref().map_or(1, |(_, _, g)| {
                if same && !matches!(state, Some("cancelled" | "cancelling" | "failed")) {
                    *g
                } else {
                    g + 1
                }
            });
            candidates.push((
                !is_ready,
                load,
                capacity.effective_load,
                id.to_owned(),
                instance.to_owned(),
                generation,
                state.map(str::to_owned),
            ));
        }
        candidates.sort();
        let Some((_, _, _, worker, instance, generation, state)) = candidates.into_iter().next()
        else {
            continue;
        };
        let deadline = u64_field(&plan, "deadline_at_ms")?;
        let request = json!({"preparation_id":key,"worker_id":worker,"worker_instance":instance,"generation":generation,"selection":selection,"deadline_at_ms":deadline});
        if !matches!(state.as_deref(), Some("pending" | "preparing" | "ready")) {
            tx.execute("INSERT INTO preparations VALUES(?,?,?,?,?,'pending',NULL,?) ON CONFLICT(preparation_id,worker_id) DO UPDATE SET worker_instance=excluded.worker_instance,generation=excluded.generation,request=excluded.request,state='pending',error_code=NULL,updated_at_ms=excluded.updated_at_ms",
                params![key,worker,instance,generation,encode(&request)?,now]).map_err(db_error)?;
        }
        tx.execute("UPDATE preparations SET request=json_set(request,'$.deadline_at_ms',MAX(json_extract(request,'$.deadline_at_ms'),?)) WHERE preparation_id=? AND worker_id=?",params![deadline,key,worker]).map_err(db_error)?;
        tx.execute("INSERT INTO preparation_waiters VALUES(?,?,?) ON CONFLICT(episode_id) DO UPDATE SET preparation_id=excluded.preparation_id,worker_id=excluded.worker_id",params![string(&plan,"episode_id")?,key,worker]).map_err(db_error)?;
    }
    // A restarted process reconstructs active administrator/startup intents
    // through the same generation-fenced assignments as task demand.
    tx.execute("UPDATE preparations SET worker_instance=(SELECT json_extract(registration,'$.instance_id') FROM workers WHERE worker_id=preparations.worker_id),generation=generation+1,
        request=json_set(request,'$.worker_instance',(SELECT json_extract(registration,'$.instance_id') FROM workers WHERE worker_id=preparations.worker_id),'$.generation',generation+1),state='waiting',error_code=NULL,updated_at_ms=?
        WHERE EXISTS(SELECT 1 FROM workers w WHERE w.worker_id=preparations.worker_id AND json_extract(w.registration,'$.instance_id') IS NOT NULL AND json_extract(w.registration,'$.instance_id')<>preparations.worker_instance)
        AND EXISTS(SELECT 1 FROM resource_warmup_dependencies d JOIN resource_warmups r ON r.intent_id=d.intent_id WHERE d.preparation_id=preparations.preparation_id AND d.worker_id=preparations.worker_id AND r.deadline_at_ms>?)",params![now,now]).map_err(db_error)?;
    tx.execute("UPDATE preparations SET generation=generation+1,request=json_set(request,'$.generation',generation+1),state='waiting',error_code=NULL,updated_at_ms=?
        WHERE state='failed' AND error_code IN ('RESOURCE_CACHE_INVALIDATED','IMAGE_PREPARATION_FAILED','IMAGE_INSPECTION_FAILED','COMPONENT_METADATA_UNAVAILABLE') AND updated_at_ms+1000<=?
        AND (error_code='RESOURCE_CACHE_INVALIDATED' OR COALESCE((SELECT failures FROM preparation_retries r WHERE r.preparation_id=preparations.preparation_id AND r.worker_id=preparations.worker_id AND r.worker_instance=preparations.worker_instance),0)<3)
        AND EXISTS(SELECT 1 FROM resource_warmup_dependencies d JOIN resource_warmups r ON r.intent_id=d.intent_id WHERE d.preparation_id=preparations.preparation_id AND d.worker_id=preparations.worker_id AND r.deadline_at_ms>?)",params![now,now,now]).map_err(db_error)?;
    // Warmup is a bounded dependency in the same queue, after queued task demand.
    for snapshot in &workers {
        let Some(capacity) = crate::domain::worker_capacity::current_capacity(snapshot, now)?
        else {
            continue;
        };
        let worker = capacity.registration;
        let id = string(worker, "worker_id")?;
        let Some(instance) = worker["instance_id"].as_str() else {
            continue;
        };
        let limit = worker["preparation_slots"].as_u64().unwrap_or(0) * 2;
        tx.execute("UPDATE preparations SET state='pending' WHERE rowid IN (
            SELECT rowid FROM preparations WHERE worker_id=? AND worker_instance=? AND state='waiting'
            ORDER BY updated_at_ms LIMIT MAX(0,?- (SELECT count(*) FROM preparations WHERE worker_id=? AND worker_instance=? AND state IN ('pending','preparing'))))",
            params![id,instance,limit,id,instance]).map_err(db_error)?;
    }
    tx.execute("UPDATE preparations SET state='cancelling' WHERE state IN ('waiting','pending','preparing') AND (json_extract(request,'$.deadline_at_ms')<=? OR (
        NOT EXISTS(SELECT 1 FROM preparation_waiters w WHERE w.preparation_id=preparations.preparation_id AND w.worker_id=preparations.worker_id)
        AND NOT EXISTS(SELECT 1 FROM resource_warmup_dependencies d JOIN resource_warmups r ON r.intent_id=d.intent_id
            WHERE d.preparation_id=preparations.preparation_id AND d.worker_id=preparations.worker_id AND r.deadline_at_ms>?)))",params![now,now]).map_err(db_error)?;
    tx.commit().map_err(db_error)
}

pub(super) fn warm(db: &mut Connection, request: &Value, now: u64) -> Result<Value> {
    let tx = db
        .transaction_with_behavior(TransactionBehavior::Immediate)
        .map_err(db_error)?;
    let intent = string(request, "intent_id")?;
    let encoded = encode(request)?;
    let existing: Option<String> = tx
        .query_row(
            "SELECT request FROM resource_warmups WHERE intent_id=?",
            [intent],
            |r| r.get(0),
        )
        .optional()
        .map_err(db_error)?;
    if let Some(existing) = existing {
        if existing != encoded {
            return Err(ControlError::new("WARMUP_IDENTITY_CONFLICT"));
        }
        return warmup_status(&tx, intent);
    }
    let deadline = now.saturating_add(21_600_000);
    let workers = worker_snapshots_in(&tx)?;
    tx.execute(
        "INSERT INTO resource_warmups VALUES(?,?,?)",
        params![intent, encoded, deadline],
    )
    .map_err(db_error)?;
    for target in request["worker_ids"].as_array().unwrap() {
        let worker = workers
            .iter()
            .map(|w| &w["registration"])
            .find(|w| w["worker_id"] == *target)
            .ok_or_else(|| ControlError::new("WORKER_NOT_REGISTERED"))?;
        let id = string(worker, "worker_id")?;
        let instance = string(worker, "instance_id")?;
        let mut matched = false;
        for selection in request["selections"].as_array().unwrap() {
            if !worker["components"]
                .as_array()
                .unwrap()
                .contains(&selection["backend"])
            {
                continue;
            }
            matched = true;
            let key = uenv_common::preparation::key(selection)?;
            let old: Option<(u64,String,String)> = tx.query_row("SELECT generation,worker_instance,state FROM preparations WHERE preparation_id=? AND worker_id=?",params![key,id],|r| Ok((r.get(0)?,r.get(1)?,r.get(2)?))).optional().map_err(db_error)?;
            let reuse = old.as_ref().is_some_and(|(_, i, s)| {
                i == instance && matches!(s.as_str(), "waiting" | "pending" | "preparing" | "ready")
            });
            if !reuse {
                let generation = old.as_ref().map_or(1, |(g, _, _)| g + 1);
                let command = json!({"preparation_id":key,"worker_id":id,"worker_instance":instance,"generation":generation,"selection":selection,"deadline_at_ms":deadline});
                tx.execute("INSERT INTO preparations VALUES(?,?,?,?,?,'waiting',NULL,?) ON CONFLICT(preparation_id,worker_id) DO UPDATE SET worker_instance=excluded.worker_instance,generation=excluded.generation,request=excluded.request,state='waiting',error_code=NULL,updated_at_ms=excluded.updated_at_ms",
                    params![key,id,instance,generation,encode(&command)?,now]).map_err(db_error)?;
            }
            tx.execute("UPDATE preparations SET request=json_set(request,'$.deadline_at_ms',MAX(json_extract(request,'$.deadline_at_ms'),?)) WHERE preparation_id=? AND worker_id=?",params![deadline,key,id]).map_err(db_error)?;
            tx.execute(
                "INSERT OR IGNORE INTO resource_warmup_dependencies VALUES(?,?,?)",
                params![intent, key, id],
            )
            .map_err(db_error)?;
        }
        if !matched {
            return Err(ControlError::new("WARMUP_BACKEND_UNAVAILABLE"));
        }
    }
    tx.commit().map_err(db_error)?;
    warmup_status(db, intent)
}

pub(super) fn warmup_status(db: &Connection, intent: &str) -> Result<Value> {
    let exists: bool = db
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM resource_warmups WHERE intent_id=?)",
            [intent],
            |r| r.get(0),
        )
        .map_err(db_error)?;
    if !exists {
        return Err(ControlError::new("WARMUP_NOT_FOUND"));
    }
    let mut statement=db.prepare("SELECT p.request,CASE WHEN p.state NOT IN ('ready','failed','cancelled') AND r.deadline_at_ms<=? THEN 'cancelled'
        WHEN p.state='failed' AND r.deadline_at_ms>? AND p.error_code IN ('RESOURCE_CACHE_INVALIDATED','IMAGE_PREPARATION_FAILED','IMAGE_INSPECTION_FAILED','COMPONENT_METADATA_UNAVAILABLE')
        AND (p.error_code='RESOURCE_CACHE_INVALIDATED' OR COALESCE((SELECT failures FROM preparation_retries t WHERE t.preparation_id=p.preparation_id AND t.worker_id=p.worker_id AND t.worker_instance=p.worker_instance),0)<3) THEN 'pending'
        ELSE p.state END,p.error_code FROM resource_warmup_dependencies d JOIN resource_warmups r ON r.intent_id=d.intent_id JOIN preparations p ON p.preparation_id=d.preparation_id AND p.worker_id=d.worker_id WHERE d.intent_id=? ORDER BY p.worker_id,p.preparation_id").map_err(db_error)?;
    let rows = statement
        .query_map(
            params![
                uenv_common::ports::SystemClock.unix_time_ms(),
                uenv_common::ports::SystemClock.unix_time_ms(),
                intent
            ],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .map_err(db_error)?;
    let mut reports = Vec::new();
    for row in rows {
        let (request, state, error) = row.map_err(db_error)?;
        let mut value = decode(request)?;
        value.as_object_mut().unwrap().remove("selection");
        value.as_object_mut().unwrap().remove("deadline_at_ms");
        value["state"] = json!(match state.as_str() {
            "waiting" => "pending",
            "cancelling" => "preparing",
            other => other,
        });
        if let Some(error) = error {
            value["error_code"] = json!(error);
        }
        reports.push(value);
    }
    Ok(json!({"intent_id":intent,"preparations":reports}))
}

pub(super) fn commands(db: &Connection, worker: &str) -> Result<Vec<(Value, bool)>> {
    let rows: Vec<(String,String)> = db.prepare("SELECT request,state FROM preparations WHERE worker_id=? AND state IN ('pending','preparing','cancelling') AND EXISTS(SELECT 1 FROM workers w WHERE w.worker_id=preparations.worker_id AND json_extract(w.registration,'$.instance_id')=preparations.worker_instance)").map_err(db_error)?
        .query_map([worker],|r|Ok((r.get(0)?,r.get(1)?))).map_err(db_error)?.collect::<std::result::Result<_,_>>().map_err(db_error)?;
    rows.into_iter()
        .map(|(request, state)| Ok((decode(request)?, state == "cancelling")))
        .collect()
}

pub(super) fn report(db: &Connection, worker: &str, report: &Value, now: u64) -> Result<()> {
    if report["worker_id"] != worker {
        return Err(ControlError::new("WORKER_IDENTITY_MISMATCH"));
    }
    let transaction = db.unchecked_transaction().map_err(db_error)?;
    let db = &transaction;
    // Late outcomes are acknowledged but cannot resurrect a cancelled generation.
    let changed = db.execute("UPDATE preparations SET state=?,error_code=?,updated_at_ms=? WHERE preparation_id=? AND worker_id=? AND worker_instance=? AND generation=? AND (state IN ('pending','preparing') OR (state='ready' AND ?='failed')) AND EXISTS(SELECT 1 FROM workers w WHERE w.worker_id=preparations.worker_id AND json_extract(w.registration,'$.instance_id')=preparations.worker_instance)",
        params![string(report,"state")?,report["error_code"].as_str(),now,string(report,"preparation_id")?,worker,string(report,"worker_instance")?,u64_field(report,"generation")?,string(report,"state")?]).map_err(db_error)?;
    if changed > 0
        && report["state"] == "failed"
        && report["error_code"] != "RESOURCE_CACHE_INVALIDATED"
    {
        db.execute("INSERT INTO preparation_retries VALUES(?,?,?,1) ON CONFLICT(preparation_id,worker_id,worker_instance) DO UPDATE SET failures=failures+1",
            params![string(report,"preparation_id")?,worker,string(report,"worker_instance")?]).map_err(db_error)?;
    }
    if report["state"] == "cancelled" {
        db.execute("UPDATE preparations SET state='cancelled' WHERE preparation_id=? AND worker_id=? AND worker_instance=? AND generation=? AND state='cancelling'",params![string(report,"preparation_id")?,worker,string(report,"worker_instance")?,u64_field(report,"generation")?]).map_err(db_error)?;
    }
    transaction.commit().map_err(db_error)
}

pub(super) fn failure(db: &Connection, episode: &str) -> Result<Option<String>> {
    db.query_row("SELECT p.error_code FROM preparation_waiters d JOIN preparations p ON p.preparation_id=d.preparation_id AND p.worker_id=d.worker_id JOIN workers w ON w.worker_id=p.worker_id WHERE d.episode_id=? AND p.state='failed' AND p.worker_instance=json_extract(w.registration,'$.instance_id')", [episode], |row| row.get(0)).optional().map_err(db_error).map(Option::flatten)
}

pub(super) fn counts(db: &Connection, run: &str) -> Result<Vec<Value>> {
    let mut statement = db.prepare("WITH stages AS (
        SELECT CASE WHEN json_extract(e.plan,'$.execution_kind')='instance_interaction' THEN 'ready'
          WHEN p.worker_instance<>json_extract(w.registration,'$.instance_id') THEN 'waiting'
          WHEN p.state='ready' THEN 'ready' WHEN p.state='preparing' THEN 'preparing'
          WHEN p.state='failed' THEN 'failed' ELSE 'waiting' END AS stage,
          CASE WHEN p.worker_instance=json_extract(w.registration,'$.instance_id') AND p.state='failed' THEN p.error_code END AS error,
          COALESCE(r.failures,0) AS failures
        FROM episodes e LEFT JOIN preparation_waiters d ON d.episode_id=e.episode_id
        LEFT JOIN preparations p ON p.preparation_id=d.preparation_id AND p.worker_id=d.worker_id
        LEFT JOIN workers w ON w.worker_id=p.worker_id
        LEFT JOIN preparation_retries r ON r.preparation_id=p.preparation_id AND r.worker_id=p.worker_id AND r.worker_instance=p.worker_instance
        WHERE e.run_id=? AND e.state IN ('queued','resuming'))
        SELECT stage,error,MAX(failures),count(*) FROM stages GROUP BY stage,error ORDER BY stage,error").map_err(db_error)?;
    statement
        .query_map([run], |r| {
            let mut value =
                json!({"state":r.get::<_,String>(0)?,"episode_count":r.get::<_,u64>(3)?});
            if let Some(error) = r.get::<_, Option<String>>(1)? {
                value["error_code"] = json!(error);
                value["failure_count"] = json!(r.get::<_, u64>(2)?);
            }
            Ok(value)
        })
        .map_err(db_error)?
        .collect::<std::result::Result<_, _>>()
        .map_err(db_error)
}
