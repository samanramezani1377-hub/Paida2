#[derive(Clone, Copy, Debug, Default)]
pub struct Signals {
    pub relevance: f32,
    pub page_quality: f32,
    pub site_authority: f32,
    pub freshness: f32,
    pub spam_risk: f32,
    pub availability: f32,
}

impl Signals {
    pub fn score(self) -> f32 {
        let relevance = finite_unit(self.relevance);
        let quality = finite_unit(self.page_quality);
        let authority = finite_unit(self.site_authority);
        let freshness = finite_unit(self.freshness);
        let spam = finite_unit(self.spam_risk);
        let availability = finite_unit(self.availability);

        let base = relevance * 0.72
            + quality * 0.10
            + authority * 0.08
            + freshness * 0.05
            + availability * 0.05;
        (base * (1.0 - spam * 0.85)).max(0.0)
    }
}

fn finite_unit(value: f32) -> f32 {
    if value.is_finite() {
        value.clamp(0.0, 1.0)
    } else {
        0.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relevance_dominates_secondary_signals() {
        let relevant = Signals {
            relevance: 1.0,
            ..Signals::default()
        }
        .score();
        let irrelevant = Signals {
            relevance: 0.1,
            page_quality: 1.0,
            site_authority: 1.0,
            freshness: 1.0,
            spam_risk: 0.0,
            availability: 1.0,
        }
        .score();
        assert!(relevant > irrelevant);
    }

    #[test]
    fn spam_reduces_score_and_non_finite_values_are_safe() {
        let clean = Signals {
            relevance: 0.8,
            ..Signals::default()
        }
        .score();
        let spam = Signals {
            relevance: 0.8,
            spam_risk: 1.0,
            ..Signals::default()
        }
        .score();
        assert!(spam < clean);
        let bad = Signals {
            relevance: f32::NAN,
            ..Signals::default()
        }
        .score();
        assert!(bad.is_finite());
    }
}
