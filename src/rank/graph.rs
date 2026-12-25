use std::collections::HashMap;

/// Host-level trust seed and direct spam estimate.
#[derive(Clone, Debug)]
pub struct HostNode {
    pub host: String,
    pub trusted: bool,
    pub spam_risk: f32,
}

/// A directed hyperlink observation from source host to destination host.
#[derive(Clone, Debug)]
pub struct HostEdge {
    pub source: String,
    pub target: String,
    pub weight: f32,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct HostScore {
    pub authority: f32,
    pub contamination: f32,
}

/// Calculate bounded trust and spam-contamination signals.
///
/// Trust uses a personalized PageRank-like iteration. A spammy source has its
/// outbound trust contribution attenuated, so a link farm cannot manufacture
/// authority for the hosts it links to. Spam contamination propagates separately.
pub fn calculate_host_scores(
    nodes: &[HostNode],
    edges: &[HostEdge],
    max_iterations: usize,
) -> HashMap<String, HostScore> {
    if nodes.is_empty() {
        return HashMap::new();
    }
    let count = nodes.len();
    let positions = nodes
        .iter()
        .enumerate()
        .map(|(index, node)| (node.host.as_str(), index))
        .collect::<HashMap<_, _>>();
    let mut outgoing = vec![0.0f32; count];
    let mut valid_edges = Vec::new();

    for edge in edges {
        let (Some(&source), Some(&target)) = (
            positions.get(edge.source.as_str()),
            positions.get(edge.target.as_str()),
        ) else {
            continue;
        };
        let weight = if edge.weight.is_finite() {
            edge.weight.max(0.0)
        } else {
            0.0
        };
        if weight == 0.0 {
            continue;
        }
        outgoing[source] += weight;
        valid_edges.push((source, target, weight));
    }

    let spam = nodes
        .iter()
        .map(|node| unit(node.spam_risk))
        .collect::<Vec<_>>();
    let base = nodes
        .iter()
        .map(|node| if node.trusted { 1.0 } else { 0.05 })
        .collect::<Vec<_>>();
    let base_sum = base.iter().sum::<f32>().max(f32::EPSILON);
    let base = base
        .iter()
        .map(|value| value / base_sum)
        .collect::<Vec<_>>();
    let mut authority = base.clone();
    let mut contamination = spam.clone();
    let damping = 0.85f32;

    for _ in 0..max_iterations.clamp(1, 20) {
        let mut next_authority = base
            .iter()
            .map(|value| (1.0 - damping) * value)
            .collect::<Vec<_>>();
        let mut next_contamination = spam.iter().map(|value| 0.15 * value).collect::<Vec<_>>();

        for (source, target, weight) in &valid_edges {
            let total = outgoing[*source].max(f32::EPSILON);
            let edge_share = weight / total;
            let source_trust = authority[*source] * (1.0 - spam[*source]);
            next_authority[*target] += damping * source_trust * edge_share;
            next_contamination[*target] += damping * contamination[*source] * edge_share;
        }

        let sum = next_authority.iter().sum::<f32>().max(f32::EPSILON);
        for value in &mut next_authority {
            *value /= sum;
        }
        authority = next_authority;
        contamination = next_contamination.into_iter().map(unit).collect();
    }

    let max_authority = authority
        .iter()
        .copied()
        .fold(0.0f32, f32::max)
        .max(f32::EPSILON);
    nodes
        .iter()
        .enumerate()
        .map(|(index, node)| {
            (
                node.host.clone(),
                HostScore {
                    authority: unit(authority[index] / max_authority),
                    contamination: unit(contamination[index]),
                },
            )
        })
        .collect()
}

fn unit(value: f32) -> f32 {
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
    fn trusted_host_links_raise_authority_of_clean_targets() {
        let nodes = vec![
            HostNode {
                host: "trusted.test".into(),
                trusted: true,
                spam_risk: 0.0,
            },
            HostNode {
                host: "clean.test".into(),
                trusted: false,
                spam_risk: 0.0,
            },
            HostNode {
                host: "other.test".into(),
                trusted: false,
                spam_risk: 0.0,
            },
        ];
        let edges = vec![HostEdge {
            source: "trusted.test".into(),
            target: "clean.test".into(),
            weight: 1.0,
        }];
        let scores = calculate_host_scores(&nodes, &edges, 20);
        assert!(scores["clean.test"].authority > scores["other.test"].authority);
    }

    #[test]
    fn spam_source_does_not_pass_authority_but_does_pass_contamination() {
        let nodes = vec![
            HostNode {
                host: "spam.test".into(),
                trusted: true,
                spam_risk: 1.0,
            },
            HostNode {
                host: "clean.test".into(),
                trusted: false,
                spam_risk: 0.0,
            },
            HostNode {
                host: "neutral.test".into(),
                trusted: false,
                spam_risk: 0.0,
            },
        ];
        let edges = vec![HostEdge {
            source: "spam.test".into(),
            target: "clean.test".into(),
            weight: 1.0,
        }];
        let scores = calculate_host_scores(&nodes, &edges, 20);
        assert!(scores["clean.test"].contamination > scores["neutral.test"].contamination);
        assert!(scores["clean.test"].authority <= scores["spam.test"].authority);
    }

    #[test]
    fn iteration_and_weight_inputs_are_bounded() {
        let nodes = vec![
            HostNode {
                host: "a.test".into(),
                trusted: false,
                spam_risk: f32::NAN,
            },
            HostNode {
                host: "b.test".into(),
                trusted: false,
                spam_risk: 0.5,
            },
        ];
        let edges = vec![
            HostEdge {
                source: "a.test".into(),
                target: "b.test".into(),
                weight: f32::INFINITY,
            },
            HostEdge {
                source: "b.test".into(),
                target: "a.test".into(),
                weight: -10.0,
            },
        ];
        let scores = calculate_host_scores(&nodes, &edges, 1000);
        assert!(
            scores
                .values()
                .all(|score| score.authority.is_finite() && score.contamination.is_finite())
        );
    }
}
