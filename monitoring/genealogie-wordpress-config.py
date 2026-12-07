#!/usr/bin/env python3
"""Generate configuration for a separate genealogy WordPress installation.

The caller is responsible for securely writing the returned text and for
provisioning a database user restricted to the genealogy schema.
"""

import re
import secrets


DOMAINS = {
    "genealogie.mxtracks.info": "https://genealogie.mxtracks.info/wordpress",
    "genealogie16.mxtracks.info": "https://genealogie16.mxtracks.info:8443/wordpress",
}
SCHEMA = "wordpress_genealogie"
SALTS = (
    "AUTH_KEY", "SECURE_AUTH_KEY", "LOGGED_IN_KEY", "NONCE_KEY",
    "AUTH_SALT", "SECURE_AUTH_SALT", "LOGGED_IN_SALT", "NONCE_SALT",
)


def php_literal(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def render(domain, db_host, db_user, db_password, table_prefix):
    if domain not in DOMAINS:
        raise ValueError("Unexpected genealogy hostname")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", db_host):
        raise ValueError("Invalid database host")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,32}", db_user):
        raise ValueError("Invalid database username")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", db_password):
        raise ValueError("Database password must be a strong generated token")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", table_prefix):
        raise ValueError("Invalid WordPress table prefix")

    values = {
        "DB_NAME": SCHEMA,
        "DB_USER": db_user,
        "DB_PASSWORD": db_password,
        "DB_HOST": db_host,
        "DB_CHARSET": "utf8mb4",
        "DB_COLLATE": "",
        "WP_HOME": DOMAINS[domain],
        "WP_SITEURL": DOMAINS[domain],
        "WP_ENVIRONMENT_TYPE": "staging",
    }
    values.update({key: secrets.token_hex(32) for key in SALTS})
    definitions = "\n".join(
        f"define({php_literal(key)}, {php_literal(value)});" for key, value in values.items()
    )
    return f"""<?php
{definitions}
define('GENEALOGICAL_TREE_DEVELOP', true);
define('DISABLE_WP_CRON', true);
define('AUTOMATIC_UPDATER_DISABLED', true);
define('DISALLOW_FILE_MODS', true);
define('WP_HTTP_BLOCK_EXTERNAL', true);
$_SERVER['HTTPS'] = 'on';
if (defined('DOING_CRON') && DOING_CRON) {{
    error_log('Genealogy development: direct WordPress cron execution blocked.');
    http_response_code(503);
    exit(1);
}}
$table_prefix = {php_literal(table_prefix)};
if (!defined('ABSPATH')) {{
    define('ABSPATH', __DIR__ . '/');
}}
require_once ABSPATH . 'wp-settings.php';
"""
