//! One baseline per active phase, including the sample shared by adjacent phases.
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Instant;
use uenv_runtime::backends::{ActivityCounters, Device, IoCounters, MAX_IO_DEVICES};

const MAX_GAP_US: u64 = 2_000_000;
const MIN_RATE_WINDOW_US: u64 = 100_000;

#[derive(Default)]
struct Coverage {
    windows: u64,
    measured_us: u64,
    incomplete: bool,
}

impl Coverage {
    fn observe(&mut self, elapsed: u64, valid: bool) {
        self.incomplete |= !valid || elapsed > MAX_GAP_US;
        if valid {
            self.windows += 1;
            self.measured_us += elapsed;
        }
    }

    fn value(&self, phase_complete: bool) -> Value {
        json!({
            "windows": self.windows,
            "measured_us": self.measured_us,
            "complete": phase_complete && !self.incomplete && self.windows > 0
        })
    }
}

// Millicores use eighths of each power-of-two range, with exact small bins.
// The histogram is bounded by the integer scale and weighted by covered time.
#[derive(Default)]
struct CpuRates {
    histogram: BTreeMap<u64, u64>,
    window_us: u64,
    max_millicores: u64,
}

impl CpuRates {
    fn record(&mut self, usage: u64, elapsed: u64) {
        let millicores = per_second(usage, elapsed) / 1000;
        let step = 1 << (60_u32.saturating_sub(millicores.leading_zeros()));
        let bucket = (millicores | (step - 1)).min(i64::MAX as u64);
        *self.histogram.entry(bucket).or_default() += elapsed;
        self.window_us += elapsed;
        self.max_millicores = self.max_millicores.max(millicores);
    }

    fn p95(&self) -> Option<u64> {
        let target = self.window_us - self.window_us / 20;
        let mut elapsed = 0;
        self.histogram.iter().find_map(|(bound, duration)| {
            elapsed += duration;
            (elapsed >= target).then_some((*bound).min(self.max_millicores))
        })
    }
}

#[derive(Default)]
struct Cpu {
    coverage: Coverage,
    usage_us: u64,
    throttled_periods: Option<u64>,
    throttled_us: Option<u64>,
    pool_throttled: Option<bool>,
    throttle_incomplete: bool,
    pool_incomplete: bool,
    rates: CpuRates,
}

#[derive(Default)]
struct DeviceSummary {
    totals: IoCounters,
    peaks: IoCounters,
    rate_observed: bool,
}

#[derive(Default)]
struct Io {
    coverage: Coverage,
    per_device: BTreeMap<Device, DeviceSummary>,
    rate_windows: u64,
}

#[derive(Default)]
struct Pressure {
    coverage: Coverage,
    some_us: u64,
    full_us: u64,
}

#[derive(Default)]
struct Stage {
    duration_us: u64,
    intervals: u64,
    max_gap_us: u64,
    incomplete: bool,
    cpu: Cpu,
    io: Io,
    pressure: Pressure,
    checkpoint_payload_bytes: Option<u64>,
    restored_workspace_payload_bytes: Option<u64>,
}

#[derive(Default)]
pub(super) struct PhaseActivity {
    active: Option<(&'static str, Instant)>,
    last: Option<(Instant, ActivityCounters)>,
    stages: BTreeMap<&'static str, Stage>,
}

fn micros(before: Instant, after: Instant) -> u64 {
    after
        .saturating_duration_since(before)
        .as_micros()
        .min(i64::MAX as u128) as u64
}

fn per_second(count: u64, elapsed_us: u64) -> u64 {
    (u128::from(count) * 1_000_000 / u128::from(elapsed_us)).min(i64::MAX as u128) as u64
}

fn difference(before: Option<u64>, after: Option<u64>) -> Option<u64> {
    after?.checked_sub(before?)
}

fn add(total: &mut Option<u64>, delta: u64) {
    *total = Some(
        total
            .unwrap_or(0)
            .saturating_add(delta)
            .min(i64::MAX as u64),
    );
}

impl Cpu {
    fn record(&mut self, before: &ActivityCounters, after: &ActivityCounters, elapsed: u64) {
        let usage = difference(
            before.cpu.map(|s| s.usage_us),
            after.cpu.map(|s| s.usage_us),
        );
        self.coverage.observe(elapsed, usage.is_some());
        if let Some(usage) = usage {
            self.usage_us = self.usage_us.saturating_add(usage).min(i64::MAX as u64);
            if (MIN_RATE_WINDOW_US..=MAX_GAP_US).contains(&elapsed) {
                self.rates.record(usage, elapsed);
            }
        }
        let periods = difference(
            before.cpu.and_then(|s| s.throttled_periods),
            after.cpu.and_then(|s| s.throttled_periods),
        );
        let throttled_us = difference(
            before.cpu.and_then(|s| s.throttled_us),
            after.cpu.and_then(|s| s.throttled_us),
        );
        self.throttle_incomplete |= periods.is_none() || throttled_us.is_none();
        if let Some(delta) = periods {
            add(&mut self.throttled_periods, delta);
        }
        if let Some(delta) = throttled_us {
            add(&mut self.throttled_us, delta);
        }
        if let Some(delta) = difference(before.pool_throttled_periods, after.pool_throttled_periods)
        {
            self.pool_throttled = Some(self.pool_throttled.unwrap_or(false) || delta > 0);
        } else {
            self.pool_incomplete = true;
        }
    }

