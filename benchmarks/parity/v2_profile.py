"""Shared V2 candidate plans for parity and audit rehearsals; no Docker I/O.

The V1 diagnostic and ECC V1 backend are deliberately not changed. These plans
are for future V2 adapters, never an authorization to start a real agent.
"""
from __future__ import annotations

from opencode_pipeline.v2_confinement import AgentProfile, docker_args


def candidate_profile(image: str, run: str, role: str, seccomp_sha256: str) -> AgentProfile:
    if not run or len(run) > 64:
        raise ValueError('candidate-run-id')
    return AgentProfile(image, 'v2-pilot-' + run + '-net', 'v2-pilot-' + run + '-vol',
                        role=role, seccomp_sha256=seccomp_sha256)


def parity_plan(image: str, run: str, seccomp_sha256: str, seccomp_path: str) -> list[str]:
    return docker_args(candidate_profile(image, run, 'developer', seccomp_sha256), seccomp_path=seccomp_path)


def audit_plan(image: str, run: str, seccomp_sha256: str, seccomp_path: str) -> list[str]:
    return docker_args(candidate_profile(image, run, 'auditor', seccomp_sha256), seccomp_path=seccomp_path)
