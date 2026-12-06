"""Source discovery — automated pipeline to find, classify, and onboard event sources."""

from .seeds import LipasSeed, FederationSeed, SearchSeed
from .classifier import EventPageClassifier
from .onboarder import SourceOnboarder
from .orchestrator import DiscoveryOrchestrator

__all__ = [
    "LipasSeed",
    "FederationSeed",
    "SearchSeed",
    "EventPageClassifier",
    "SourceOnboarder",
    "DiscoveryOrchestrator",
]