    fn value(&self, complete: bool) -> Value {
        let mut value = json!({"coverage":self.coverage.value(complete), "rate_window_us":self.rates.window_us});
        if self.coverage.windows > 0 {
            value["usage_us"] = json!(self.usage_us);
        }
        if let Some(p95) = self.rates.p95() {
            value["p95_millicores"] = json!(p95);
            value["max_millicores"] = json!(self.rates.max_millicores);
        }
        if let Some(delta) = self.throttled_periods {
            value["throttled_periods"] = json!(delta);
        }
        if let Some(delta) = self.throttled_us {
            value["throttled_us"] = json!(delta);
        }
        if self.throttled_periods.unwrap_or(0) > 0 || self.throttled_us.unwrap_or(0) > 0 {
            value["throttled"] = json!(true);
        } else if complete
            && self.coverage.windows > 0
            && !self.throttle_incomplete
            && !self.coverage.incomplete
        {
            value["throttled"] = json!(false);
        }
        if self.pool_throttled == Some(true)
            || (complete
                && !self.pool_incomplete
                && !self.coverage.incomplete
                && self.pool_throttled.is_some())
        {
            value["pool_throttled"] = json!(self.pool_throttled);
        }
        value
    }
}

impl Io {
    fn record(&mut self, before: &ActivityCounters, after: &ActivityCounters, elapsed: u64) {
        let Some(deltas) = self.deltas(before, after) else {
            self.coverage.observe(elapsed, false);
            return;
        };
        self.coverage.observe(elapsed, true);
        let rate_window = (MIN_RATE_WINDOW_US..=MAX_GAP_US).contains(&elapsed);
        if rate_window {
            self.rate_windows += 1;
        }
        for (device, delta) in deltas {
            let row = self.per_device.entry(device).or_default();
            row.rate_observed |= rate_window;
            for (total, peak, delta) in [
                (
                    &mut row.totals.read_bytes,
                    &mut row.peaks.read_bytes,
                    delta.read_bytes,
                ),
                (
                    &mut row.totals.write_bytes,
                    &mut row.peaks.write_bytes,
                    delta.write_bytes,
                ),
                (
                    &mut row.totals.read_ops,
                    &mut row.peaks.read_ops,
                    delta.read_ops,
                ),
                (
                    &mut row.totals.write_ops,
                    &mut row.peaks.write_ops,
                    delta.write_ops,
                ),
            ] {
                *total = total.saturating_add(delta).min(i64::MAX as u64);
                if rate_window {
                    *peak = (*peak).max(per_second(delta, elapsed));
                }
            }
        }
    }

    fn deltas(
        &self,
        before: &ActivityCounters,
        after: &ActivityCounters,
    ) -> Option<Vec<(Device, IoCounters)>> {
        let (before, after) = before.io.as_ref().zip(after.io.as_ref())?;
        if before.keys().any(|device| !after.contains_key(device))
            || self.per_device.len()
                + after
                    .keys()
                    .filter(|device| !self.per_device.contains_key(device))
                    .count()
                > MAX_IO_DEVICES
        {
            return None;
        }
        after
            .iter()
            .map(|(device, current)| {
                // io.stat starts listing a device when the cgroup first issues I/O to it.
                let prior = before.get(device).copied().unwrap_or_default();
                Some((
                    *device,
                    IoCounters {
                        read_bytes: current.read_bytes.checked_sub(prior.read_bytes)?,
                        write_bytes: current.write_bytes.checked_sub(prior.write_bytes)?,
                        read_ops: current.read_ops.checked_sub(prior.read_ops)?,
                        write_ops: current.write_ops.checked_sub(prior.write_ops)?,
                    },
                ))
            })
            .collect()
    }

