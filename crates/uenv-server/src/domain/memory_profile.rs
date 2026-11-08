//! Bounded memory prediction. Learning never changes an execution hard limit.
use serde::{Deserialize, Serialize};
use uenv_contracts::{ControlError, Result};

pub const POLICY_VERSION: &str = "memory-policy-v1";
pub const WINDOW_MS: u64 = 7 * 24 * 60 * 60 * 1000;
pub const FRESH_MS: u64 = 24 * 60 * 60 * 1000;
pub const MIN_SAMPLES: usize = 10;
pub const MARGIN_FLOOR: u64 = 64 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct Sample {
    pub peak: u64,
    pub prediction: Option<u64>,
    pub accepted_at_ms: u64,
}

#[derive(Debug, Clone, Default)]
pub struct State {
    pub effective: Option<u64>,
    pub observed_peak: u64,
    pub lower_bound: u64,
    pub frozen: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Decision {
    pub policy_version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prediction_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub margin_bytes: Option<u64>,
    pub effective_bytes: u64,
    pub ceiling_bytes: u64,
    pub lower_bound_bytes: u64,
    pub observed_peak_bytes: u64,
    pub reserved_bytes: u64,
    pub realized_margin_bytes: u64,
    pub margin_limited: bool,
    pub confidence: String,
    pub recent_samples: u64,
    pub residual_samples: u64,
    pub exploration_required: bool,
    pub exploration_reserve_ratio: f64,
}

fn percentile(values: &mut [u64], percent: usize) -> Option<u64> {
    if values.is_empty() {
        return None;
    }
    values.sort_unstable();
    Some(values[(values.len() * percent).div_ceil(100) - 1])
}

/// Input is newest first, already restricted to the same memory accounting
/// contract. Frozen states do not learn. Residuals use pre-dispatch predictions.
pub fn predict(
    state: &State,
    samples: &[Sample],
    now: u64,
    instance: bool,
    ceiling: u64,
    fallback: u64,
    explicit: bool,
) -> Result<Decision> {
    let recent: Vec<_> = samples
        .iter()
        .filter(|s| s.accepted_at_ms <= now && now - s.accepted_at_ms <= WINDOW_MS)
        .take(100)
        .collect();
    let fresh = recent
        .first()
        .is_some_and(|s| now - s.accepted_at_ms <= FRESH_MS);
    let confidence = if explicit {
        "explicit"
    } else if state.frozen {
        "frozen"
    } else if state.effective.is_none() && recent.is_empty() && state.observed_peak == 0 {
        if state.lower_bound == 0 {
            "cold"
        } else {
            "provisional"
        }
    } else if !fresh {
        "stale"
    } else if recent.len() < MIN_SAMPLES {
        "provisional"
    } else {
        "trusted"
    };
    let mut peaks: Vec<_> = recent.iter().map(|s| s.peak).collect();
    let prediction = percentile(&mut peaks, 95)
        .map(|p| p.max(recent.iter().take(10).map(|s| s.peak).max().unwrap_or(0)));
    let mut residuals: Vec<_> = recent
        .iter()
        .filter_map(|s| s.prediction.map(|p| s.peak.saturating_sub(p)))
        .collect();
    let residual_count = residuals.len();
    let residual = if residual_count >= MIN_SAMPLES {
        percentile(&mut residuals, 95).unwrap()
    } else {
        0
    };
    let alpha = if confidence == "trusted" && !instance {
        10u128
    } else {
        25
    };
    let margin = prediction
        .map(|q| -> Result<u64> {
            u64::try_from((u128::from(q) * alpha).div_ceil(100))
                .map(|n| n.max(MARGIN_FLOOR).max(residual))
                .map_err(|_| ControlError::new("RESOURCE_OVERFLOW"))
        })
        .transpose()?;
    let demand = prediction
        .zip(margin)
        .map(|(q, m)| {
            q.checked_add(m)
                .ok_or_else(|| ControlError::new("RESOURCE_OVERFLOW"))
        })
        .transpose()?;
    let effective = if state.frozen {
        state.effective.unwrap_or(fallback)
    } else {
        demand
            .unwrap_or_else(|| state.effective.unwrap_or(fallback))
            .max(state.effective.unwrap_or(0))
            .max(state.observed_peak)
            .max(state.lower_bound)
    };
    let reserve = if explicit {
        fallback
    } else if state.frozen {
        effective
            .max(ceiling)
            .max(state.observed_peak)
            .max(state.lower_bound)
    } else if confidence == "stale" && recent.is_empty() {
        ceiling.max(state.observed_peak).max(state.lower_bound)
    } else if confidence == "cold" {
        fallback.max(state.lower_bound)
    } else {
        effective
            .min(ceiling)
            .max(state.observed_peak)
            .max(state.lower_bound)
    };
    Ok(Decision {
        policy_version: POLICY_VERSION.into(),
        prediction_bytes: prediction,
        margin_bytes: margin,
        effective_bytes: effective,
        ceiling_bytes: ceiling,
        lower_bound_bytes: state.lower_bound,
        observed_peak_bytes: state.observed_peak,
        reserved_bytes: reserve,
        realized_margin_bytes: prediction.map_or(0, |q| reserve.saturating_sub(q)),
        margin_limited: demand.is_some_and(|d| reserve < d),
        confidence: confidence.into(),
        recent_samples: recent.len() as u64,
        residual_samples: residual_count as u64,
        exploration_required: !explicit && (instance || confidence != "trusted"),
        exploration_reserve_ratio: 0.0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    const M: u64 = 1024 * 1024;
    fn samples(peak: u64, prediction: Option<u64>, n: usize) -> Vec<Sample> {
        (0..n)
            .map(|_| Sample {
                peak: peak * M,
                prediction: prediction.map(|p| p * M),
                accepted_at_ms: 100,
            })
            .collect()
    }
    #[test]
    fn trustworthy_margin_uses_dispatch_residual_and_preserves_high_water() {
        let d = predict(
            &State::default(),
            &samples(512, Some(432), 10),
            100,
            false,
            1024 * M,
            1024 * M,
            false,
        )
        .unwrap();
        assert_eq!(d.reserved_bytes, 592 * M);
        assert_eq!(d.margin_bytes, Some(80 * M));
        assert!(!d.exploration_required);
        let s = State {
            effective: Some(900 * M),
            ..Default::default()
        };
        assert_eq!(
            predict(
                &s,
                &samples(512, None, 10),
                100,
                false,
                1024 * M,
                1024 * M,
                false
            )
            .unwrap()
            .reserved_bytes,
            900 * M
        );
    }
    #[test]
    fn ceiling_never_erases_failure_evidence_or_masks_truncated_margin() {
        let d = predict(
            &State::default(),
            &samples(512, None, 2),
            100,
            false,
            600 * M,
            600 * M,
            false,
        )
        .unwrap();
        assert_eq!(d.reserved_bytes, 600 * M);
        assert!(d.margin_limited);
        assert_eq!(d.realized_margin_bytes, 88 * M);
        let s = State {
            lower_bound: 700 * M,
            ..Default::default()
        };
        assert_eq!(
            predict(
                &s,
                &samples(512, None, 2),
                100,
                false,
                600 * M,
                600 * M,
                false
            )
            .unwrap()
            .reserved_bytes,
            700 * M
        );
    }
    #[test]
    fn stale_frozen_explicit_and_instance_have_distinct_semantics() {
        let s = State {
            effective: Some(400 * M),
            ..Default::default()
        };
        let d = predict(
            &s,
            &samples(100, None, 10),
            WINDOW_MS + 101,
            false,
            1024 * M,
            1024 * M,
            false,
        )
        .unwrap();
        assert_eq!(d.confidence, "stale");
        assert_eq!(d.reserved_bytes, 1024 * M);
        let frozen = State {
            effective: Some(1400 * M),
            frozen: true,
            ..s.clone()
        };
        assert_eq!(
            predict(&frozen, &[], 200, false, 1024 * M, 1024 * M, false)
                .unwrap()
                .reserved_bytes,
            1400 * M
        );
        assert_eq!(
            predict(
                &s,
                &samples(512, None, 10),
                100,
                false,
                1024 * M,
                256 * M,
                true
            )
            .unwrap()
            .reserved_bytes,
            256 * M
        );
        let d = predict(
            &s,
            &samples(512, None, 10),
            100,
            true,
            1024 * M,
            1024 * M,
            false,
        )
        .unwrap();
        assert_eq!(d.reserved_bytes, 640 * M);
        assert!(d.exploration_required);
        assert_eq!(
            predict(
                &s,
                &samples(100, None, 10),
                99,
                false,
                1024 * M,
                1024 * M,
                false
            )
            .unwrap()
            .confidence,
            "stale"
        );
    }
    #[test]
    fn overflow_is_an_error_not_a_small_reservation() {
        assert!(
            predict(
                &State::default(),
                &[Sample {
                    peak: u64::MAX,
                    prediction: None,
                    accepted_at_ms: 0
                }],
                0,
                false,
                u64::MAX,
                1,
                false
            )
            .is_err()
        );
    }
}
