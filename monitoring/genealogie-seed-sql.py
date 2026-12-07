#!/usr/bin/env python3
"""Generate narrowly scoped SQL for a new genealogy development database."""

import re
import secrets


SCHEMA = "wordpress_genealogie"
USER_PREFIX = "genealogy_"
GRANT_SCHEMA = SCHEMA.replace("_", r"\_")


def new_credentials():
    return USER_PREFIX + secrets.token_hex(4), secrets.token_hex(32)


def validate_credentials(username, password):
    if not re.fullmatch(r"genealogy_[0-9a-f]{8}", username):
        raise ValueError("Unexpected genealogy database username")
    if not re.fullmatch(r"[0-9a-f]{64}", password):
        raise ValueError("Unexpected genealogy database password")


def existence_query(username):
    if not re.fullmatch(r"genealogy_[0-9a-f]{8}", username):
        raise ValueError("Unexpected genealogy database username")
    return ("SELECT (SELECT COUNT(*) FROM information_schema.schemata "
            f"WHERE schema_name = '{SCHEMA}'), "
            f"(SELECT COUNT(*) FROM mysql.user WHERE user = '{username}');\n")


def check_grants(username, output):
    if not re.fullmatch(r"genealogy_[0-9a-f]{8}", username):
        raise ValueError("Unexpected genealogy database username")
    account = f"`{username}`@`%`"
    expected = {
        f"GRANT USAGE ON *.* TO {account}",
        f"GRANT ALL PRIVILEGES ON `{GRANT_SCHEMA}`.* TO {account}",
    }
    grants = output.splitlines()
    if len(grants) != len(expected) or set(grants) != expected:
        raise RuntimeError("Genealogy database account has unexpected grants")


def create_database_sql(username, password):
    validate_credentials(username, password)
    return (
        f"CREATE DATABASE `{SCHEMA}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
        f"CREATE USER '{username}'@'%' IDENTIFIED BY '{password}';\n"
        f"GRANT ALL PRIVILEGES ON `{GRANT_SCHEMA}`.* TO '{username}'@'%';\n"
    )
