"""Source discovery — automated pipeline to find, classify, and onboard event sources."""

from .classifier import EventPageClassifier
from .onboarder import SourceOnboarder
from .orchestrator import DiscoveryOrchestrator
from .seeds import FederationSeed, LipasSeed, SearchSeed

__all__ = [
    "DiscoveryOrchestrator",
    "EventPageClassifier",
    "FederationSeed",
    "LipasSeed",
    "SearchSeed",
    "SourceOnboarder",
]
