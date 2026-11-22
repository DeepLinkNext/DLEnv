//! Bounded, task-cgroup-only observations. Never use a sampled peak as a hard limit.
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::Instant;

type Reading = (u64, Option<u64>); // current bytes, cumulative memory.max events

#[derive(Default)]
struct Summary {
    duration: u64,
    peak: Option<u64>,
    record_peak: Option<u64>,
    samples: u64,
    max_gap: u64,
    intervals: u64,
    incomplete: bool,
    limit_hit: bool,
    event_coverage: bool,
}

pub(super) struct PhaseMemory {
    phase: Option<&'static str>,
    started: Instant,
    last: Instant,
    last_events: Option<u64>,
    entry_lifetime_peak: Option<u64>,
    summaries: BTreeMap<&'static str, Summary>,
}

fn micros(start: Instant, end: Instant) -> u64 {
    end.saturating_duration_since(start)
        .as_micros()
        .min(i64::MAX as u128) as u64
}

impl PhaseMemory {
    pub(super) fn new(now: Instant) -> Self {
        Self {
            phase: None,
            started: now,
            last: now,
            last_events: None,
            entry_lifetime_peak: None,
            summaries: BTreeMap::new(),
        }
    }

    pub(super) fn change(
        &mut self,
        phase: Option<&'static str>,
        complete: bool,
        now: Instant,
        reading: Option<Reading>,
        lifetime_peak: Option<u64>,
    ) {
        if phase == self.phase {
            return;
        }
        if let Some(old) = self.phase {
            self.record(now, reading);
            let summary = self.summaries.get_mut(old).unwrap();
            summary.duration = summary.duration.saturating_add(micros(self.started, now));
            summary.incomplete |= !complete || reading.is_none();
            // A higher lifetime record must have occurred inside this interval.
            // Point-sample coverage is independent of the two kernel boundary reads.
            if complete
                && let Some((before, after)) = self.entry_lifetime_peak.zip(lifetime_peak)
                && after > before
            {
                summary.record_peak =
                    Some(summary.record_peak.map_or(after, |prior| prior.max(after)));
            }
        }
        self.phase = phase;
        self.entry_lifetime_peak = lifetime_peak;
        self.started = now;
        self.last = now;
        self.last_events = None;
        if let Some(phase) = phase {
            let summary = self.summaries.entry(phase).or_insert_with(|| Summary {
                event_coverage: true,
                ..Summary::default()
            });
            summary.intervals += 1;
            self.record(now, reading);
        }
    }

    pub(super) fn record(&mut self, now: Instant, reading: Option<Reading>) {
        let Some(phase) = self.phase else {
            return;
        };
        let summary = self.summaries.get_mut(phase).unwrap();
        let gap = micros(self.last, now);
        summary.max_gap = summary.max_gap.max(gap);
        // Heartbeat is usually 1 s. The next observation detects missing cycles.
        summary.incomplete |= gap > 2_000_000 || reading.is_none();
        self.last = now;
        if let Some((bytes, events)) = reading {
            summary.peak = Some(summary.peak.map_or(bytes, |peak| peak.max(bytes)));
            summary.samples += 1;
            summary.event_coverage &= events.is_some();
            if let (Some(before), Some(after)) = (self.last_events, events) {
                summary.event_coverage &= after >= before;
                summary.limit_hit |= after > before;
            }
            self.last_events = events;
        } else {
            summary.event_coverage = false;
        }
    }

    pub(super) fn summaries(&self) -> Vec<Value> {
        self.summaries
            .iter()
            .map(|(phase, s)| {
                let mut row = json!({"phase":phase,"duration_us":s.duration,"samples":s.samples,
                "max_gap_us":s.max_gap,"complete":!s.incomplete && s.samples >= 2*s.intervals,
                "intervals":s.intervals});
                if let Some(peak) = s.peak {
                    row["observed_peak_bytes"] = json!(peak);
                }
                if let Some(peak) = s.record_peak {
                    row["record_peak_bytes"] = json!(peak);
                }
                if s.limit_hit || s.event_coverage {
                    row["memory_limit_hit"] = json!(s.limit_hit);
                }
                row
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn separates_checkpoint_peak_and_marks_missing_boundary() {
        let now = Instant::now();
        let mut sample = PhaseMemory::new(now);
        sample.change(Some("execute"), true, now, Some((10, Some(0))), None);
        sample.change(Some("checkpoint"), true, now, Some((10, Some(0))), None);
        sample.record(now, Some((50, Some(0))));
        sample.change(Some("execute"), true, now, Some((12, Some(0))), None);
        sample.change(None, true, now, None, None);
        let rows = sample.summaries();
        assert_eq!(rows[0]["phase"], "checkpoint");
        assert_eq!(rows[0]["observed_peak_bytes"], 50);
        assert_eq!(rows[0]["complete"], true);
        assert_eq!(rows[1]["observed_peak_bytes"], 12);
        assert_eq!(rows[1]["intervals"], 2);
        assert_eq!(rows[1]["complete"], false);
    }

    #[test]
    fn lifetime_record_captures_a_spike_that_point_samples_miss() {
        let now = Instant::now();
        let mut sample = PhaseMemory::new(now);
        let current = Some((90, Some(0)));
        sample.change(Some("execute"), true, now, current, Some(90));
        sample.change(Some("score"), true, now, current, Some(157));
        sample.change(Some("cleanup"), true, now, current, Some(157));
        sample.change(None, true, now, current, Some(157));

        let rows: BTreeMap<_, _> = sample
            .summaries()
            .into_iter()
            .map(|row| (row["phase"].as_str().unwrap().to_owned(), row))
            .collect();
        assert_eq!(rows["execute"]["observed_peak_bytes"], 90);
        assert_eq!(rows["execute"]["record_peak_bytes"], 157);
        assert!(rows["score"].get("record_peak_bytes").is_none());
        assert!(rows["cleanup"].get("record_peak_bytes").is_none());
    }

    #[test]
    fn does_not_carry_a_peak_across_an_unobserved_or_invalid_boundary() {
        let now = Instant::now();
        let mut sample = PhaseMemory::new(now);
        let current = Some((10, Some(0)));
        sample.change(Some("execute"), true, now, current, Some(10));
        sample.change(None, true, now, current, Some(10)); // Unprofiled finalize starts.
        sample.change(Some("score"), true, now, current, Some(100));
        sample.change(Some("checkpoint"), true, now, current, None);
        sample.change(Some("execute"), false, now, current, Some(120));
        sample.change(Some("cleanup"), false, now, current, Some(130));
        sample.change(None, true, now, current, Some(160));

        let rows = sample.summaries();
        assert_eq!(rows[1]["phase"], "cleanup");
        assert_eq!(rows[1]["record_peak_bytes"], 160);
        assert!(
            rows.iter()
                .filter(|row| row["phase"] != "cleanup")
                .all(|row| row.get("record_peak_bytes").is_none())
        );
    }
}
