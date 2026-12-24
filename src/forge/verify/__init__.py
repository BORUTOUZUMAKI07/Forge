"""Verification command detection and execution."""

from forge.verify.detectors import DetectedCheck, detect_verification_commands
from forge.verify.runner import Verifier

__all__ = ["DetectedCheck", "Verifier", "detect_verification_commands"]
