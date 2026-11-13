#!/usr/bin/env python3
"""Vérifie hors ligne les références immuables des images tierces OmniRoute."""
from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping

# Vérification de format uniquement : la provenance doit être confirmée à part.
_DIGEST = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-fA-F0-9]{64}$")
_REQUIRED = (
    "OMNIROUTE_IMAGE",
    "OMNIROUTE_REDIS_IMAGE",
    "OMNIROUTE_RELAY_NGINX_IMAGE",
)


def check_image_pins(environ: Mapping[str, str], *, scanner: bool = False) -> list[str]:
    """Retourne les variables absentes, flottantes ou mal formées."""
    names = (*_REQUIRED, *(("SCANNER_BASE_IMAGE",) if scanner else ()))
    return [name for name in names if not _DIGEST.fullmatch(environ.get(name, "").strip())]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scanner", action="store_true", help="inclure la base du scanner")
    args = parser.parse_args()
    invalid = check_image_pins(os.environ, scanner=args.scanner)
    if invalid:
        for name in invalid:
            print(f"{name}: fournir une référence nom@sha256:<64 hex> vérifiée", file=sys.stderr)
        return 1
    print("Références d'images au format digest : OK (provenance non vérifiée)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
