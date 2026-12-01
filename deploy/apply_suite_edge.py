"""Install the suite routes on top of the existing, live edge configuration."""
from __future__ import annotations

import argparse
import re
from pathlib import Path

NOTES = "actia-notepreso-app:8000"


def notes_proxy(host, target=""):
    return f"""proxy_pass http://{NOTES}{target};
        proxy_http_version 1.1;
        proxy_set_header Host {host};
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-NP-Suite-Products "";
        proxy_read_timeout 180s;"""


def alias(location, filename, mime):
    return f"""    location = {location} {{
        alias /var/www/certbot/{filename};
        default_type {mime};
        add_header Cache-Control "no-store" always;
        add_header X-Content-Type-Options nosniff always;
    }}
"""


def app_assets(prefix):
    return (
        alias(prefix + "/suite-shared.js", "suite-shared.js", "application/javascript")
        + alias(prefix + "/suite-shared.css", "suite-shared.css", "text/css")
    )


def account_route(location, host, target, method):
    return f"""    location = {location} {{
        if ($np_suite_browser_ok = 0) {{ return 403; }}
        if ($request_method = OPTIONS) {{ return 204; }}
        if ($request_method != {method}) {{ return 405; }}
        add_header Access-Control-Allow-Origin $np_suite_origin always;
        add_header Access-Control-Allow-Credentials true always;
        add_header Access-Control-Allow-Methods "{method}, OPTIONS" always;
        add_header Access-Control-Allow-Headers X-CSRF-Token always;
        add_header Vary Origin always;
        add_header Cache-Control "no-store" always;
        proxy_hide_header Access-Control-Allow-Origin;
        proxy_hide_header Access-Control-Allow-Credentials;
        {notes_proxy(host, target)}
    }}
"""


def updater():
    host = "presentation.notepreso.com"
    return app_assets("/assets") + f"""
    # Native Presentation draft IDs are v4. Route Deck Update v8 IDs only.
    set $np_update_route "$uri:$arg_draft";
    if ($np_update_route ~ "^/app:[0-9a-f]{{8}}-[0-9a-f]{{4}}-8[0-9a-f]{{3}}-[89ab][0-9a-f]{{3}}-[0-9a-f]{{12}}$") {{
        rewrite ^ /_notepreso/deck-update last;
    }}
    location = /_notepreso/deck-update {{
        internal;
        {notes_proxy(host, '/_notepreso/deck-update')}
    }}
    location = /deck-update {{
        {notes_proxy(host)}
    }}
    location ~ ^/auth/suite/(?:start|return|redeem)$ {{
        {notes_proxy(host)}
    }}
    location ~ ^/api/v1/deck-tools/update(?:/|$) {{
        client_max_body_size 105m;
        {notes_proxy(host)}
    }}
    location ~ ^/static/(?:deck-editor\\.js|deck-jobs\\.js|deck-handoff\\.js|upload-progress\\.js|deck-tools\\.css|app\\.css|suite-auth\\.js|notepreso-brand-v2\\.png|notepreso-favicon-original\\.png)$ {{
        {notes_proxy(host)}
    }}
    location = /api/v1/auth/me {{
        {notes_proxy(host)}
    }}
    location = /api/v1/account/plan {{
        {notes_proxy(host)}
    }}
""" + alias("/static/suite-shared.css", "suite-shared.css", "text/css") + account_route(
        "/_notepreso/updater-session", host, "/api/v1/auth/me", "GET"
    ) + account_route("/_notepreso/updater-logout", host, "/api/v1/auth/logout", "POST")


def fixer_http(enable_tls):
    redirect = 'return 301 https://fixer.notepreso.com$request_uri;' if enable_tls else "return 404;"
    return f"""server {{
    listen 80;
    server_name fixer.notepreso.com;
    location ^~ /.well-known/acme-challenge/ {{ root /var/www/certbot; }}
    location / {{ {redirect} }}
}}
"""


