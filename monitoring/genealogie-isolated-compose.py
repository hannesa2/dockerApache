#!/usr/bin/env python3
"""Render an experimental genealogy-only container configuration."""

import json
from pathlib import Path
import re


WORK = Path("/daten/beelink-runtime/wordpress/genealogie-isolated")
BACKEND_ALIAS = "genealogie-isolated-backend"


def bind(source, destination, readonly=False):
    return {
        "type": "bind", "source": str(source), "target": destination,
        "read_only": readonly,
        "bind": {"create_host_path": False},
    }


def compose_config(image):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("A verified Docker image ID is required")
    return {
        "name": "beelink-genealogie",
        "services": {
            "apache": {
                "image": image,
                "restart": "no",
                "networks": {"isolated": {"aliases": [BACKEND_ALIAS]}},
                "volumes": [
                    bind(WORK / "docroot", "/var/www/html", True),
                    bind(WORK / "site", "/var/www/html/genealogie"),
                    bind(WORK / "vhosts", "/etc/apache2/sites-enabled", True),
                    bind(WORK / "logs", "/var/log/apache2"),
                ],
            },
        },
        "networks": {
            "isolated": {"external": True, "name": "beelink-databases_isolated"},
        },
    }


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-id", required=True)
    args = parser.parse_args()
    print(json.dumps(compose_config(args.image_id), indent=2))


if __name__ == "__main__":
    main()
