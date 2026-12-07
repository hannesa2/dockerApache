#!/usr/bin/env python3
"""Experimental protected vhost renderers; not an installation or publication tool."""

import importlib.util
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "genealogy_vhosts", Path(__file__).with_name("genealogie-vhosts.py"))
VHOST = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VHOST)
COMPOSE_SPEC = importlib.util.spec_from_file_location(
    "genealogy_isolated_compose", Path(__file__).with_name("genealogie-isolated-compose.py"))
COMPOSE = importlib.util.module_from_spec(COMPOSE_SPEC)
COMPOSE_SPEC.loader.exec_module(COMPOSE)

PASSWORD_FILE = "/etc/apache2/sites-enabled/.genealogie-htpasswd"


def access_control():
    return f"""    <Location />
        AuthType Basic
        AuthName "Genealogy development"
        AuthBasicProvider file
        AuthUserFile "{PASSWORD_FILE}"
        Require valid-user
    </Location>
"""


def deny_upload_code():
    return r"""    <LocationMatch "(?i)^/wordpress/wp-content/uploads/.*\.(?:php[0-9]*|phtml|pht|phar|phps)(?:\.|$)">
        Require all denied
    </LocationMatch>
    <LocationMatch "(?i)(?:^|/)[.]git(?:/|$)">
        Require all denied
    </LocationMatch>
"""


def global_directory_barrier():
    return f"""<Directory "{VHOST.WEB_ROOT}">
    AllowOverride None
    Require all denied
</Directory>
"""


def protect_backend(config):
    if config.count(VHOST.maintenance_barrier()) != 1:
        raise RuntimeError("Unexpected genealogy backend vhost template")
    uploads_options = "        Options -Indexes -ExecCGI\n"
    if config.count(uploads_options) != 1:
        raise RuntimeError("Unexpected genealogy upload directory options")
    config = config.replace(
        uploads_options,
        "        Options -Indexes -ExecCGI -FollowSymLinks -SymLinksIfOwnerMatch\n"
        "        RewriteEngine Off\n", 1)
    return global_directory_barrier() + config.replace(
        VHOST.maintenance_barrier(),
        VHOST.maintenance_barrier() + access_control() + deny_upload_code(), 1)


def primary_backend():
    return protect_backend(VHOST.primary_backend())


def mirror_backend():
    return protect_backend(VHOST.mirror_backend())


def primary_frontend():
    config = VHOST.primary_frontend()
    location = '    ProxyPassMatch ^/wordpress$ !\n'
    if config.count(location) != 1:
        raise RuntimeError("Unexpected primary frontend vhost template")
    return config.replace(location, access_control() + location, 1)


def isolated_primary_frontend():
    config = primary_frontend()
    old_target = "http://beelink-wordpress-apache-1/"
    if config.count(old_target) != 2:
        raise RuntimeError("Unexpected primary frontend proxy targets")
    return config.replace(old_target, f"http://{COMPOSE.BACKEND_ALIAS}/")
