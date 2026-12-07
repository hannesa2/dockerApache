#!/usr/bin/env python3
"""Render candidate vhosts for an isolated genealogy WordPress installation.

These are configuration fragments only. They are not installed or activated.
"""

PRIMARY = "genealogie.mxtracks.info"
MIRROR = "genealogie16.mxtracks.info"
WEB_ROOT = "/var/www/html/genealogie"
UPLOADS = WEB_ROOT + "/wordpress/wp-content/uploads"
READY_MARKER = "/etc/apache2/sites-enabled/.genealogie-ready"


def maintenance_barrier():
    return f"""    Header always set Cache-Control "no-store" "expr=%{{REQUEST_STATUS}} == 503"
    RewriteEngine On
    RewriteCond "{READY_MARKER}" !-f
    RewriteRule ^ - [R=503,L]
"""


def wordpress_directory():
    return f"""    DocumentRoot {WEB_ROOT}
    DirectoryIndex index.php index.html
    <Directory {WEB_ROOT}>
        Options -Indexes +FollowSymLinks
        AllowOverride All
        Require all granted
    </Directory>
    <Directory {UPLOADS}>
        Options -Indexes -ExecCGI
        AllowOverride None
        <FilesMatch "(?i)\\.(?:php[0-9]*|phtml|pht|phar|phps)(?:\\.|$)">
            Require all denied
        </FilesMatch>
    </Directory>
    <DirectoryMatch "/[.]git(?:/|$)">
        Require all denied
    </DirectoryMatch>
    Header onsuccess unset X-Robots-Tag
    Header always set X-Robots-Tag "noindex, nofollow"
"""


def primary_backend():
    return f"""<VirtualHost *:80>
    ServerName {PRIMARY}
    Header always set X-Robots-Tag "noindex, nofollow"
{maintenance_barrier()}{wordpress_directory()}    RequestHeader set X-Forwarded-Proto "https"
    ErrorLog /var/log/apache2/{PRIMARY}-error.log
    CustomLog /var/log/apache2/{PRIMARY}-access.log combined
</VirtualHost>
"""


def primary_frontend():
    return f"""<VirtualHost *:80>
    ServerName {PRIMARY}
    Header always set X-Robots-Tag "noindex, nofollow"
{maintenance_barrier()}    Redirect permanent / https://{PRIMARY}/
</VirtualHost>
<VirtualHost *:443>
    ServerName {PRIMARY}
    SSLEngine on
    SSLCertificateFile /etc/letsencrypt/live/{PRIMARY}/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/{PRIMARY}/privkey.pem
    ProxyPreserveHost On
    AllowEncodedSlashes NoDecode
    RequestHeader set X-Forwarded-Proto "https"
    RequestHeader set X-Forwarded-Port "443"
    RequestHeader unset X-Forwarded-Host
    Header onsuccess unset X-Robots-Tag
    Header always set X-Robots-Tag "noindex, nofollow"
{maintenance_barrier()}    RewriteRule ^/$ /wordpress/ [R=301,L]
    <If "%{{HTTP_HOST}} !~ m#(?i)^genealogie[.]mxtracks[.]info(?::443)?$#">
        Require all denied
    </If>
    ProxyPassMatch ^/wordpress$ !
    RedirectMatch 301 ^/wordpress$ /wordpress/
    ProxyPass / http://beelink-wordpress-apache-1/ connectiontimeout=5 timeout=120 retry=0
    ProxyPassReverse / http://beelink-wordpress-apache-1/
    ErrorLog /var/log/apache2/{PRIMARY}-error.log
    CustomLog /var/log/apache2/{PRIMARY}-access.log combined
</VirtualHost>
"""


def mirror_backend():
    return f"""<VirtualHost *:443>
    ServerName {MIRROR}
    SSLEngine on
    SSLCertificateFile /etc/apache2/certs/{MIRROR}-fullchain.pem
    SSLCertificateKeyFile /etc/apache2/certs/{MIRROR}-privkey.pem
    Header always set X-Robots-Tag "noindex, nofollow"
{maintenance_barrier()}{wordpress_directory()}    ErrorLog /var/log/apache2/{MIRROR}-error.log
    CustomLog /var/log/apache2/{MIRROR}-access.log combined
</VirtualHost>
"""