def fixer_tls():
    host = "fixer.notepreso.com"
    return f"""server {{
    listen 443 ssl;
    server_name {host};
    ssl_certificate /etc/nginx/certs/{host}.crt;
    ssl_certificate_key /etc/nginx/certs/{host}.key;
    ssl_protocols TLSv1.2 TLSv1.3;
    add_header Strict-Transport-Security "max-age=31536000" always;
    proxy_hide_header Content-Security-Policy;
    add_header Content-Security-Policy $np_logout_csp always;
    client_max_body_size 32m;

    location = / {{ {notes_proxy(host, "/_notepreso/fixer")} }}
    location = /how-to {{ {notes_proxy(host)} }}
    location ~ ^/auth/suite/(?:start|return|redeem)$ {{ {notes_proxy(host)} }}
    location ~ ^/api/v1/deck-tools/fix(?:/|$) {{ {notes_proxy(host)} }}
    location = /api/v1/auth/me {{ {notes_proxy(host)} }}
    location = /api/v1/auth/logout {{ {notes_proxy(host)} }}
    location = /api/v1/account/plan {{ {notes_proxy(host)} }}
    location ^~ /static/ {{ {notes_proxy(host)} }}
    location / {{ return 404; }}
""" + alias("/static/site-chrome.js", "suite-notes.js", "application/javascript") + alias(
        "/static/site-header-responsive.css", "site-header-responsive.css", "text/css"
    ) + alias("/static/site-header-readable.css", "suite-notes-site-header-readable.css", "text/css") + alias(
        "/static/workspace-accessible-controls.css", "suite-notes-workspace-accessible-controls.css", "text/css"
    ) + app_assets("/static") + account_route(
        "/_notepreso/suite-session", host, "/api/v1/auth/me", "GET"
    ) + account_route("/_notepreso/suite-logout", host, "/api/v1/auth/logout", "POST") + "}\n"


def amend(source, *, mode):
    if "# BEGIN NOTEPRESO SUITE ROUTES" in source:
        raise ValueError("Use the pre-suite configuration as the base.")
    source, count = re.subn(r'(map \$http_origin \$np_suite_origin \{\n)', r'\1 "https://fixer.notepreso.com" $http_origin;\n', source, count=1)
    if count != 1:
        raise ValueError("Suite origin map is missing.")
    source = source.replace(r'translation\.notepreso\.com):', r'translation\.notepreso\.com|fixer\.notepreso\.com):')
    source = source.replace("$np_suite_prefix https://notepreso.com https://presentation.notepreso.com https://translation.notepreso.com",
                            "$np_suite_prefix https://notepreso.com https://presentation.notepreso.com https://translation.notepreso.com https://fixer.notepreso.com")
    source = source.replace("add_header Content-Security-Policy $np_cekat_csp ",
                            "add_header Content-Security-Policy $np_notes_suite_csp ")
    source = """# BEGIN NOTEPRESO SUITE ROUTES
map $http_origin $np_suite_browser_ok {
    default 0;
    "" 1;
    "https://notepreso.com" 1;
    "https://www.notepreso.com" 1;
    "https://presentation.notepreso.com" 1;
    "https://translation.notepreso.com" 1;
    "https://fixer.notepreso.com" 1;
}
map $np_cekat_csp $np_notes_suite_csp {
    default $np_cekat_csp;
    "~^(?<np_notes_prefix>.*connect-src[^;]*)(?<np_notes_suffix>;.*|)$" "$np_notes_prefix https://notepreso.com https://presentation.notepreso.com https://translation.notepreso.com https://fixer.notepreso.com$np_notes_suffix";
}
""" + source

    def insert(host, block):
        nonlocal source
        pattern = r'(listen 443 ssl;\s*server_name ' + re.escape(host) + r';\n)'
        source, count = re.subn(pattern, lambda match: match[1] + block, source, count=1)
        if count != 1:
            raise ValueError("TLS host block not found for " + host)

    products = "updater,fixer" if mode == "tls" else "updater"
    insert("notepreso.com www.notepreso.com", app_assets("/static") + f"""
    location = /ppt-fixer {{
        {notes_proxy("notepreso.com").replace('X-NP-Suite-Products "";', 'X-NP-Suite-Products "' + products + '";')}
    }}
    location = /deck-update {{
        {notes_proxy("notepreso.com").replace('X-NP-Suite-Products "";', 'X-NP-Suite-Products "' + products + '";')}
    }}
    location = /_notepreso/fixer {{ return 404; }}
""")
    insert("presentation.notepreso.com", updater())
    insert("translation.notepreso.com", app_assets("/static") + f"""
    location = /how-to {{
        {notes_proxy("translation.notepreso.com")}
    }}
""")
    old_guide = "proxy_pass http://actia-presentation-app:4310/assets/presentation-guide.html;"
    if source.count(old_guide) != 1:
        raise ValueError("Presentation guide route not found.")
    source = source.replace(old_guide, f"proxy_pass http://{NOTES}/how-to;")
    if mode in {"http", "tls"}:
        source += "\n" + fixer_http(mode == "tls")
    if mode == "tls":
        source += "\n" + fixer_tls()
    return source


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("base", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--fixer", choices=["off", "http", "tls"], default="off")
    args = parser.parse_args()
    args.output.write_text(amend(args.base.read_text(), mode=args.fixer))
