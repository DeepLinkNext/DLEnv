//! Cumulative kernel counters. The Worker owns sampling and phase aggregation.
use super::{Path, cgroup_counter, fs};
use std::collections::BTreeMap;

pub const MAX_IO_DEVICES: usize = 32;

#[derive(Clone, Copy)]
pub struct CpuCounters {
    pub usage_us: u64,
    pub throttled_periods: Option<u64>,
    pub throttled_us: Option<u64>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Ord, PartialOrd)]
pub struct Device(pub u32, pub u32);

#[derive(Clone, Copy, Default)]
pub struct IoCounters {
    pub read_bytes: u64,
    pub write_bytes: u64,
    pub read_ops: u64,
    pub write_ops: u64,
}

#[derive(Default)]
pub struct ActivityCounters {
    pub cpu: Option<CpuCounters>,
    // Shared context from the task pool; independent of this attempt.
    pub pool_throttled_periods: Option<u64>,
    pub io: Option<BTreeMap<Device, IoCounters>>,
    pub io_pressure: Option<(u64, u64)>,
}

pub(super) fn cpu_counters(stat: &str) -> Option<CpuCounters> {
    Some(CpuCounters {
        usage_us: cgroup_counter(stat, "usage_usec")?,
        throttled_periods: cgroup_counter(stat, "nr_throttled"),
        throttled_us: cgroup_counter(stat, "throttled_usec"),
    })
}

fn io_counters(stat: &str) -> Option<BTreeMap<Device, IoCounters>> {
    let mut devices = BTreeMap::new();
    for line in stat.lines().filter(|line| !line.trim().is_empty()) {
        let mut fields = line.split_whitespace();
        let (major, minor) = fields.next()?.split_once(':')?;
        let device = Device(major.parse().ok()?, minor.parse().ok()?);
        let (mut read_bytes, mut write_bytes, mut read_ops, mut write_ops) =
            (None, None, None, None);
        for field in fields {
            let (key, value) = field.split_once('=')?;
            let target = match key {
                "rbytes" => &mut read_bytes,
                "wbytes" => &mut write_bytes,
                "rios" => &mut read_ops,
                "wios" => &mut write_ops,
                _ => continue,
            };
            *target = Some(value.parse().ok()?);
        }
        if devices.len() == MAX_IO_DEVICES
            || devices
                .insert(
                    device,
                    IoCounters {
                        read_bytes: read_bytes?,
                        write_bytes: write_bytes?,
                        read_ops: read_ops?,
                        write_ops: write_ops?,
                    },
                )
                .is_some()
        {
            return None;
        }
    }
    Some(devices)
}

fn pressure_counters(stat: &str) -> Option<(u64, u64)> {
    let total = |kind| {
        stat.lines().find_map(|line| {
            let mut fields = line.split_whitespace();
            if fields.next()? != kind {
                return None;
            }
            fields.find_map(|field| field.strip_prefix("total=")?.parse().ok())
        })
    };
    Some((total("some")?, total("full")?))
}

pub(super) fn read_activity(group: &Path) -> ActivityCounters {
    let read = |name| fs::read_to_string(group.join(name)).ok();
    ActivityCounters {
        cpu: read("cpu.stat").as_deref().and_then(cpu_counters),
        pool_throttled_periods: group
            .parent()
            .and_then(|parent| fs::read_to_string(parent.join("cpu.stat")).ok())
            .and_then(|stat| cgroup_counter(&stat, "nr_throttled")),
        io: read("io.stat").as_deref().and_then(io_counters),
        io_pressure: read("io.pressure").as_deref().and_then(pressure_counters),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinguishes_empty_supported_io_from_bad_data() {
        assert!(io_counters("").unwrap().is_empty());
        let devices =
            io_counters("259:1 rios=1 wios=2 wbytes=8192 rbytes=4096 dbytes=0\n").unwrap();
        assert_eq!(devices[&Device(259, 1)].write_bytes, 8192);
        assert!(io_counters("259:1 rbytes=0 wbytes=0 rios=0").is_none());
        assert!(io_counters("259:1 rbytes=0 wbytes=bad rios=0 wios=0").is_none());
    }

    #[test]
    fn reads_pressure_totals_without_using_rolling_host_averages() {
        assert_eq!(
            pressure_counters("some avg10=1.50 total=80\nfull avg10=1.00 total=25\n"),
            Some((80, 25))
        );
    }
}
