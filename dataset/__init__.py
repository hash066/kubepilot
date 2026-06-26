"""KubePilot tier-two log-RCA dataset pipeline.

Dev-only tooling (NOT part of the shippable `kubepilot` package). Builds the training set
for the hosted small model behind RemoteSLMProvider, combining three acquisition tiers
(GitHub issues, Stack Overflow, chaos-engineered real clusters) with a noise injector and
a Claude labeler. See README.md.
"""

__all__ = [
    "taxonomy", "common", "tier1_github", "tier1_stackoverflow",
    "tier2_collect", "tier3_trash", "label", "build",
]
