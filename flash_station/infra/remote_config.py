import requests


def fetch_config_toml(url: str, proxy_urls: list[str]) -> str | None:
    for pattern in proxy_urls:
        try_url = pattern.format(url=url) if "{url}" in pattern else pattern + url
        if pattern == "{url}":
            try_url = url
        try:
            r = requests.get(try_url, timeout=15)
            if r.ok and r.text.strip():
                return r.text
        except Exception:
            continue
    return None