    fn value(&self, complete: bool) -> Value {
        let mut value =
            json!({"coverage":self.coverage.value(complete), "rate_windows":self.rate_windows});
        if self.coverage.windows > 0 || !self.per_device.is_empty() {
            value["devices"] = json!(
                self.per_device
                    .iter()
                    .map(|(device, row)| {
                        let mut value = json!({"device":format!("{}:{}", device.0, device.1),
                    "read_bytes":row.totals.read_bytes, "write_bytes":row.totals.write_bytes,
                    "read_ops":row.totals.read_ops, "write_ops":row.totals.write_ops});
                        if row.rate_observed {
                            value["max_read_bytes_per_second"] = json!(row.peaks.read_bytes);
                            value["max_write_bytes_per_second"] = json!(row.peaks.write_bytes);
                            value["max_read_ops_per_second"] = json!(row.peaks.read_ops);
                            value["max_write_ops_per_second"] = json!(row.peaks.write_ops);
                        }
                        value
                    })
                    .collect::<Vec<_>>()
            );
        }
        value
    }
}

impl Pressure {
    fn record(&mut self, before: &ActivityCounters, after: &ActivityCounters, elapsed: u64) {
        let delta = (|| {
            let (some_before, full_before) = before.io_pressure?;
            let (some_after, full_after) = after.io_pressure?;
            Some((
                some_after.checked_sub(some_before)?,
                full_after.checked_sub(full_before)?,
            ))
        })();
        self.coverage.observe(elapsed, delta.is_some());
        if let Some((some, full)) = delta {
            self.some_us = self.some_us.saturating_add(some).min(i64::MAX as u64);
            self.full_us = self.full_us.saturating_add(full).min(i64::MAX as u64);
        }
    }

    fn value(&self, complete: bool) -> Value {
        let mut value = json!({"coverage":self.coverage.value(complete)});
        if self.coverage.windows > 0 {
            value["some_stall_us"] = json!(self.some_us);
            value["full_stall_us"] = json!(self.full_us);
        }
        value
    }
}

impl PhaseActivity {
    pub(super) fn phase(&self) -> Option<&'static str> {
        self.active.map(|(phase, _)| phase)
    }

    pub(super) fn change(
        &mut self,
        phase: Option<&'static str>,
        complete: bool,
        now: Instant,
        counters: ActivityCounters,
    ) {
        if self.phase() == phase {
            return;
        }
        if let Some((old, started)) = self.active {
            self.record(now, &counters);
            let stage = self.stages.get_mut(old).unwrap();
            stage.duration_us += micros(started, now);
            stage.incomplete |= !complete;
        }
        self.active = phase.map(|phase| {
            self.stages.entry(phase).or_default().intervals += 1;
            (phase, now)
        });
        self.last = self.active.map(|_| (now, counters));
    }

    pub(super) fn sample(&mut self, now: Instant, counters: ActivityCounters) {
        self.record(now, &counters);
        self.last = Some((now, counters));
    }

    fn record(&mut self, now: Instant, counters: &ActivityCounters) {
        if let (Some((phase, _)), Some((previous, before))) = (self.active, &self.last) {
            let stage = self.stages.get_mut(phase).unwrap();
            let elapsed = micros(*previous, now);
            stage.max_gap_us = stage.max_gap_us.max(elapsed);
            stage.cpu.record(before, counters, elapsed);
            stage.io.record(before, counters, elapsed);
            stage.pressure.record(before, counters, elapsed);
        }
    }

    pub(super) fn payload(&mut self, bytes: u64, restore: bool) {
        let expected = if restore { "restore" } else { "checkpoint" };
        if self.phase() == Some(expected) {
            let stage = self.stages.get_mut(expected).unwrap();
            add(
                if restore {
                    &mut stage.restored_workspace_payload_bytes
                } else {
                    &mut stage.checkpoint_payload_bytes
                },
                bytes,
            );
        }
    }

    pub(super) fn summaries(&self) -> Vec<Value> {
        self.stages.iter().map(|(phase, stage)| {
            let complete = !stage.incomplete;
            let mut row = json!({"phase":phase, "duration_us":stage.duration_us, "intervals":stage.intervals,
                "max_gap_us":stage.max_gap_us, "cpu":stage.cpu.value(complete), "io":stage.io.value(complete),
                "io_pressure":stage.pressure.value(complete)});
            if let Some(bytes) = stage.checkpoint_payload_bytes {
                row["checkpoint_payload_bytes"] = json!(bytes);
            }
            if let Some(bytes) = stage.restored_workspace_payload_bytes {
                row["restored_workspace_payload_bytes"] = json!(bytes);
            }
            row
        }).collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    use uenv_runtime::backends::CpuCounters;

    fn read(usage: u64, throttle: u64, pool: u64, io: Option<u64>) -> ActivityCounters {
        ActivityCounters {
            cpu: Some(CpuCounters {
                usage_us: usage,
                throttled_periods: Some(throttle),
                throttled_us: Some(throttle * 10_000),
            }),
            pool_throttled_periods: Some(pool),
            io: io.map(|bytes| {
                let mut devices = BTreeMap::new();
                if bytes > 0 {
                    devices.insert(
                        Device(259, 1),
                        IoCounters {
                            read_bytes: bytes,
                            read_ops: bytes / 4096,
                            write_bytes: bytes * 2,
                            write_ops: bytes / 2048,
                        },
                    );
                }
                devices
            }),
            io_pressure: io.map(|bytes| (bytes, 0)),
        }
    }

    #[test]
    fn counter_boundaries_are_exclusive_and_rates_use_elapsed_time() {
        let start = Instant::now();
        let at = |ms| start + Duration::from_millis(ms);
        let mut phases = PhaseActivity::default();
        phases.change(Some("execute"), true, at(0), read(100, 0, 0, Some(0)));
        phases.sample(at(500), read(500_100, 2, 0, Some(4096)));
        phases.change(
            Some("checkpoint"),
            true,
            at(1000),
            read(500_100, 2, 0, Some(4096)),
        );
        phases.payload(42, false);
        phases.change(
            Some("execute"),
            true,
            at(1100),
            read(520_100, 2, 1, Some(4096)),
        );
        phases.change(None, true, at(1101), read(520_200, 2, 1, Some(4096)));
        let rows = phases.summaries();
        assert_eq!(rows[0]["cpu"]["usage_us"], 20_000);
        assert_eq!(rows[0]["cpu"]["pool_throttled"], true);
        assert_eq!(rows[0]["cpu"]["throttled"], false);
        assert_eq!(rows[0]["checkpoint_payload_bytes"], 42);
        assert_eq!(rows[1]["cpu"]["usage_us"], 500_100);
        assert_eq!(rows[1]["cpu"]["p95_millicores"], 1000);
        assert_eq!(rows[1]["cpu"]["rate_window_us"], 1_000_000);
        assert_eq!(rows[1]["cpu"]["throttled_periods"], 2);
        assert_eq!(rows[1]["cpu"]["pool_throttled"], false);
        assert_eq!(rows[1]["io"]["devices"][0]["read_bytes"], 4096);
        assert_eq!(
            rows[1]["io"]["devices"][0]["max_read_bytes_per_second"],
            8192
        );
        assert_eq!(rows[1]["io"]["devices"][0]["write_bytes"], 8192);
        assert_eq!(
            rows[1]["io"]["devices"][0]["max_write_bytes_per_second"],
            16384
        );
        assert_eq!(rows[1]["io"]["devices"][0]["max_write_ops_per_second"], 4);
        assert_eq!(rows[1]["io_pressure"]["some_stall_us"], 4096);
        assert_eq!(rows[1]["io"]["coverage"]["complete"], true);
        assert_eq!(rows[1]["intervals"], 2);
    }

    #[test]
    fn missing_reset_and_long_gap_do_not_fabricate_rates_or_zeros() {
        let start = Instant::now();
        let at = |secs| start + Duration::from_secs(secs);
        let mut phases = PhaseActivity::default();
        phases.change(Some("execute"), true, at(0), read(123, 1, 8, Some(4096)));
        phases.sample(at(1), read(100, 0, 8, Some(0)));
        phases.sample(at(2), read(1000, 0, 8, None));
        phases.change(None, true, at(5), read(4000, 0, 8, Some(16384)));
        let rows = phases.summaries();
        assert_eq!(rows[0]["cpu"]["usage_us"], 3900);
        assert_eq!(rows[0]["cpu"]["coverage"]["measured_us"], 4_000_000);
        assert_eq!(rows[0]["cpu"]["coverage"]["complete"], false);
        assert_eq!(rows[0]["cpu"]["rate_window_us"], 1_000_000);
        assert!(rows[0]["cpu"].get("throttled").is_none());
        assert_eq!(rows[0]["io"]["coverage"]["windows"], 0);
        assert!(rows[0]["io"].get("devices").is_none());
        assert_eq!(rows[0]["io_pressure"]["coverage"]["windows"], 0);
    }
}
